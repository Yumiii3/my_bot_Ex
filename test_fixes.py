import copy
import os
import threading
import time
import unittest
from unittest import mock

import test_update

app = test_update.app
call = test_update.call
message = test_update.message


class FakeCursor:
    def __init__(self, conn, handler, real_dict=False):
        self.conn = conn
        self.handler = handler
        self.real_dict = real_dict
        self._one = None
        self._all = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=()):
        self.conn.executed.append((sql, params))
        self.handler(sql, params, self, self.conn)

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


class FakeConn:
    def __init__(self, handler):
        self.handler = handler
        self.executed = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def cursor(self, cursor_factory=None):
        return FakeCursor(self, self.handler, cursor_factory is not None)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self.rollback()
        else:
            self.commit()
        return False


class PastTimeFixesTest(unittest.TestCase):
    def tearDown(self):
        app.set_preview(999, False)
        app.clear_state(999)

    def test_book_slot_rejects_past_without_update(self):
        def handler(sql, params, cur, conn):
            s = " ".join(sql.split())
            if "SELECT s.service_id, s.date, sv.duration, sv.break_min" in s:
                cur._one = {"service_id": 1, "date": "2000-01-01", "duration": 60, "break_min": 0}
            elif "FROM slots s" in s and "FOR UPDATE OF s" in s:
                cur._all = [{
                    "id": 5, "time": "10:00", "is_booked": 0, "client_id": None,
                    "service_id": 1, "duration": 60, "break_min": 0,
                }]

        conn = FakeConn(handler)
        with mock.patch.object(app, "get_conn", return_value=conn):
            result = app.book_slot(5, 42, "Тест")
        self.assertEqual(result, "past")
        self.assertFalse(any("UPDATE slots" in sql for sql, _ in conn.executed))

    def test_do_book_handles_past_result(self):
        slot = {
            "id": 5, "service_id": 1, "date": "2000-01-01", "time": "10:00",
            "is_booked": 0, "client_id": None, "client_name": None,
            "service_name": "Услуга", "price": 1000, "duration": 60,
        }
        with mock.patch.object(app, "is_preview", return_value=False), \
                mock.patch.object(app, "is_admin", return_value=False), \
                mock.patch.object(app, "is_client_blacklisted", return_value=False), \
                mock.patch.object(app, "get_state", return_value=None), \
                mock.patch.object(app, "get_client_name", return_value="Тест"), \
                mock.patch.object(app, "get_slot", return_value=slot), \
                mock.patch.object(app, "book_slot", return_value="past"), \
                mock.patch.object(app, "safe_edit") as safe_edit, \
                mock.patch.object(app, "schedule_slot_reminders") as schedule, \
                mock.patch.object(app, "notify_admin") as notify:
            app.do_book(call("conf:5", 1), 5)
        self.assertIn("уже прошло", safe_edit.call_args.args[1].lower())
        schedule.assert_not_called()
        notify.assert_not_called()

    def test_start_confirm_rejects_past_slot(self):
        slot = {
            "id": 5, "service_id": 1, "date": "2000-01-01", "time": "10:00",
            "is_booked": 0, "client_id": None, "client_name": None,
            "service_name": "Услуга", "price": 1000, "duration": 60,
        }
        with mock.patch.object(app, "get_slot", return_value=slot), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.start_confirm(call("slot:5", 1), 5)
        self.assertIn("уже прошло", safe_edit.call_args.args[1].lower())


class HtmlEscapingFixesTest(unittest.TestCase):
    def tearDown(self):
        app.set_preview(999, False)

    def test_my_questions_escapes_user_text(self):
        row = {"id": 3, "user_id": 1, "question_text": "<b>Вопрос &</b>", "created_at": "2026-12-20 10:00"}
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "q_all_checked", return_value=[row]), \
                mock.patch.object(app, "send_screen") as send_screen:
            app.cmd_my_questions(message(999, "/my_q"))
        text = send_screen.call_args.args[1]
        self.assertIn("&lt;b&gt;Вопрос &amp;&lt;/b&gt;", text)
        self.assertNotIn("<b>Вопрос", text)

    def test_master_reply_escapes_question_and_answer(self):
        state = {"step": "reply_to_q", "data": {"q_id": 3, "client_id": 1}}
        with mock.patch.object(app, "get_state", return_value=state), \
                mock.patch.object(app, "_safe_delete"), \
                mock.patch.object(app, "q_exec"), \
                mock.patch.object(app, "clear_state"), \
                mock.patch.object(app, "send_screen"), \
                mock.patch.object(app, "q_one_checked", return_value={
                    "question_text": "<i>Вопрос &</i>", "confirmation_message_id": None}), \
                mock.patch.object(app.bot, "send_message") as send_message:
            app.save_master_reply(message(999, "<b>Ответ &</b>"))
        outbound = send_message.call_args.args[1]
        self.assertIn("&lt;i&gt;Вопрос &amp;&lt;/i&gt;", outbound)
        self.assertIn("&lt;b&gt;Ответ &amp;&lt;/b&gt;", outbound)

    def test_stats_escapes_client_service_and_popular_name(self):
        today_rows = [{
            "time": "10:00", "client_name": "<b>Клиент &</b>",
            "service_name": "Услуга <x>&", "price": 100,
        }]
        week_rows = [{"cnt": 1, "total_revenue": 100}]
        popular = {"name": "Услуга <x>&", "cnt": 1}
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "q_all_checked", side_effect=[today_rows, week_rows]), \
                mock.patch.object(app, "q_one_checked", return_value=popular), \
                mock.patch.object(app, "send_screen") as send_screen:
            app.cmd_stats(message(999, "/stats"))
        text = send_screen.call_args.args[1]
        self.assertIn("&lt;b&gt;Клиент &amp;&lt;/b&gt;", text)
        self.assertIn("Услуга &lt;x&gt;&amp;", text)
        self.assertNotIn("<b>Клиент", text)

    def test_adm_stats_callback_escapes_names(self):
        today_rows = [{
            "time": "10:00", "client_name": "<b>Клиент &</b>",
            "service_name": "Услуга <x>&", "price": 100,
        }]
        week_rows = [{"cnt": 1, "total_revenue": 100}]
        popular = {"name": "Услуга <x>&", "cnt": 1}
        with mock.patch.object(app, "q_all_checked", side_effect=[today_rows, week_rows]), \
                mock.patch.object(app, "q_one_checked", return_value=popular), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.handle_admin_callback(call("adm:stats", 999), "adm:stats")
        text = safe_edit.call_args.args[1]
        self.assertIn("&lt;b&gt;Клиент &amp;&lt;/b&gt;", text)
        self.assertIn("Услуга &lt;x&gt;&amp;", text)


class ReminderFixesTest(unittest.TestCase):
    def tearDown(self):
        app.set_preview(999, False)
        app.clear_state(999)

    def test_unbook_slot_marks_pending_reminders_in_same_transaction(self):
        def handler(sql, params, cur, conn):
            s = " ".join(sql.split())
            if "SELECT s.id, s.client_id, s.client_name" in s:
                cur._one = {
                    "id": 5, "client_id": 42, "client_name": "Тест",
                    "date": "2099-01-01", "time": "10:00",
                    "service_name": "Услуга", "price": 1000,
                }
            elif "UPDATE slots" in s:
                cur.rowcount = 1
            elif "UPDATE reminders SET is_sent = 1 WHERE slot_id = %s AND is_sent = 0" in s:
                cur.rowcount = 1

        conn = FakeConn(handler)
        with mock.patch.object(app, "get_conn", return_value=conn):
            result = app.unbook_slot(5, 42)
        self.assertTrue(result)
        self.assertTrue(any(
            "UPDATE reminders SET is_sent = 1 WHERE slot_id = %s AND is_sent = 0" in sql
            and params == (5,)
            for sql, params in conn.executed
        ))

    def test_do_book_already_is_idempotent_and_silent(self):
        slot = {
            "id": 5, "service_id": 1, "date": "2099-01-01", "time": "10:00",
            "is_booked": 1, "client_id": 1, "client_name": "Тест",
            "service_name": "Услуга", "price": 1000, "duration": 60,
        }
        with mock.patch.object(app, "is_preview", return_value=False), \
                mock.patch.object(app, "is_admin", return_value=False), \
                mock.patch.object(app, "is_client_blacklisted", return_value=False), \
                mock.patch.object(app, "get_state", return_value=None), \
                mock.patch.object(app, "get_client_name", return_value="Тест"), \
                mock.patch.object(app, "get_slot", return_value=slot), \
                mock.patch.object(app, "book_slot", return_value="already"), \
                mock.patch.object(app, "safe_edit") as safe_edit, \
                mock.patch.object(app, "_delete_user_inputs"), \
                mock.patch.object(app, "schedule_slot_reminders") as schedule, \
                mock.patch.object(app, "notify_admin") as notify, \
                mock.patch.object(app, "render_success_banner") as banner, \
                mock.patch.object(app.bot, "send_chat_action") as send_action:
            app.do_book(call("conf:5", 1), 5)
        self.assertIn("Запись успешно оформлена", safe_edit.call_args.args[1])
        schedule.assert_called_once()
        notify.assert_not_called()
        banner.assert_not_called()
        send_action.assert_not_called()

    def test_schedule_slot_reminders_skips_existing_pending(self):
        def handler(sql, params, cur, conn):
            s = " ".join(sql.split())
            if "SELECT is_booked, client_id FROM slots" in s:
                cur._one = {"is_booked": 1, "client_id": 42}
            elif "SELECT 1 FROM reminders" in s:
                cur._one = {"exists": 1} if params[1] == "confirm" else None

        conn = FakeConn(handler)
        with mock.patch.object(app, "get_conn", return_value=conn):
            app.schedule_slot_reminders(5, 42, "Услуга", "2099-01-01", "10:00")
        inserts = [(sql, params) for sql, params in conn.executed if "INSERT INTO reminders" in sql]
        self.assertEqual(len(inserts), 1)
        self.assertEqual(inserts[0][1][4], "nudge")
        self.assertTrue(any("FOR UPDATE" in sql for sql, _ in conn.executed))

    def test_check_reminders_skips_when_advisory_lock_busy(self):
        def handler(sql, params, cur, conn):
            s = " ".join(sql.split())
            if "SELECT pg_try_advisory_lock" in s:
                cur._one = {"locked": False}
            elif "SELECT id, user_id, text, remind_time, slot_id, kind" in s:
                cur._all = []

        conn = FakeConn(handler)
        with mock.patch.object(app.psycopg2, "connect", return_value=conn):
            app.check_reminders()
        self.assertEqual(conn.closed, True)
        self.assertTrue(any("pg_try_advisory_lock" in sql for sql, _ in conn.executed))
        self.assertFalse(any("FROM reminders" in sql for sql, _ in conn.executed))

    def test_check_reminders_unlocks_on_same_connection(self):
        def handler(sql, params, cur, conn):
            s = " ".join(sql.split())
            if "SELECT pg_try_advisory_lock" in s:
                cur._one = {"locked": True}
            elif "SELECT id, user_id, text, remind_time, slot_id, kind" in s:
                cur._all = []
            elif "SELECT pg_advisory_unlock" in s:
                cur._one = (True,)

        conn = FakeConn(handler)
        with mock.patch.object(app.psycopg2, "connect", return_value=conn):
            app.check_reminders()
        self.assertEqual(conn.closed, True)
        self.assertTrue(any("pg_try_advisory_lock" in sql for sql, _ in conn.executed))
        self.assertTrue(any("pg_advisory_unlock" in sql for sql, _ in conn.executed))
        self.assertGreaterEqual(conn.commits, 2)


class CriticalFixesTest(unittest.TestCase):
    def tearDown(self):
        app.set_preview(999, False)
        app.clear_state(999)

    def _slot(self, **overrides):
        slot = {
            "id": 5, "service_id": 2, "date": "2099-01-01", "time": "10:30",
            "is_booked": 0, "client_id": None, "client_name": None,
            "service_name": "B", "price": 1000, "duration": 30, "break_min": 0,
        }
        slot.update(overrides)
        return slot

    def test_book_slot_blocks_cross_service_overlap_and_respects_break(self):
        def run(busy_duration, busy_break):
            def handler(sql, params, cur, conn):
                s = " ".join(sql.split())
                if "SELECT s.service_id, s.date, sv.duration, sv.break_min" in s:
                    cur._one = {"service_id": 2, "date": "2099-01-01",
                                "duration": 30, "break_min": 0}
                elif "FROM slots s" in s and "FOR UPDATE OF s" in s:
                    cur._all = [
                        {"id": 5, "time": "10:30", "is_booked": 0, "client_id": None,
                         "service_id": 2, "duration": 30, "break_min": 0},
                        {"id": 4, "time": "10:00", "is_booked": 1, "client_id": 1,
                         "service_id": 1, "duration": busy_duration,
                         "break_min": busy_break},
                    ]
            conn = FakeConn(handler)
            with mock.patch.object(app, "get_conn", return_value=conn):
                result = app.book_slot(5, 2, "B")
            return result, conn

        result, conn = run(90, 0)
        self.assertEqual(result, "busy")
        self.assertFalse(any("UPDATE slots" in sql for sql, _ in conn.executed))
        self.assertTrue(any("pg_advisory_xact_lock" in sql for sql, _ in conn.executed))
        self.assertTrue(any("FOR UPDATE OF s" in sql for sql, _ in conn.executed))
        result2, conn2 = run(60, 15)
        self.assertEqual(result2, "busy")
        self.assertFalse(any("UPDATE slots" in sql for sql, _ in conn2.executed))

    def test_free_slots_and_free_dates_hide_cross_service_overlap(self):
        with mock.patch.object(app, "get_service", return_value={"duration": 30, "break_min": 0}), \
                mock.patch.object(app, "q_all_checked", side_effect=[
                    [{"id": 1, "time": "10:30"}],
                    [{"time": "10:00", "duration": 60, "break_min": 15}],
                ]):
            self.assertEqual(app.free_slots_on_date(2, "2099-01-01"), [])
        with mock.patch.object(app, "get_service", return_value={"duration": 30, "break_min": 0}), \
                mock.patch.object(app, "q_all_checked", side_effect=[
                    [{"date": "2099-01-01", "time": "10:30"}],
                    [{"date": "2099-01-01", "time": "10:00",
                      "duration": 60, "break_min": 15}],
                ]):
            self.assertEqual(app.free_dates(2), [])

    def test_dbfree_requires_valid_confirmation(self):
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "get_state", return_value=None), \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app, "get_conn") as get_conn:
            app.cmd_dbfree_yes(message(999, "/dbfree_yes"))
        get_conn.assert_not_called()
        self.assertIn("Сначала", send_screen.call_args.args[1])
        expired = {"step": "dbfree_confirm",
                   "data": {"slot_ids": [5], "expires_at": 0}}
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "get_state", return_value=expired), \
                mock.patch.object(app, "clear_state"), \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app, "get_conn") as get_conn:
            app.cmd_dbfree_yes(message(999, "/dbfree_yes"))
        get_conn.assert_not_called()
        self.assertIn("устарело", send_screen.call_args.args[1])

    def test_dbfree_db_error_reports_failure_and_rolls_back(self):
        state = {"step": "dbfree_confirm",
                 "data": {"slot_ids": [5], "expires_at": app.time.time() + 100}}
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "get_state", return_value=state), \
                mock.patch.object(app, "clear_state"), \
                mock.patch.object(app, "get_conn", side_effect=RuntimeError("db down")), \
                mock.patch.object(app, "alert_admin_error") as alert, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.cmd_dbfree_yes(message(999, "/dbfree_yes"))
        alert.assert_called_once()
        self.assertIn("Изменения отменены", send_screen.call_args.args[1])
        self.assertNotIn("Освобождено", send_screen.call_args.args[1])

    def test_dbfree_preview_only_future_and_sets_confirmation(self):
        row = {"id": 5, "date": "2099-01-01", "time": "10:00",
               "client_id": 1, "client_name": "А", "service_name": "Услуга"}
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "q_all_checked", return_value=[row]) as q_all_checked, \
                mock.patch.object(app, "set_state") as set_state, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.cmd_dbfree(message(999, "/dbfree"))
        self.assertIn("s.date > %s", q_all_checked.call_args.args[0])
        set_state.assert_called_once()
        self.assertEqual(set_state.call_args.args[1], "dbfree_confirm")
        self.assertIn("/dbfree_yes", send_screen.call_args.args[1])

    def test_generation_uses_single_transaction_and_rolls_back(self):
        state = {"step": "gen_confirm", "data": {
            "service_id": 7, "start": "09:00", "end": "12:00",
            "break_min": 10, "days": 1, "only_weekdays": False}}
        conn = FakeConn(lambda *a: None)
        conn.rollbacks = 0
        with mock.patch.object(app, "get_state", return_value=state), \
                mock.patch.object(app, "clear_state"), \
                mock.patch.object(app, "get_conn", return_value=conn), \
                mock.patch.object(app, "generate_slots", side_effect=RuntimeError("boom")), \
                mock.patch.object(app, "safe_edit") as safe_edit, \
                mock.patch.object(app, "alert_admin_error") as alert:
            app.handle_admin_callback(call("adm:gen_go", 999), "adm:gen_go")
        alert.assert_called_once()
        self.assertIn("Изменения отменены", safe_edit.call_args.args[1])
        self.assertEqual(conn.rollbacks, 1)

    def test_generate_slots_cur_propagates_error(self):
        cur = mock.MagicMock()
        cur.fetchone.return_value = {"duration": 60, "break_min": 0}
        cur.fetchall.return_value = []
        cur.executemany.side_effect = RuntimeError("insert failed")
        with mock.patch.object(app, "now_local",
                               return_value=app.datetime(2026, 12, 20, 0, 0)), \
                mock.patch.object(app, "time_str", return_value="00:00"):
            with self.assertRaises(RuntimeError):
                app.generate_slots(7, "09:00", "12:00", 0, 1, cur=cur)
        self.assertTrue(cur.executemany.called)

    def test_generation_keeps_booked_slots_untouched(self):
        class GenCursor:
            def __init__(self):
                self.sql = []
                self.executed_many = []
                self.rowcount = 0
                self._one = None
                self._all = []
            def execute(self, statement, params=()):
                s = " ".join(statement.split())
                self.sql.append(s)
                if "SELECT id, name, duration, price FROM services" in s:
                    self._one = {"id": 7, "name": "Услуга", "duration": 60,
                                 "price": 1000, "break_min": 0}
                elif "UPDATE services" in s:
                    self.rowcount = 1
                elif "SELECT COUNT(*) AS cnt FROM slots" in s:
                    self._one = {"cnt": 1}
                elif "DELETE FROM slots" in s:
                    self.rowcount = 2
                elif "SELECT date, time FROM slots" in s:
                    self._all = []
            def executemany(self, statement, rows):
                self.executed_many.append((statement, rows))
            def fetchone(self): return self._one
            def fetchall(self): return self._all

        cur = GenCursor()
        conn = mock.MagicMock()
        conn.__enter__.return_value = conn
        conn.cursor.return_value.__enter__.return_value = cur
        state = {"step": "gen_confirm", "data": {
            "service_id": 7, "start": "09:00", "end": "10:00",
            "break_min": 10, "days": 1, "only_weekdays": False}}
        with mock.patch.object(app, "get_state", return_value=state), \
                mock.patch.object(app, "clear_state"), \
                mock.patch.object(app, "get_conn", return_value=conn), \
                mock.patch.object(app, "now_local",
                                  return_value=app.datetime(2026, 12, 20, 0, 0)), \
                mock.patch.object(app, "time_str", return_value="00:00"), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.handle_admin_callback(call("adm:gen_go", 999), "adm:gen_go")
        delete_sql = [s for s in cur.sql if "DELETE FROM slots" in s]
        self.assertTrue(delete_sql)
        self.assertIn("is_booked=0", delete_sql[0])
        self.assertIn("Сохранено записей клиентов: 1", safe_edit.call_args.args[1])

    def test_checked_write_and_blacklist_fail_closed(self):
        with mock.patch.object(app, "q_exec", return_value=-1):
            with self.assertRaises(app.DatabaseError):
                app.q_exec_checked("UPDATE clients SET name=%s", ("x",), min_rows=1)
            with self.assertRaises(app.DatabaseError):
                app.set_client_note(1, "x")
        with mock.patch.object(app, "q_one_checked", side_effect=app.DatabaseError("down")), \
                mock.patch.object(app, "alert_admin_error") as alert:
            self.assertTrue(app.is_client_blacklisted(1))
        alert.assert_called_once()

    def test_next_step_handlers_text_errors_and_false_success(self):
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app, "q_exec") as q_exec:
            app.save_new_faq(message(999, None))
        q_exec.assert_not_called()
        self.assertIn("Отправь текст", send_screen.call_args.args[1])
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app, "q_exec", return_value=-1), \
                mock.patch.object(app, "alert_admin_error"):
            app.save_new_faq(message(999, "Достаточно длинный текст FAQ"))
        self.assertIn("Не удалось сохранить", send_screen.call_args.args[1])
        state = {"step": "reply_to_q", "data": {"q_id": 3, "client_id": 1}}
        with mock.patch.object(app, "get_state", return_value=state), \
                mock.patch.object(app, "_safe_delete"), \
                mock.patch.object(app, "clear_state"), \
                mock.patch.object(app, "q_exec", return_value=1), \
                mock.patch.object(app, "q_one_checked", return_value={
                    "question_text": "Q", "confirmation_message_id": None}), \
                mock.patch.object(app.bot, "send_message", side_effect=RuntimeError("tg")), \
                mock.patch.object(app, "alert_admin_error"), \
                mock.patch.object(app, "send_screen") as send_screen:
            app.save_master_reply(message(999, "Ответ"))
        self.assertIn("не удалось отправить", send_screen.call_args.args[1].lower())

    def test_init_db_does_not_delete_reminders(self):
        def handler(sql, params, cur, conn):
            if "SELECT COUNT(*) FROM reminders" in " ".join(sql.split()):
                cur._one = (2,)
        conn = FakeConn(handler)
        with mock.patch.object(app, "get_conn", return_value=conn):
            app.init_db()
        self.assertFalse(any("DELETE FROM reminders" in sql for sql, _ in conn.executed))
        self.assertTrue(any("SELECT COUNT(*) FROM reminders" in " ".join(sql.split())
                            for sql, _ in conn.executed))

    def test_portfolio_scoped_empty_and_telegram_errors(self):
        with mock.patch.object(app, "_clear_active"), \
                mock.patch.object(app, "q_all_checked", return_value=[{"file_id": "f"}]) as q_all, \
                mock.patch.object(app.bot, "send_media_group", side_effect=RuntimeError("tg")), \
                mock.patch.object(app, "send_screen") as send_screen:
            app.send_portfolio_to(999, 999)
        self.assertIn("master_id", q_all.call_args.args[0])
        self.assertEqual(q_all.call_args.args[1], (app.ADMIN_ID,))
        self.assertIn("Не удалось загрузить", send_screen.call_args.args[1])
        with mock.patch.object(app, "send_screen") as send_screen:
            app.send_portfolio_chunk(999, [], 0, 0)
        self.assertIn("нет", send_screen.call_args.args[1].lower())
        with mock.patch.object(app.bot, "answer_callback_query"), \
                mock.patch.object(app, "is_admin", return_value=False), \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app, "_drop_question_prompt"):
            app.cmd_del_photo(message(1, "/del_photo"))
        self.assertIn("только мастер", send_screen.call_args.args[1])
        self.assertNotIn("Фото удалено", send_screen.call_args.args[1])

    def test_parallel_cross_service_booking_is_serialized_by_date_lock(self):
        import threading
        lock = threading.Lock()
        barrier = threading.Barrier(2)
        shared = {"is_booked": 0, "client_id": None}
        tls = threading.local()

        class Cur:
            def __init__(self, conn):
                self.conn = conn
                self.rowcount = 0
                self._one = None
                self._all = []
                self._locked = False
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def execute(self, sql, params=()):
                s = " ".join(sql.split())
                if "pg_advisory_xact_lock" in s:
                    self._locked = lock.acquire(timeout=5)
                    self.conn._held_lock = self._locked
                elif "SELECT s.service_id, s.date, sv.duration, sv.break_min" in s:
                    self._one = {"service_id": 1, "date": "2099-01-01",
                                 "duration": 60, "break_min": 0}
                elif "FROM slots s" in s and "FOR UPDATE OF s" in s:
                    self._all = [{
                        "id": 5, "time": "10:00", "is_booked": shared["is_booked"],
                        "client_id": shared["client_id"], "service_id": 1,
                        "duration": 60, "break_min": 0,
                    }]
                elif "UPDATE slots" in s:
                    if shared["is_booked"] == 0:
                        shared["is_booked"] = 1
                        shared["client_id"] = self.conn.user
                        self.rowcount = 1
                    else:
                        self.rowcount = 0
            def fetchone(self): return self._one
            def fetchall(self): return self._all

        class Conn:
            def __init__(self, user):
                self.user = user
                self._held_lock = False
            def __enter__(self): return self
            def __exit__(self, exc_type, exc, tb):
                if self._held_lock and lock.locked():
                    lock.release()
                return False
            def cursor(self, cursor_factory=None): return Cur(self)

        def get_conn(): return Conn(tls.user)
        results = []
        def worker(uid):
            tls.user = uid
            barrier.wait()
            results.append(app.book_slot(5, uid, f"U{uid}"))
        with mock.patch.object(app, "get_conn", side_effect=get_conn):
            threads = [threading.Thread(target=worker, args=(u,)) for u in (1, 2)]
            for t in threads: t.start()
            for t in threads: t.join(timeout=5)
        self.assertEqual(sorted(results), ["busy", "created"])
        self.assertEqual(shared["is_booked"], 1)

    def test_dbfree_success_marks_reminders(self):
        state = {"step": "dbfree_confirm",
                 "data": {"slot_ids": [5], "expires_at": app.time.time() + 100}}
        def handler(sql, params, cur, conn):
            s = " ".join(sql.split())
            if "SELECT id, date FROM slots" in s:
                cur._all = [{"id": 5, "date": "2099-01-01"}]
            elif "SELECT id FROM slots" in s:
                cur._all = [{"id": 5}]
            elif "UPDATE slots" in s:
                cur.rowcount = 1
        conn = FakeConn(handler)
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "get_state", return_value=state), \
                mock.patch.object(app, "clear_state"), \
                mock.patch.object(app, "get_conn", return_value=conn), \
                mock.patch.object(app, "send_screen") as send_screen:
            app.cmd_dbfree_yes(message(999, "/dbfree_yes"))
        self.assertIn("Освобождено будущих слотов: 1", send_screen.call_args.args[1])
        self.assertTrue(any("UPDATE reminders SET is_sent = 1" in sql
                            for sql, _ in conn.executed))
        self.assertTrue(any("is_booked = 1" in sql and "date > %s" in sql
                            for sql, _ in conn.executed))

    def test_portfolio_delete_not_owned_and_invalid_index(self):
        with mock.patch.object(app.bot, "answer_callback_query"), \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app, "q_exec", return_value=0), \
                mock.patch.object(app, "safe_edit") as safe_edit, \
                mock.patch.object(app, "alert_admin_error"), \
                mock.patch.object(app, "cmd_del_photo") as cmd_del_photo:
            app.on_callback(call("delport:5", 999))
        cmd_del_photo.assert_not_called()
        self.assertIn("Не удалось удалить", safe_edit.call_args.args[1])
        with mock.patch.object(app.bot, "answer_callback_query"), \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app, "q_all_checked", return_value=[]), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.on_callback(call("port:0", 999))
        self.assertIn("пока нет фото", safe_edit.call_args.args[1])
        with mock.patch.object(app.bot, "answer_callback_query"), \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.on_callback(call("port:bad", 999))
        self.assertIn("Некорректн", safe_edit.call_args.args[1])


class FinalThreeFixesTest(unittest.TestCase):
    def setUp(self):
        self._old_tz = app.salon_tz_name()
        app._set_active_timezone("Europe/Moscow")
        self._old_env_tz = os.environ.get("BOT_TIMEZONE")

    def tearDown(self):
        app._set_active_timezone(self._old_tz)
        if self._old_env_tz is None:
            os.environ.pop("BOT_TIMEZONE", None)
        else:
            os.environ["BOT_TIMEZONE"] = self._old_env_tz
        app.set_preview(999, False)
        app.clear_state(999)

    def _book_handler(self, booked_id, client_id):
        def handler(sql, params, cur, conn):
            s = " ".join(sql.split())
            if "SELECT s.service_id, s.date, sv.duration, sv.break_min" in s:
                cur._one = {"service_id": 1, "date": "2099-01-01",
                            "duration": 60, "break_min": 0}
            elif "FROM slots s" in s and "FOR UPDATE OF s" in s:
                cur._all = [{
                    "id": 5, "time": "10:00", "is_booked": 1,
                    "client_id": client_id, "service_id": 1,
                    "duration": 60, "break_min": 0,
                }]
        return handler

    def test_book_slot_occupied_without_client_id_is_safe(self):
        conn = FakeConn(self._book_handler(5, None))
        with mock.patch.object(app, "get_conn", return_value=conn):
            result = app.book_slot(5, 42, "Новый")
        self.assertEqual(result, "busy")
        self.assertFalse(any("UPDATE slots" in sql for sql, _ in conn.executed))

    def test_book_slot_occupied_by_other_or_owner(self):
        conn_other = FakeConn(self._book_handler(5, 77))
        with mock.patch.object(app, "get_conn", return_value=conn_other):
            self.assertEqual(app.book_slot(5, 42, "Новый"), "busy")
        self.assertFalse(any("UPDATE slots" in sql for sql, _ in conn_other.executed))
        conn_own = FakeConn(self._book_handler(5, 42))
        with mock.patch.object(app, "get_conn", return_value=conn_own):
            self.assertEqual(app.book_slot(5, 42, "Свой"), "already")
        self.assertFalse(any("UPDATE slots" in sql for sql, _ in conn_own.executed))

    def test_dbfree_preview_empty_success_and_read_error(self):
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "q_all_checked", return_value=[]), \
                mock.patch.object(app, "set_state") as set_state, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.cmd_dbfree(message(999, "/dbfree"))
        set_state.assert_not_called()
        self.assertIn("Нет активных будущих записей", send_screen.call_args.args[1])
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "q_all_checked", side_effect=app.DatabaseError("down")), \
                mock.patch.object(app, "set_state") as set_state, \
                mock.patch.object(app, "q_exec") as q_exec, \
                mock.patch.object(app, "alert_admin_error") as alert, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.cmd_dbfree(message(999, "/dbfree"))
        set_state.assert_not_called()
        q_exec.assert_not_called()
        alert.assert_called_once()
        self.assertIn("Не удалось получить список записей", send_screen.call_args.args[1])

    def test_timezone_default_and_manual_switch(self):
        self.assertEqual(app.salon_tz_name(), "Europe/Moscow")
        self.assertIsNotNone(app.now_local().tzinfo)
        events = []
        class Cur:
            def __init__(self):
                self._one = None
                self.rowcount = 0
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def execute(self, sql, params=()):
                s = " ".join(sql.split())
                events.append((s, params))
                if "pg_try_advisory_lock" in s:
                    self._one = {"locked": True}
                elif "SELECT value FROM config" in s:
                    self._one = {"value": "Europe/Moscow"}
                elif "FROM slots s" in s and "JOIN services" in s:
                    self._one = None
                elif "pg_advisory_unlock" in s:
                    self._one = (True,)
                else:
                    self.rowcount = 1
            def fetchone(self): return self._one
            def fetchall(self): return []
        class Conn:
            def __init__(self): self.autocommit = False; self.commits = 0
            def cursor(self, cursor_factory=None): return Cur()
            def commit(self): self.commits += 1
            def rollback(self): pass
            def close(self): pass
        conn = Conn()
        with mock.patch.object(app.psycopg2, "connect", return_value=conn):
            self.assertTrue(app.set_salon_timezone("Asia/Yekaterinburg"))
        self.assertEqual(app.salon_tz_name(), "Asia/Yekaterinburg")
        self.assertIn("ZoneInfo", type(app.salon_tz()).__name__)
        self.assertTrue(any("INSERT INTO config" in s and "Asia/Yekaterinburg" in str(p)
                            for s, p in events))
        self.assertFalse(app.set_salon_timezone("No/Such_Zone"))
        self.assertEqual(app.salon_tz_name(), "Asia/Yekaterinburg")

    def test_timezone_reschedule_future_reminders_keeps_sent_and_dedupes(self):
        events = []
        class Cur:
            def fetchone(self): return None
            def fetchall(self): return []
        cur = mock.MagicMock()
        cur.fetchall.side_effect = [
            [{"id": 5, "client_id": 1, "date": "2099-01-01", "time": "10:00",
              "service_name": "Услуга"}],
            [{"id": 10, "kind": "confirm"}, {"id": 11, "kind": "confirm"},
             {"id": 12, "kind": "nudge"}],
        ]
        now_utc = app.datetime(2098, 12, 30, 12, 0, tzinfo=app.timezone.utc)
        count = app._reschedule_future_reminders_in_tx(
            cur, "Asia/Yekaterinburg", now_utc
        )
        sqls = [" ".join(c.args[0].split()) for c in cur.execute.call_args_list]
        self.assertEqual(count, 2)
        self.assertTrue(any("is_sent = 0" in s for s in sqls))
        self.assertTrue(any("UPDATE reminders SET user_id" in s and "2098-12-31 10:00" in str(c.args)
                            for c, s in zip(cur.execute.call_args_list, sqls)))
        self.assertTrue(any("UPDATE reminders SET is_sent = 1" in s for s in sqls))
        self.assertFalse(any("is_sent = 1" in str(c.args) and "2098" in str(c.args)
                             for c in cur.execute.call_args_list))
        self.assertFalse(any("INSERT INTO reminders" in s for s in sqls))

    def test_timezone_change_error_keeps_active_zone(self):
        with mock.patch.object(app.psycopg2, "connect", side_effect=RuntimeError("db down")):
            self.assertFalse(app.set_salon_timezone("Asia/Yekaterinburg"))
        self.assertEqual(app.salon_tz_name(), "Europe/Moscow")

    def test_sync_timezone_from_env_manual_owner_update(self):
        os.environ["BOT_TIMEZONE"] = "Asia/Yekaterinburg"
        with mock.patch.object(app, "q_one", return_value={"value": "Europe/Moscow"}), \
                mock.patch.object(app, "_confirm_salon_timezone", return_value={"ok": True}) as confirm:
            app.sync_salon_timezone_from_env()
        confirm.assert_called_once_with("Asia/Yekaterinburg")


class MoveFakeDB:
    """Транзакционный in-memory fake только для unit/mock-тестов move_booking()."""

    def __init__(self, services, slots, reminders=None, fail_insert_at=None):
        self.services = copy.deepcopy(services)
        self.slots = copy.deepcopy(slots)
        self.reminders = copy.deepcopy(reminders or [])
        self.fail_insert_at = fail_insert_at
        self.insert_attempts = 0
        self.advisory_order = []
        self.sql_log = []
        self._locks = {}
        self._mu = threading.RLock()
        self._next_reminder_id = max(
            [row["id"] for row in self.reminders] + [0]
        ) + 1

    def lock_for(self, key):
        with self._mu:
            return self._locks.setdefault(key, threading.Lock())

    def get_conn(self):
        return MoveFakeConn(self)


class MoveFakeConn:
    def __init__(self, db):
        self.db = db
        self.held_locks = []
        self._tx_started = False
        self._slots = {}
        self._reminders = []
        self._base_slots = {}
        self._base_reminders = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if self._tx_started and exc_type is None:
                self._commit_tx()
        finally:
            while self.held_locks:
                self.held_locks.pop().release()
        return False

    def cursor(self, cursor_factory=None):
        return MoveFakeCursor(self)

    def _ensure_tx(self):
        if self._tx_started:
            return
        with self.db._mu:
            self._base_slots = copy.deepcopy(self.db.slots)
            self._base_reminders = copy.deepcopy(self.db.reminders)
            self._slots = copy.deepcopy(self.db.slots)
            self._reminders = copy.deepcopy(self.db.reminders)
        self._tx_started = True

    def _commit_tx(self):
        with self.db._mu:
            for slot_id, row in self._slots.items():
                if self._base_slots.get(slot_id) != row:
                    self.db.slots[slot_id] = copy.deepcopy(row)
            base_rem = {row["id"]: row for row in self._base_reminders}
            for row in self._reminders:
                if base_rem.get(row["id"]) == row:
                    continue
                idx = next(
                    (i for i, item in enumerate(self.db.reminders)
                     if item["id"] == row["id"]),
                    None,
                )
                if idx is None:
                    self.db.reminders.append(copy.deepcopy(row))
                else:
                    self.db.reminders[idx] = copy.deepcopy(row)


class MoveFakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._one = None
        self._all = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        self.conn.db.sql_log.append((s, params))
        self._one = None
        self._all = []
        self.rowcount = 0
        db = self.conn.db

        if "pg_advisory_xact_lock" in s:
            lock = db.lock_for(params[0])
            if not lock.acquire(timeout=5):
                raise TimeoutError(f"Не получена advisory-lock {params[0]}")
            self.conn.held_locks.append(lock)
            db.advisory_order.append(params[0])
            return
        if s.startswith("SELECT id, date FROM slots WHERE id IN"):
            ids = tuple(params)
            with db._mu:
                self._all = [
                    {"id": slot_id, "date": db.slots[slot_id]["date"]}
                    for slot_id in ids if slot_id in db.slots
                ]
            return
        if "FROM slots s LEFT JOIN services sv" in s:
            self.conn._ensure_tx()
            dates = set(params)
            rows = []
            for slot_id in sorted(self.conn._slots):
                slot = self.conn._slots[slot_id]
                if slot["date"] not in dates:
                    continue
                row = dict(slot)
                service = db.services.get(slot["service_id"], {})
                row.update(
                    duration=service.get("duration"),
                    break_min=service.get("break_min"),
                    service_name=service.get("name"),
                )
                rows.append(row)
            self._all = rows
            return
        if s.startswith("UPDATE slots SET is_booked = 0"):
            self.conn._ensure_tx()
            old_id, user_id = params
            slot = self.conn._slots.get(old_id)
            if (slot and slot["is_booked"] == 1
                    and slot["client_id"] == user_id):
                slot.update(is_booked=0, client_id=None, client_name=None)
                self.rowcount = 1
            return
        if s.startswith("UPDATE slots SET is_booked = 1"):
            self.conn._ensure_tx()
            user_id, client_name, new_id = params
            slot = self.conn._slots.get(new_id)
            if slot and slot["is_booked"] == 0:
                slot.update(
                    is_booked=1, client_id=user_id, client_name=client_name
                )
                self.rowcount = 1
            return
        if s.startswith("UPDATE reminders SET is_sent = 1"):
            self.conn._ensure_tx()
            old_id = params[0]
            changed = 0
            for row in self.conn._reminders:
                if row["slot_id"] == old_id and row["is_sent"] == 0:
                    row["is_sent"] = 1
                    changed += 1
            self.rowcount = changed
            return
        if "SELECT 1 FROM reminders WHERE slot_id" in s:
            self.conn._ensure_tx()
            slot_id, kind = params
            found = any(
                row["slot_id"] == slot_id and row["kind"] == kind
                and row["is_sent"] == 0
                for row in self.conn._reminders
            )
            self._one = {"?column?": 1} if found else None
            return
        if s.startswith("INSERT INTO reminders"):
            self.conn._ensure_tx()
            db.insert_attempts += 1
            if (db.fail_insert_at is not None
                    and db.insert_attempts == db.fail_insert_at):
                raise RuntimeError("injected reminder failure")
            user_id, text, remind_time, slot_id, kind = params
            with db._mu:
                reminder_id = db._next_reminder_id
                db._next_reminder_id += 1
            self.conn._reminders.append({
                "id": reminder_id,
                "user_id": user_id,
                "text": text,
                "remind_time": remind_time,
                "slot_id": slot_id,
                "kind": kind,
                "is_sent": 0,
            })
            self.rowcount = 1
            return
        raise AssertionError(f"Неожиданный SQL в MoveFakeCursor: {s}")


class MoveBookingFixesTest(unittest.TestCase):
    FUTURE_A = "2099-01-01"
    FUTURE_B = "2099-01-02"
    PAST = "2000-01-01"

    def _db(self, extra_slots=(), reminders=None,
            fail_insert_at=None, slot2_overrides=None):
        services = {
            1: {"name": "Услуга A", "duration": 60, "break_min": 0},
            2: {"name": "Услуга B", "duration": 30, "break_min": 15},
        }
        slots = {
            1: {
                "id": 1, "service_id": 1, "date": self.FUTURE_A, "time": "10:00",
                "is_booked": 1, "client_id": 42, "client_name": "Анна",
            },
            2: {
                "id": 2, "service_id": 1, "date": self.FUTURE_A, "time": "12:00",
                "is_booked": 0, "client_id": None, "client_name": None,
            },
        }
        if slot2_overrides:
            slots[2].update(slot2_overrides)
        for slot in extra_slots:
            slots[slot["id"]] = copy.deepcopy(slot)
        return MoveFakeDB(services, slots, reminders, fail_insert_at)

    def _slot(self, slot_id, service_id, date, time_hm, booked=0,
              client_id=None, client_name=None):
        return {
            "id": slot_id, "service_id": service_id, "date": date,
            "time": time_hm, "is_booked": booked,
            "client_id": client_id, "client_name": client_name,
        }

    def _run_move(self, db, old_id=1, new_id=2, user_id=42):
        with mock.patch.object(app, "get_conn", db.get_conn):
            return app.move_booking(old_id, new_id, user_id)

    def _run_concurrent(self, db, tasks):
        barrier = threading.Barrier(len(tasks))
        results = [None] * len(tasks)
        errors = []

        def worker(index, old_id, new_id, user_id):
            try:
                barrier.wait(timeout=3)
                results[index] = app.move_booking(old_id, new_id, user_id)
            except Exception as exc:
                errors.append(exc)

        started = time.monotonic()
        with mock.patch.object(app, "get_conn", db.get_conn):
            threads = [
                threading.Thread(target=worker, args=(i, *task))
                for i, task in enumerate(tasks)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertLess(time.monotonic() - started, 5)
        return results

    def test_01_successful_move_to_free_slot(self):
        db = self._db()
        self.assertTrue(self._run_move(db))
        self.assertEqual(db.slots[2]["is_booked"], 1)
        self.assertEqual(db.slots[2]["client_id"], 42)

    def test_02_reject_move_to_occupied_slot(self):
        db = self._db(slot2_overrides={
            "is_booked": 1, "client_id": 77, "client_name": "Другой",
        })
        self.assertEqual(self._run_move(db), "busy")
        self.assertEqual(db.slots[1]["is_booked"], 1)
        self.assertEqual(db.slots[1]["client_id"], 42)
        self.assertEqual(db.slots[2]["client_id"], 77)
        self.assertFalse(any("UPDATE slots" in s for s, _ in db.sql_log))

    def test_03_reject_move_to_past_time(self):
        db = self._db(slot2_overrides={"date": self.PAST})
        self.assertEqual(self._run_move(db), "late")
        self.assertEqual(db.slots[1]["is_booked"], 1)
        self.assertEqual(db.slots[2]["is_booked"], 0)
        self.assertFalse(any("UPDATE slots" in s for s, _ in db.sql_log))

    def test_04_reject_overlap_with_other_service(self):
        other = self._slot(
            3, 2, self.FUTURE_A, "12:30", booked=1,
            client_id=77, client_name="Другой",
        )
        db = self._db(extra_slots=[other])
        self.assertEqual(self._run_move(db), "busy")
        self.assertEqual(db.slots[1]["is_booked"], 1)
        self.assertEqual(db.slots[2]["is_booked"], 0)
        self.assertFalse(any("UPDATE slots" in s for s, _ in db.sql_log))

    def test_05_success_without_cross_service_overlap(self):
        before = self._slot(
            3, 2, self.FUTURE_A, "11:00", booked=1,
            client_id=77, client_name="Другой",
        )
        after = self._slot(
            4, 2, self.FUTURE_A, "13:30", booked=1,
            client_id=78, client_name="Третий",
        )
        db = self._db(extra_slots=[before, after])
        self.assertTrue(self._run_move(db))
        self.assertEqual(db.slots[3]["client_id"], 77)
        self.assertEqual(db.slots[4]["client_id"], 78)
        self.assertEqual(db.slots[2]["client_id"], 42)

    def test_06_old_freed_new_booked_state_consistent(self):
        db = self._db()
        self.assertTrue(self._run_move(db))
        self.assertEqual(
            (db.slots[1]["is_booked"], db.slots[1]["client_id"],
             db.slots[1]["client_name"]),
            (0, None, None),
        )
        self.assertEqual(
            (db.slots[2]["is_booked"], db.slots[2]["client_id"],
             db.slots[2]["client_name"]),
            (1, 42, "Анна"),
        )

    def test_07_concurrent_moves_to_same_slot(self):
        second_old = self._slot(
            4, 1, self.FUTURE_A, "15:00", booked=1,
            client_id=43, client_name="Борис",
        )
        db = self._db(extra_slots=[second_old])
        results = self._run_concurrent(
            db, [(1, 2, 42), (4, 2, 43)],
        )
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count("busy"), 1)
        self.assertEqual(db.slots[2]["is_booked"], 1)
        winner = db.slots[2]["client_id"]
        self.assertIn(winner, (42, 43))
        self.assertEqual(db.slots[1 if winner == 42 else 4]["is_booked"], 0)
        self.assertEqual(db.slots[4 if winner == 42 else 1]["client_id"],
                         43 if winner == 42 else 42)

    def test_08_concurrent_overlapping_moves_different_services(self):
        old_b = self._slot(
            4, 2, self.FUTURE_A, "09:00", booked=1,
            client_id=43, client_name="Борис",
        )
        target_b = self._slot(5, 2, self.FUTURE_A, "12:30")
        db = self._db(extra_slots=[old_b, target_b])
        results = self._run_concurrent(
            db, [(1, 2, 42), (4, 5, 43)],
        )
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count("busy"), 1)
        targets = [db.slots[2]["is_booked"], db.slots[5]["is_booked"]]
        self.assertEqual(sum(targets), 1)

    def test_09_concurrent_moves_do_not_double_book(self):
        old_b = self._slot(
            4, 2, self.FUTURE_A, "09:00", booked=1,
            client_id=43, client_name="Борис",
        )
        target_b = self._slot(5, 2, self.FUTURE_A, "12:15")
        db = self._db(extra_slots=[old_b, target_b])
        results = self._run_concurrent(
            db, [(1, 2, 42), (4, 5, 43)],
        )
        self.assertEqual(results.count(True), 1)
        booked = [
            row for row in db.slots.values()
            if row["date"] == self.FUTURE_A and row["is_booked"]
        ]
        for i, left in enumerate(booked):
            left_len = (
                db.services[left["service_id"]]["duration"]
                + db.services[left["service_id"]]["break_min"]
            )
            left_start = app.hm_to_min(left["time"])
            for right in booked[i + 1:]:
                right_len = (
                    db.services[right["service_id"]]["duration"]
                    + db.services[right["service_id"]]["break_min"]
                )
                right_start = app.hm_to_min(right["time"])
                self.assertFalse(
                    left_start < right_start + right_len
                    and right_start < left_start + left_len
                )
        self.assertNotEqual(db.slots[2]["is_booked"], db.slots[5]["is_booked"])

    def test_10_no_deadlock_opposite_date_moves(self):
        target_b = self._slot(2, 1, self.FUTURE_B, "12:00")
        old_b = self._slot(
            4, 1, self.FUTURE_B, "15:00", booked=1,
            client_id=43, client_name="Борис",
        )
        target_a = self._slot(5, 1, self.FUTURE_A, "16:00")
        db = self._db(extra_slots=[target_b, old_b, target_a])
        # Встречные переносы: A -> B и B -> A. Даты блокируются в одном
        # отсортированном порядке, поэтому взаимной блокировки нет.
        results = self._run_concurrent(
            db, [(1, 2, 42), (4, 5, 43)],
        )
        self.assertEqual(results, [True, True])
        self.assertEqual(
            db.advisory_order[:2],
            [f"booking:{self.FUTURE_A}", f"booking:{self.FUTURE_B}"],
        )

    def test_11_old_pending_reminders_are_cancelled(self):
        reminders = [
            {"id": 101, "user_id": 42, "text": "c", "remind_time": "2098-12-31 12:00",
             "slot_id": 1, "kind": "confirm", "is_sent": 0},
            {"id": 102, "user_id": 42, "text": "n", "remind_time": "2099-01-01 09:00",
             "slot_id": 1, "kind": "nudge", "is_sent": 0},
        ]
        db = self._db(reminders=reminders)
        self.assertTrue(self._run_move(db))
        old_rows = [row for row in db.reminders if row["slot_id"] == 1]
        self.assertEqual(len(old_rows), 2)
        self.assertTrue(all(row["is_sent"] == 1 for row in old_rows))
        self.assertFalse(any("DELETE FROM reminders" in s for s, _ in db.sql_log))

    def test_12_old_sent_reminders_are_preserved(self):
        sent = {
            "id": 101, "user_id": 42, "text": "already sent",
            "remind_time": "2098-12-31 12:00", "slot_id": 1,
            "kind": "confirm", "is_sent": 1,
        }
        pending = {
            "id": 102, "user_id": 42, "text": "pending",
            "remind_time": "2099-01-01 09:00", "slot_id": 1,
            "kind": "nudge", "is_sent": 0,
        }
        db = self._db(reminders=[sent, pending])
        self.assertTrue(self._run_move(db))
        saved = next(row for row in db.reminders if row["id"] == 101)
        self.assertEqual(saved, sent)
        changed = next(row for row in db.reminders if row["id"] == 102)
        self.assertEqual(changed["is_sent"], 1)
        self.assertFalse(any("DELETE FROM reminders" in s for s, _ in db.sql_log))

    def test_13_new_slot_reminders_are_created(self):
        db = self._db()
        self.assertTrue(self._run_move(db))
        new_rows = [row for row in db.reminders if row["slot_id"] == 2]
        self.assertEqual({row["kind"] for row in new_rows}, {"confirm", "nudge"})
        self.assertTrue(all(row["is_sent"] == 0 for row in new_rows))
        by_kind = {row["kind"]: row for row in new_rows}
        self.assertEqual(by_kind["confirm"]["remind_time"], "2098-12-31 12:00")
        self.assertEqual(by_kind["nudge"]["remind_time"], "2099-01-01 09:00")

    def test_14_repeated_call_does_not_duplicate_pending(self):
        existing = {
            "id": 201, "user_id": 42, "text": "existing",
            "remind_time": "2098-12-31 12:00", "slot_id": 2,
            "kind": "confirm", "is_sent": 0,
        }
        db = self._db(reminders=[existing])
        self.assertTrue(self._run_move(db))
        confirm_rows = [
            row for row in db.reminders
            if row["slot_id"] == 2 and row["kind"] == "confirm"
            and row["is_sent"] == 0
        ]
        self.assertEqual(len(confirm_rows), 1)
        pending_before = copy.deepcopy(db.reminders)
        self.assertIsNone(self._run_move(db))
        self.assertEqual(db.reminders, pending_before)

    def test_15_mid_transfer_error_rolls_back(self):
        reminder = {
            "id": 101, "user_id": 42, "text": "old",
            "remind_time": "2098-12-31 12:00", "slot_id": 1,
            "kind": "confirm", "is_sent": 0,
        }
        db = self._db(reminders=[reminder], fail_insert_at=1)
        self.assertIsNone(self._run_move(db))
        self.assertEqual(db.slots[1]["is_booked"], 1)
        self.assertEqual(db.slots[1]["client_id"], 42)
        self.assertEqual(db.slots[2]["is_booked"], 0)
        self.assertEqual(db.reminders, [reminder])

    def test_16_rollback_keeps_slots_and_reminders_consistent(self):
        reminders = [
            {"id": 101, "user_id": 42, "text": "old confirm",
             "remind_time": "2098-12-31 12:00", "slot_id": 1,
             "kind": "confirm", "is_sent": 0},
            {"id": 102, "user_id": 42, "text": "old nudge",
             "remind_time": "2099-01-01 09:00", "slot_id": 1,
             "kind": "nudge", "is_sent": 0},
        ]
        db = self._db(reminders=reminders, fail_insert_at=2)
        slots_before = copy.deepcopy(db.slots)
        reminders_before = copy.deepcopy(db.reminders)
        self.assertIsNone(self._run_move(db))
        self.assertEqual(db.insert_attempts, 2)
        self.assertEqual(db.slots, slots_before)
        self.assertEqual(db.reminders, reminders_before)
        self.assertEqual(db.slots[1]["is_booked"], 1)
        self.assertEqual(db.slots[2]["is_booked"], 0)
        self.assertTrue(all(row["is_sent"] == 0 for row in db.reminders))


if __name__ == "__main__":
    unittest.main()
