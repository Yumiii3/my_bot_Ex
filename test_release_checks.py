import contextlib
import os
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import test_update

app = test_update.app
call = test_update.call
message = test_update.message
labels = test_update.labels


class FakeCursor:
    def __init__(self, conn, handler):
        self.conn = conn
        self.handler = handler
        self._one = None
        self._all = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=()):
        self.conn.executed.append((sql, params))
        self.handler(sql, params, self)

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


class FakeConn:
    def __init__(self, handler):
        self.handler = handler
        self.executed = []
        self.commits = 0
        self.closed = False

    def cursor(self, cursor_factory=None):
        return FakeCursor(self, self.handler)

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _empty_handler(sql, params, cur):
    return None


class ConfigAndDatabaseTest(unittest.TestCase):
    def test_missing_required_env_reports_all_names(self):
        root = os.path.dirname(os.path.abspath(app.__file__))
        env = os.environ.copy()
        for name in (
            "TOKEN", "DATABASE_URL", "ADMIN_ID", "MASTER_NAME",
            "STUDIO_NAME", "STUDIO_ADDRESS", "STUDIO_HOURS", "STUDIO_CONTACT",
        ):
            env.pop(name, None)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
        with tempfile.TemporaryDirectory() as temp_dir:
            result = subprocess.run(
                [sys.executable, "-c", "import bot"],
                cwd=temp_dir,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
        self.assertNotEqual(result.returncode, 0)
        output = result.stdout + result.stderr
        for name in (
            "TOKEN", "DATABASE_URL", "ADMIN_ID", "MASTER_NAME",
            "STUDIO_NAME", "STUDIO_ADDRESS", "STUDIO_HOURS", "STUDIO_CONTACT",
        ):
            self.assertIn(name, output)

    def test_connect_db_sets_timeouts(self):
        conn = FakeConn(_empty_handler)
        with mock.patch.object(app.psycopg2, "connect", return_value=conn) as connect:
            result = app._connect_db()
        self.assertIs(result, conn)
        self.assertEqual(connect.call_args.kwargs["connect_timeout"], app.DB_CONNECT_TIMEOUT)
        sql, params = conn.executed[0]
        self.assertIn("statement_timeout", sql)
        self.assertEqual(params, (f"{app.DB_STATEMENT_TIMEOUT_MS}ms",))
        self.assertEqual(conn.commits, 1)

    def test_connect_db_closes_on_setup_error(self):
        conn = FakeConn(_empty_handler)

        def broken(sql, params, cur):
            raise RuntimeError("set_config failed")

        conn.handler = broken
        with mock.patch.object(app.psycopg2, "connect", return_value=conn):
            with self.assertRaises(RuntimeError):
                app._connect_db()
        self.assertTrue(conn.closed)

    def test_checked_reads_return_values(self):
        def handler(sql, params, cur):
            cur._one = {"id": 1}
            cur._all = [{"id": 1}, {"id": 2}]

        def fake_get_conn():
            return contextlib.nullcontext(FakeConn(handler))

        with mock.patch.object(app, "get_conn", side_effect=fake_get_conn):
            self.assertEqual(app.q_one_checked("SELECT 1"), {"id": 1})
            self.assertEqual(app.q_all_checked("SELECT 1"), [{"id": 1}, {"id": 2}])

    def test_checked_reads_raise_database_error(self):
        with mock.patch.object(app, "get_conn", side_effect=RuntimeError("db down")):
            with self.assertRaises(app.DatabaseError) as one_ctx:
                app.q_one_checked("SELECT 1")
            with self.assertRaises(app.DatabaseError) as all_ctx:
                app.q_all_checked("SELECT 1")
        self.assertIn("Ошибка базы данных", str(one_ctx.exception))
        self.assertIn("Ошибка базы данных", str(all_ctx.exception))


class InstanceLockAndPollingTest(unittest.TestCase):
    def tearDown(self):
        conn = app._instance_lock_conn
        if conn is not None:
            conn.close()
        app._instance_lock_conn = None

    def _lock_conn(self, locked=None, error=False):
        def handler(sql, params, cur):
            if error:
                raise RuntimeError("lock query failed")
            cur._one = {"locked": locked}

        return FakeConn(handler)

    def test_acquire_instance_lock_true_keeps_connection(self):
        conn = self._lock_conn(locked=True)
        with mock.patch.object(app, "_connect_db", return_value=conn):
            self.assertTrue(app.acquire_instance_lock())
        self.assertIs(app._instance_lock_conn, conn)
        self.assertFalse(conn.closed)
        sql, params = conn.executed[0]
        self.assertIn("pg_try_advisory_lock", sql)
        self.assertEqual(params, (app.POLLING_INSTANCE_LOCK_KEY,))

    def test_acquire_instance_lock_false_closes_connection(self):
        conn = self._lock_conn(locked=False)
        with mock.patch.object(app, "_connect_db", return_value=conn):
            self.assertFalse(app.acquire_instance_lock())
        self.assertTrue(conn.closed)
        self.assertIsNone(app._instance_lock_conn)

    def test_acquire_instance_lock_error_closes_connection(self):
        conn = self._lock_conn(error=True)
        with mock.patch.object(app, "_connect_db", return_value=conn):
            with self.assertRaises(RuntimeError):
                app.acquire_instance_lock()
        self.assertTrue(conn.closed)

    def test_main_refuses_second_instance(self):
        with mock.patch.object(app, "init_db"), \
                mock.patch.object(app, "acquire_instance_lock", return_value=False), \
                mock.patch.object(app, "sync_salon_timezone_from_env") as sync_tz, \
                mock.patch.object(app, "start_web_server") as web, \
                mock.patch.object(app, "start_scheduler") as scheduler, \
                mock.patch.object(app, "alert_admin_error"):
            app.main()
        sync_tz.assert_not_called()
        web.assert_not_called()
        scheduler.assert_not_called()

    def test_main_polling_keeps_pending_updates(self):
        with mock.patch.object(app, "init_db"), \
                mock.patch.object(app, "acquire_instance_lock", return_value=True), \
                mock.patch.object(app, "sync_salon_timezone_from_env"), \
                mock.patch.object(app, "start_web_server"), \
                mock.patch.object(app, "start_scheduler"), \
                mock.patch.object(app.bot, "get_me", return_value=SimpleNamespace(username="test_bot")), \
                mock.patch.object(app.bot, "delete_webhook") as delete_webhook, \
                mock.patch.object(app.bot, "infinity_polling", side_effect=RuntimeError("stop")) as infinity_polling, \
                mock.patch.object(app, "alert_admin_error"), \
                mock.patch.object(app.time, "sleep", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                app.main()
            delete_webhook.assert_called_once_with(drop_pending_updates=False)
            infinity_polling.assert_called_once_with(
                none_stop=True,
                timeout=30,
                long_polling_timeout=30,
                skip_pending=False,
            )


class BroadcastTest(unittest.TestCase):
    def test_utf16_len_and_chunking_keeps_emoji_intact(self):
        self.assertEqual(app._utf16_len("abc"), 3)
        self.assertEqual(app._utf16_len("😀"), 2)
        text = "😀" * 5
        chunks = app._split_message_chunks(text, limit=4)
        self.assertEqual(chunks, ["😀😀", "😀😀", "😀"])
        self.assertTrue(all(app._utf16_len(chunk) <= 4 for chunk in chunks))
        self.assertEqual("".join(chunks), text)

    def test_split_chunks_normalizes_newlines_and_preserves_text(self):
        text = "Первая строка\r\n" * 20
        chunks = app._split_message_chunks(text, limit=30)
        self.assertTrue(all(app._utf16_len(chunk) <= 30 for chunk in chunks))
        self.assertEqual("".join(chunks), text.replace("\r\n", "\n"))

    def test_build_broadcast_chunks_escapes_and_prefixes_first_only(self):
        text = "Скидка <20%> & подарок"
        chunks = app._build_broadcast_chunks(text)
        self.assertEqual(len(chunks), 1)
        self.assertTrue(chunks[0].startswith(app.BROADCAST_PREFIX))
        self.assertIn("&lt;20%&gt; &amp; подарок", chunks[0])

        long_chunks = app._build_broadcast_chunks("а" * 4000)
        self.assertEqual(len(long_chunks), 2)
        self.assertTrue(long_chunks[0].startswith(app.BROADCAST_PREFIX))
        self.assertFalse(long_chunks[1].startswith(app.BROADCAST_PREFIX))

    def test_run_broadcast_reports_full_partial_and_failed(self):
        rows = [{"user_id": 1}, {"user_id": 2}, {"user_id": 3}]
        calls = {}

        def send(recipient, chunk, parse_mode=None):
            calls[recipient] = calls.get(recipient, 0) + 1
            if recipient == 1:
                return SimpleNamespace(message_id=calls[recipient])
            if recipient == 2 and calls[recipient] == 1:
                return SimpleNamespace(message_id=1)
            raise RuntimeError("Telegram error")

        with mock.patch.object(app, "q_all_checked", return_value=rows), \
                mock.patch.object(app, "_build_broadcast_chunks", return_value=["A", "B"]), \
                mock.patch.object(app.bot, "send_message", side_effect=send), \
                mock.patch.object(app.time, "sleep"), \
                mock.patch.object(app, "send_screen") as send_screen:
            app._run_broadcast(999, 999, "Текст")

        report = send_screen.call_args_list[-1].args[1]
        self.assertIn("Доставлено полностью: <b>1</b>", report)
        self.assertIn("Доставлено частично: 1", report)
        self.assertIn("Не доставлено: <b>1</b>", report)
        self.assertEqual(calls, {1: 2, 2: 2, 3: 1})

    def test_run_broadcast_stops_on_clients_read_error(self):
        with mock.patch.object(app, "q_all_checked", side_effect=app.DatabaseError("down")), \
                mock.patch.object(app, "alert_admin_error") as alert, \
                mock.patch.object(app.bot, "send_message") as send_message, \
                mock.patch.object(app, "send_screen") as send_screen:
            app._run_broadcast(999, 999, "Текст")
        alert.assert_called_once()
        send_message.assert_not_called()
        self.assertIn("Рассылка не запущена", send_screen.call_args.args[1])

    def test_run_broadcast_empty_text_and_empty_clients(self):
        with mock.patch.object(app, "q_all_checked") as q_all, \
                mock.patch.object(app, "send_screen") as send_screen:
            app._run_broadcast(999, 999, "   ")
        q_all.assert_not_called()
        self.assertIn("Напиши текст рассылки", send_screen.call_args.args[1])

        with mock.patch.object(app, "q_all_checked", return_value=[]), \
                mock.patch.object(app.bot, "send_message") as send_message, \
                mock.patch.object(app, "send_screen") as send_screen:
            app._run_broadcast(999, 999, "Текст")
        send_message.assert_not_called()
        self.assertIn("нет клиентов для рассылки", send_screen.call_args.args[1])


class ClientIdSearchTest(unittest.TestCase):
    def tearDown(self):
        app.set_preview(999, False)
        app.clear_state(999)
        app.clear_state(1)

    def test_valid_id_shows_client_card(self):
        state = {"step": "client_id_search", "data": {}}
        with mock.patch.object(app, "get_state", return_value=state), \
                mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "get_client", return_value={"user_id": 12345}) as get_client, \
                mock.patch.object(app, "client_card_text", return_value="CARD"), \
                mock.patch.object(app, "client_card_kb", return_value="KB"), \
                mock.patch.object(app, "clear_state") as clear_state, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.on_text(message(999, "12345"))
        get_client.assert_called_once_with(12345)
        clear_state.assert_called_once_with(999)
        self.assertIn("Клиент найден", send_screen.call_args.args[1])
        self.assertIn("CARD", send_screen.call_args.args[1])
        self.assertEqual(send_screen.call_args.args[2], "KB")

    def test_invalid_id_stays_in_search(self):
        state = {"step": "client_id_search", "data": {}}
        with mock.patch.object(app, "get_state", return_value=state), \
                mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "get_client") as get_client, \
                mock.patch.object(app, "clear_state") as clear_state, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.on_text(message(999, "abc"))
        get_client.assert_not_called()
        clear_state.assert_not_called()
        self.assertIn("только из цифр", send_screen.call_args.args[1])

    def test_database_error_is_reported(self):
        state = {"step": "client_id_search", "data": {}}
        with mock.patch.object(app, "get_state", return_value=state), \
                mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "get_client", side_effect=app.DatabaseError("down")), \
                mock.patch.object(app, "alert_admin_error") as alert, \
                mock.patch.object(app, "clear_state") as clear_state, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.on_text(message(999, "12345"))
        alert.assert_called_once()
        clear_state.assert_not_called()
        self.assertIn("Не удалось выполнить поиск", send_screen.call_args.args[1])

    def test_unknown_client_offers_retry(self):
        state = {"step": "client_id_search", "data": {}}
        with mock.patch.object(app, "get_state", return_value=state), \
                mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "get_client", return_value=None), \
                mock.patch.object(app, "clear_state") as clear_state, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.on_text(message(999, "12345"))
        clear_state.assert_called_once_with(999)
        self.assertIn("не найден", send_screen.call_args.args[1])
        self.assertIn("🔎 Искать снова", labels(send_screen.call_args.args[2]))
        self.assertIn("👥 Все клиенты", labels(send_screen.call_args.args[2]))

    def test_non_admin_cannot_search(self):
        state = {"step": "client_id_search", "data": {}}
        with mock.patch.object(app, "get_state", return_value=state), \
                mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "get_client") as get_client, \
                mock.patch.object(app, "clear_state") as clear_state, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.on_text(message(1, "12345"))
        get_client.assert_not_called()
        clear_state.assert_called_once_with(1)
        send_screen.assert_not_called()


class HowtoAndMoreCallbacksTest(unittest.TestCase):
    def tearDown(self):
        app.set_preview(999, False)
        app.clear_state(999)

    def test_legacy_howto_ui_helpers_and_settings_removed(self):
        self.assertFalse(hasattr(app, "_howto_text"))
        self.assertFalse(hasattr(app, "_howto_kb"))
        self.assertFalse(hasattr(app, "send_howto_card"))
        self.assertFalse(hasattr(app, "STUDIO_LANDMARK"))
        self.assertFalse(hasattr(app, "STUDIO_MAP_URL"))
        self.assertFalse(hasattr(app, "STUDIO_SOCIAL_LINKS"))
        self.assertFalse(hasattr(app, "STUDIO_ENTRANCE_PHOTO_PATH"))
        self.assertFalse(app.preview_callback_allowed("howto:open"))

    def test_legacy_howto_callback_is_not_supported(self):
        with mock.patch.object(app.bot, "answer_callback_query"), \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app, "safe_edit") as safe_edit, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.on_callback(call("howto:open", 1))
        safe_edit.assert_called_once()
        self.assertIn("Не понял кнопку", safe_edit.call_args.args[1])
        send_screen.assert_not_called()

    def test_client_welcome_has_no_legacy_howto_button(self):
        with mock.patch.object(app.os.path, "exists", return_value=False), \
                mock.patch.object(app, "send_screen") as send_screen:
            app.send_client_welcome(1, 1)
        welcome_kb = send_screen.call_args_list[0].args[2]
        welcome_callbacks = [
            button.callback_data
            for row in welcome_kb.keyboard
            for button in row
        ]
        self.assertIn("faq_start", welcome_callbacks)
        self.assertNotIn("howto:open", welcome_callbacks)
        # Кнопка «Как добраться?» должна открываться только через FAQ.
        _, faq_kb = app._faq_screen("• вопрос — ответ")
        faq_callbacks = [
            button.callback_data
            for row in faq_kb.keyboard
            for button in row
        ]
        self.assertIn("faq_open:howto", faq_callbacks)
        self.assertNotIn("howto:open", faq_callbacks)

    def test_admin_more_callbacks_issue_expected_actions(self):
        cases = [
            ("adm:broadcast", "set_state", (999, "broadcast_text")),
            ("adm:find_id", "set_state", (999, "client_id_search")),
        ]
        for data, expected_name, expected_args in cases:
            with self.subTest(data=data), \
                    mock.patch.object(app.bot, "answer_callback_query"), \
                    mock.patch.object(app, "_drop_question_prompt"), \
                    mock.patch.object(app, "clear_state"), \
                    mock.patch.object(app, "safe_edit") as safe_edit, \
                    mock.patch.object(app, "set_state") as set_state, \
                    mock.patch.object(app, "is_preview", return_value=False):
                app.on_callback(call(data, 999))
            self.assertTrue(set_state.called)
            if expected_name == "set_state":
                self.assertEqual(set_state.call_args.args, expected_args)
            self.assertIn("Отмена — /cancel", safe_edit.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
