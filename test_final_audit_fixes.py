import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from test_update import app, call, labels
from test_fixes import MoveFakeDB


def text_message(user_id, text, message_id=1):
    return SimpleNamespace(
        chat=SimpleNamespace(id=user_id, type="private"),
        from_user=SimpleNamespace(id=user_id, first_name="Test", username="test"),
        message_id=message_id,
        text=text,
    )


class Fix1QuestionStateTests(unittest.TestCase):
    def tearDown(self):
        app.set_preview(999, False)
        app.clear_state(1)
        app.clear_state(999)
        app._question_prompts.pop(1, None)

    def test_faq_then_portfolio_then_text_is_not_sent_as_question(self):
        app.set_state(1, "await_client_question")
        msg = text_message(1, app.BTN_PORTFOLIO)
        with mock.patch.object(app, "_drop_tap"), \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app, "send_portfolio_to"):
            app.show_portfolio(msg)
        self.assertIsNone(app.get_state(1))

        with mock.patch.object(app, "_submit_client_question") as submit, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.on_text(text_message(1, "Просто текст после портфолио"))
        submit.assert_not_called()
        self.assertIsNone(app.get_state(1))
        self.assertIn("Я всего лишь бот", send_screen.call_args.args[1])

    def test_faq_question_is_saved_and_sent_normally(self):
        app.set_state(1, "await_client_question")
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "q_one", return_value={"id": 5}) as q_one, \
                mock.patch.object(app, "notify_admin") as notify_admin, \
                mock.patch.object(app, "safe_send", return_value=SimpleNamespace(message_id=50)), \
                mock.patch.object(app, "_cleanup_question") as cleanup:
            app.on_text(text_message(1, "Сколько стоит стрижка?"))
        q_one.assert_called_once()
        self.assertIn("INSERT INTO questions", q_one.call_args.args[0])
        notify_admin.assert_called_once()
        cleanup.assert_called_once()
        self.assertIsNone(app.get_state(1))

    def test_faq_back_and_reopen_allows_question(self):
        app.set_state(1, "await_client_question")
        with mock.patch.object(app.bot, "answer_callback_query"), \
                mock.patch.object(app, "_cancel_portfolio_upload"), \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app, "_clear_active"), \
                mock.patch.object(app, "send_screen"):
            app.on_callback(call("back_to_main", 1))
        self.assertIsNone(app.get_state(1))

        def reopen(chat_id, user_id):
            app.set_state(user_id, "await_client_question")

        with mock.patch.object(app, "_drop_tap"), \
                mock.patch.object(app, "_open_faq_screen", side_effect=reopen) as open_faq:
            app.faq_contact(text_message(1, app.BTN_FAQ))
        open_faq.assert_called_once()
        self.assertEqual(app.get_state(1)["step"], "await_client_question")

        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "q_one", return_value={"id": 6}), \
                mock.patch.object(app, "notify_admin"), \
                mock.patch.object(app, "safe_send", return_value=SimpleNamespace(message_id=51)), \
                mock.patch.object(app, "_cleanup_question"):
            app.on_text(text_message(1, "Повторный вопрос после возврата"))
        self.assertIsNone(app.get_state(1))

    def test_repeated_section_transitions_leave_no_stale_state(self):
        for _ in range(2):
            app.set_state(1, "await_client_question")
            with mock.patch.object(app, "_drop_question_prompt"):
                app.pre_handle_pending_actions(text_message(1, app.BTN_PORTFOLIO))
            self.assertIsNone(app.get_state(1))

            app.set_state(1, "await_client_question")
            with mock.patch.object(app.bot, "answer_callback_query"), \
                    mock.patch.object(app, "_cancel_portfolio_upload"), \
                    mock.patch.object(app, "_drop_question_prompt"), \
                    mock.patch.object(app, "send_portfolio_to"):
                app.on_callback(call("start:portfolio", 1))
            self.assertIsNone(app.get_state(1))


class Fix2ConfirmVisitTests(unittest.TestCase):
    def setUp(self):
        self.slot = {
            "id": 5, "service_id": 1, "date": "2099-01-01", "time": "10:00",
            "is_booked": 1, "client_id": 42, "client_name": "Клиент",
            "service_name": "Услуга", "price": 1000, "duration": 60,
        }

    def tearDown(self):
        app.set_preview(999, False)

    def _run(self, *, q_exec_checked=None, get_slot=None):
        c = call("cf:5", 42)
        with mock.patch.object(app, "get_slot", return_value=get_slot), \
                mock.patch.object(app, "q_exec_checked", **(q_exec_checked or {"return_value": 1})) as checked, \
                mock.patch.object(app, "alert_admin_error") as alert, \
                mock.patch.object(app, "_call_screen") as screen, \
                mock.patch.object(app, "notify_admin") as notify:
            app.confirm_visit(c, 5)
        return screen, notify, alert, checked

    def test_successful_update_shows_success(self):
        screen, notify, alert, checked = self._run(q_exec_checked={"return_value": 1}, get_slot=dict(self.slot))
        self.assertIn("Спасибо, ждём вас", screen.call_args.args[1])
        checked.assert_called_once()
        notify.assert_called_once()
        alert.assert_not_called()

    def test_q_exec_minus_one_does_not_show_success(self):
        screen, notify, alert, _ = self._run(q_exec_checked={"side_effect": app.DatabaseError("db failure")}, get_slot=dict(self.slot))
        self.assertNotIn("Спасибо, ждём вас", screen.call_args.args[1])
        self.assertIn("Не удалось подтвердить", screen.call_args.args[1])
        notify.assert_not_called()
        alert.assert_called_once()

    def test_database_exception_does_not_show_success(self):
        c = call("cf:5", 42)
        with mock.patch.object(app, "get_slot", return_value=dict(self.slot)), \
                mock.patch.object(app, "q_exec", side_effect=RuntimeError("db down")), \
                mock.patch.object(app, "alert_admin_error") as alert, \
                mock.patch.object(app, "_call_screen") as screen, \
                mock.patch.object(app, "notify_admin") as notify:
            app.confirm_visit(c, 5)
        self.assertNotIn("Спасибо, ждём вас", screen.call_args.args[1])
        self.assertIn("Не удалось подтвердить", screen.call_args.args[1])
        notify.assert_not_called()
        alert.assert_called_once()

    def test_missing_slot_is_rejected_without_update(self):
        c = call("cf:5", 42)
        with mock.patch.object(app, "get_slot", return_value=None), \
                mock.patch.object(app, "q_exec_checked") as checked, \
                mock.patch.object(app, "_call_screen") as screen, \
                mock.patch.object(app, "notify_admin") as notify:
            app.confirm_visit(c, 5)
        checked.assert_not_called()
        notify.assert_not_called()
        self.assertIn("не найдена или уже отменена", screen.call_args.args[1])

    def test_repeated_click_is_idempotent_without_second_notification(self):
        c = call("cf:5", 42)
        with mock.patch.object(app, "get_slot", side_effect=[
                    dict(self.slot), dict(self.slot),
                    dict(self.slot, client_confirmed=1),
                ]), \
                mock.patch.object(app, "q_exec_checked", side_effect=[1, 0]) as checked, \
                mock.patch.object(app, "_call_screen") as screen, \
                mock.patch.object(app, "notify_admin") as notify, \
                mock.patch.object(app, "alert_admin_error") as alert:
            app.confirm_visit(c, 5)
            app.confirm_visit(c, 5)
        self.assertEqual(checked.call_count, 2)
        self.assertIn("Спасибо, ждём вас", screen.call_args_list[0].args[1])
        self.assertIn("уже подтверждена", screen.call_args_list[1].args[1])
        self.assertNotIn("Спасибо, ждём вас", screen.call_args_list[1].args[1])
        self.assertEqual(notify.call_count, 1)
        alert.assert_not_called()


class _ScheduleCursor:
    def __init__(self, conn):
        self.conn = conn
        self._one = None
        self._all = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        self.conn.sql_log.append((s, params))
        if "SELECT is_booked, client_id FROM slots" in s:
            self._one = {"is_booked": 1, "client_id": 42}
        elif "SELECT 1 FROM reminders" in s:
            self._one = {"?column?": 1} if params[1] in self.conn.existing_kinds else None
        elif s.startswith("INSERT INTO reminders"):
            self._one = None
            self.conn.inserted.append(params)
            self.conn.existing_kinds.add(params[4])
            self.rowcount = 1
        else:
            raise AssertionError("Unexpected SQL: " + s)

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


class _ScheduleConn:
    def __init__(self):
        self.sql_log = []
        self.inserted = []
        self.existing_kinds = set()
        self.commits = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def cursor(self, cursor_factory=None):
        return _ScheduleCursor(self)

    def commit(self):
        self.commits += 1


class Fix3ReminderSchedulingTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 22, 10, 0, tzinfo=timezone(timedelta(hours=3)))
        self.slot = {
            "id": 5, "service_id": 1, "date": "2099-01-01", "time": "10:00",
            "is_booked": 1, "client_id": 42, "client_name": "Клиент",
            "service_name": "Услуга", "price": 1000, "duration": 60,
        }

    def tearDown(self):
        app.set_preview(999, False)
        app.clear_state(999)

    def _run_schedule(self, conn=None, alert=None):
        conn = conn or _ScheduleConn()
        patches = [
            mock.patch.object(app, "now_local", return_value=self.now),
            mock.patch.object(app, "get_conn", **(conn if isinstance(conn, dict) else {"return_value": conn})),
            mock.patch.object(app, "alert_admin_error", **(alert or {})),
        ]
        for p in patches:
            p.start()
        try:
            result = app.schedule_slot_reminders(5, 42, "Услуга", "2099-01-01", "10:00")
        finally:
            for p in reversed(patches):
                p.stop()
        return result, conn

    def test_reminders_saved_successfully_and_repeat_is_idempotent(self):
        conn = _ScheduleConn()
        result, _ = self._run_schedule(conn=conn)
        self.assertEqual(result, "ok")
        self.assertEqual([p[4] for p in conn.inserted], ["confirm", "nudge"])
        self.assertIn("FOR UPDATE", conn.sql_log[0][0])

        result2, _ = self._run_schedule(conn=conn)
        self.assertEqual(result2, "ok")
        self.assertEqual([p[4] for p in conn.inserted], ["confirm", "nudge"])

    def test_schedule_error_is_reported_and_alerted(self):
        alerts = []
        result, _ = self._run_schedule(
            conn={"side_effect": RuntimeError("db down")},
            alert={"side_effect": lambda *a, **k: alerts.append(a)},
        )
        self.assertEqual(result, "error")
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0][0], "Создание напоминаний")

    def test_alert_failure_does_not_break_schedule_result(self):
        result, _ = self._run_schedule(
            conn={"side_effect": RuntimeError("db down")},
            alert={"side_effect": RuntimeError("telegram down")},
        )
        self.assertEqual(result, "error")

    def _do_book(self, schedule_patch, alert_patch=None):
        from contextlib import ExitStack
        slot = dict(self.slot, is_booked=0, client_id=None, client_name=None)
        c = call("conf:5", 1)
        c.from_user.username = "anna"
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(app, "is_preview", return_value=False))
            stack.enter_context(mock.patch.object(app, "is_admin", return_value=False))
            stack.enter_context(mock.patch.object(app, "is_client_blacklisted", return_value=False))
            stack.enter_context(mock.patch.object(app, "get_state", return_value=None))
            stack.enter_context(mock.patch.object(app, "get_client_name", return_value="Анна"))
            stack.enter_context(mock.patch.object(app, "get_slot", return_value=slot))
            book_slot = stack.enter_context(mock.patch.object(app, "book_slot", return_value="created"))
            safe_edit = stack.enter_context(mock.patch.object(app, "safe_edit"))
            stack.enter_context(mock.patch.object(app, "_delete_user_inputs"))
            stack.enter_context(mock.patch.object(app, "render_success_banner", return_value=None))
            stack.enter_context(mock.patch.object(app.bot, "send_chat_action"))
            schedule = stack.enter_context(mock.patch.object(app, "schedule_slot_reminders", **schedule_patch))
            alert = stack.enter_context(mock.patch.object(app, "alert_admin_error", **(alert_patch or {})))
            stack.enter_context(mock.patch.object(app, "get_client", return_value=None))
            stack.enter_context(mock.patch.object(app, "notify_admin"))
            app.do_book(c, 5)
        return safe_edit, book_slot, schedule, alert

    def test_do_book_success_keeps_reminder_promise(self):
        safe_edit, book_slot, schedule, alert = self._do_book({"return_value": "ok"})
        book_slot.assert_called_once()
        schedule.assert_called_once()
        self.assertIn("Накануне пришлем напоминание.", safe_edit.call_args.args[1])
        alert.assert_not_called()

    def test_do_book_reminder_failure_keeps_booking_and_removes_false_promise(self):
        safe_edit, book_slot, schedule, alert = self._do_book(
            {"side_effect": RuntimeError("reminder insert failed")}
        )
        book_slot.assert_called_once()
        schedule.assert_called_once()
        text = safe_edit.call_args.args[1]
        self.assertIn("Запись успешно оформлена", text)
        self.assertNotIn("Накануне пришлем напоминание", text)
        self.assertIn("Напоминания сейчас не настроены", text)
        alert.assert_called_once()

    def test_do_book_reminder_failure_with_broken_alert_does_not_raise(self):
        safe_edit, book_slot, schedule, alert = self._do_book(
            {"side_effect": RuntimeError("reminder insert failed")},
            alert_patch={"side_effect": RuntimeError("telegram down")},
        )
        book_slot.assert_called_once()
        self.assertIn("Запись успешно оформлена", safe_edit.call_args.args[1])
        self.assertNotIn("Накануне пришлем напоминание", safe_edit.call_args.args[1])
        alert.assert_called_once()


class Fix4TextStepsTests(unittest.TestCase):
    def setUp(self):
        self.slot = {
            "id": 5, "service_id": 1, "date": "2099-01-01", "time": "10:00",
            "is_booked": 0, "client_id": None, "client_name": None,
            "service_name": "Услуга", "price": 1000, "duration": 60,
        }

    def tearDown(self):
        app.set_preview(999, False)
        app.clear_state(1)
        app.clear_state(999)

    def test_await_name_db_error_preserves_state_and_retry_succeeds(self):
        app.set_state(1, "await_name", slot_id=5)
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "get_slot", return_value=dict(self.slot)), \
                mock.patch.object(app, "save_client", side_effect=app.DatabaseError("db")) as save, \
                mock.patch.object(app, "alert_admin_error") as alert, \
                mock.patch.object(app, "send_screen") as screen, \
                mock.patch.object(app, "ask_phone") as ask:
            app.on_text(text_message(1, "Иван"))
        self.assertEqual(app.get_state(1)["step"], "await_name")
        self.assertEqual(app.get_state(1)["data"]["slot_id"], 5)
        self.assertIn("Не удалось сохранить имя", screen.call_args.args[1])
        alert.assert_called_once()
        ask.assert_not_called()
        save.assert_called_once()

        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "get_slot", return_value=dict(self.slot)), \
                mock.patch.object(app, "save_client") as save, \
                mock.patch.object(app, "ask_phone") as ask, \
                mock.patch.object(app, "send_screen"):
            app.on_text(text_message(1, "Иван"))
        self.assertIsNone(app.get_state(1))
        save.assert_called_once()
        ask.assert_called_once()

    def test_svc_price_db_error_preserves_state_and_retry_succeeds(self):
        app.set_state(999, "svc_price", name="Стрижка", duration=60)
        with mock.patch.object(app, "is_preview", return_value=False), \
                mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "_delete_user_inputs") as delete_inputs, \
                mock.patch.object(app, "q_exec_checked", side_effect=app.DatabaseError("db")) as q_exec, \
                mock.patch.object(app, "alert_admin_error") as alert, \
                mock.patch.object(app, "send_screen") as screen:
            app.on_text(text_message(999, "1500"))
        self.assertEqual(app.get_state(999)["step"], "svc_price")
        self.assertEqual(app.get_state(999)["data"], {"name": "Стрижка", "duration": 60})
        self.assertIn("Не удалось сохранить услугу", screen.call_args.args[1])
        delete_inputs.assert_not_called()
        alert.assert_called_once()
        q_exec.assert_called_once()

        with mock.patch.object(app, "is_preview", return_value=False), \
                mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "_delete_user_inputs") as delete_inputs, \
                mock.patch.object(app, "q_exec_checked", return_value=1) as q_exec, \
                mock.patch.object(app, "send_screen") as screen, \
                mock.patch.object(app, "alert_admin_error"):
            app.on_text(text_message(999, "1500"))
        self.assertIsNone(app.get_state(999))
        q_exec.assert_called_once()
        delete_inputs.assert_called_once()
        self.assertIn("Услуга добавлена", screen.call_args.args[1])

    def _run_client_text_step(self, step, data, text, setter_name, setter):
        from contextlib import ExitStack
        app.set_state(999, step, **data)
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(app, "is_preview", return_value=False))
            stack.enter_context(mock.patch.object(app, "_drop_input"))
            drop_prompt = stack.enter_context(mock.patch.object(app, "_drop_prompt"))
            safe_delete = stack.enter_context(mock.patch.object(app, "_safe_delete"))
            stack.enter_context(mock.patch.object(app, "get_client", return_value=None))
            alert = stack.enter_context(mock.patch.object(app, "alert_admin_error"))
            screen = stack.enter_context(mock.patch.object(app, "send_screen"))
            stack.enter_context(mock.patch.object(app, setter_name, setter))
            app.on_text(text_message(999, text))
        return app.get_state(999), drop_prompt, safe_delete, alert, screen

    def test_client_note_db_error_preserves_state_and_retry_succeeds(self):
        state, drop, delete, alert, screen = self._run_client_text_step(
            "client_note", {"client_id": 7, "prompt_id": 50}, "Заметка",
            "set_client_note", mock.Mock(side_effect=app.DatabaseError("db")),
        )
        self.assertEqual(state["step"], "client_note")
        self.assertEqual(state["data"]["client_id"], 7)
        self.assertIn("Не удалось сохранить заметку", screen.call_args.args[1])
        drop.assert_not_called()
        delete.assert_not_called()
        alert.assert_called_once()

        app.set_state(999, "client_note", client_id=7, prompt_id=50)
        with mock.patch.object(app, "is_preview", return_value=False), \
                mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "_drop_prompt") as drop_prompt, \
                mock.patch.object(app, "_safe_delete") as safe_delete, \
                mock.patch.object(app, "get_client", return_value=None), \
                mock.patch.object(app, "set_client_note") as setter, \
                mock.patch.object(app, "alert_admin_error"), \
                mock.patch.object(app, "send_screen") as screen:
            app.on_text(text_message(999, "Заметка"))
        self.assertIsNone(app.get_state(999))
        setter.assert_called_once_with(7, "Заметка")
        drop_prompt.assert_called_once()
        safe_delete.assert_called_once()
        self.assertIn("Заметка сохранена", screen.call_args.args[1])

    def test_client_name_db_error_preserves_state_and_retry_succeeds(self):
        state, drop, delete, alert, screen = self._run_client_text_step(
            "client_name", {"client_id": 7, "prompt_id": 51}, "Мария",
            "set_client_name", mock.Mock(side_effect=app.DatabaseError("db")),
        )
        self.assertEqual(state["step"], "client_name")
        self.assertEqual(state["data"]["client_id"], 7)
        self.assertIn("Не удалось сохранить имя", screen.call_args.args[1])
        drop.assert_not_called()
        delete.assert_not_called()
        alert.assert_called_once()

        app.set_state(999, "client_name", client_id=7, prompt_id=51)
        with mock.patch.object(app, "is_preview", return_value=False), \
                mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "_drop_prompt") as drop_prompt, \
                mock.patch.object(app, "_safe_delete") as safe_delete, \
                mock.patch.object(app, "get_client", return_value=None), \
                mock.patch.object(app, "set_client_name") as setter, \
                mock.patch.object(app, "alert_admin_error"), \
                mock.patch.object(app, "send_screen") as screen:
            app.on_text(text_message(999, "Мария"))
        self.assertIsNone(app.get_state(999))
        setter.assert_called_once_with(7, "Мария")
        drop_prompt.assert_called_once()
        safe_delete.assert_called_once()
        self.assertIn("Имя сохранено", screen.call_args.args[1])

    def test_gen_days_db_error_preserves_state_and_retry_succeeds(self):
        app.set_state(999, "gen_days", service_id=1, start="10:00", end="18:00",
                      break_min=15)
        with mock.patch.object(app, "is_preview", return_value=False), \
                mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "get_service", side_effect=app.DatabaseError("db")) as get_service, \
                mock.patch.object(app, "alert_admin_error") as alert, \
                mock.patch.object(app, "send_screen") as screen:
            app.on_text(text_message(999, "7"))
        self.assertEqual(app.get_state(999)["step"], "gen_days")
        self.assertEqual(app.get_state(999)["data"]["break_min"], 15)
        self.assertIn("Не удалось загрузить услугу", screen.call_args.args[1])
        alert.assert_called_once()
        get_service.assert_called_once()

        with mock.patch.object(app, "is_preview", return_value=False), \
                mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "get_service", return_value={"name": "Услуга", "duration": 60}), \
                mock.patch.object(app, "alert_admin_error"), \
                mock.patch.object(app, "send_screen") as screen:
            app.on_text(text_message(999, "7"))
        self.assertEqual(app.get_state(999)["step"], "gen_confirm")
        self.assertEqual(app.get_state(999)["data"]["days"], 7)
        self.assertIn("Пересоздание расписания", screen.call_args.args[1])


class Fix5EmptyPortfolioKeyboardTests(unittest.TestCase):
    def setUp(self):
        app.set_preview(999, False)
        app.set_preview(1, False)
        app.clear_state(1)
        app.clear_state(999)

    def tearDown(self):
        app.set_preview(999, False)
        app.set_preview(1, False)

    def _run_port(self, user_id):
        c = call("port:0", user_id)
        with mock.patch.object(app, "get_state", return_value=None), \
                mock.patch.object(app, "_cancel_portfolio_upload"), \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app.bot, "answer_callback_query"), \
                mock.patch.object(app, "q_all_checked", return_value=[]), \
                mock.patch.object(app, "alert_admin_error"), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.on_callback(c)
        return safe_edit.call_args.args[1], safe_edit.call_args.args[2]

    def test_client_empty_portfolio_gets_client_menu_only(self):
        text, markup = self._run_port(1)
        self.assertIn("пока нет фото", text)
        self.assertIn("📅 Записаться", labels(markup))
        self.assertNotIn("📆 На сегодня", labels(markup))

    def test_preview_empty_portfolio_gets_preview_exit(self):
        app.set_preview(999, True)
        text, markup = self._run_port(999)
        self.assertIn("пока нет фото", text)
        self.assertIn("⬅️ Вернуться к управлению", labels(markup))
        self.assertEqual(
            [b.callback_data for row in markup.keyboard for b in row],
            ["preview:exit"],
        )

    def test_admin_empty_portfolio_keeps_admin_keyboard(self):
        text, markup = self._run_port(999)
        self.assertIn("пока нет фото", text)
        self.assertIn("📆 На сегодня", labels(markup))
        self.assertIn("adm:today", [b.callback_data for row in markup.keyboard for b in row])

    def test_stale_port_callback_after_all_photos_removed_is_safe_and_client_cannot_admin(self):
        text, markup = self._run_port(1)
        self.assertIn("пока нет фото", text)
        self.assertNotIn("📆 На сегодня", labels(markup))
        self.assertNotIn("adm:", " ".join(
            str(b.get("callback_data", "") if isinstance(b, dict) else getattr(b, "callback_data", ""))
            for row in markup.keyboard for b in row
        ))

        with mock.patch.object(app, "get_state", return_value=None), \
                mock.patch.object(app, "_cancel_portfolio_upload"), \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app.bot, "answer_callback_query"), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.on_callback(call("adm:menu", 1))
        self.assertIn("Доступно только мастеру", safe_edit.call_args.args[1])


class Fix6MoveBookingAlertTests(unittest.TestCase):
    def setUp(self):
        self.services = {1: {"name": "Услуга A", "duration": 60, "break_min": 0}}
        self.slots = {
            1: {"id": 1, "service_id": 1, "date": "2099-01-01", "time": "10:00",
                "is_booked": 1, "client_id": 42, "client_name": "Анна"},
            2: {"id": 2, "service_id": 1, "date": "2099-01-01", "time": "12:00",
                "is_booked": 0, "client_id": None, "client_name": None},
        }

    def _db(self, **kwargs):
        return MoveFakeDB(self.services, self.slots, **kwargs)

    def test_success_no_alert(self):
        db = self._db()
        with mock.patch.object(app, "get_conn", db.get_conn), \
                mock.patch.object(app, "alert_admin_error") as alert:
            result = app.move_booking(1, 2, 42)
        self.assertTrue(result)
        alert.assert_not_called()

    def test_busy_and_not_found_no_alert(self):
        db = self._db()
        db.slots[2]["is_booked"] = 1
        db.slots[2]["client_id"] = 77
        with mock.patch.object(app, "get_conn", db.get_conn), \
                mock.patch.object(app, "alert_admin_error") as alert:
            self.assertEqual(app.move_booking(1, 2, 42), "busy")
            self.assertIsNone(app.move_booking(999, 2, 42))
        alert.assert_not_called()

    def test_db_exception_alert_and_alert_failure_safe(self):
        with mock.patch.object(app, "get_conn", side_effect=RuntimeError("db down")), \
                mock.patch.object(app, "alert_admin_error") as alert:
            result = app.move_booking(1, 2, 42)
        self.assertIsNone(result)
        alert.assert_called_once()
        self.assertEqual(alert.call_args.args[0], "Перенос записи")

        with mock.patch.object(app, "get_conn", side_effect=RuntimeError("db down")), \
                mock.patch.object(app, "alert_admin_error", side_effect=RuntimeError("telegram down")):
            self.assertIsNone(app.move_booking(1, 2, 42))

    def test_failed_move_keeps_old_booking_and_no_partial_transfer(self):
        db = self._db(fail_insert_at=1)
        with mock.patch.object(app, "get_conn", db.get_conn), \
                mock.patch.object(app, "alert_admin_error") as alert:
            self.assertIsNone(app.move_booking(1, 2, 42))
        self.assertEqual(db.slots[1]["is_booked"], 1)
        self.assertEqual(db.slots[1]["client_id"], 42)
        self.assertEqual(db.slots[2]["is_booked"], 0)
        self.assertEqual(db.reminders, [])
        alert.assert_called_once()


class Fix7ReadmeTests(unittest.TestCase):
    def test_readme_has_full_test_discovery_command(self):
        path = os.path.join(os.path.dirname(__file__), "README.md")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("python -m unittest discover -v", text)
        self.assertNotIn("python -m unittest test_update test_fixes test_phone test_release_checks -v", text)


if __name__ == "__main__":
    unittest.main()
