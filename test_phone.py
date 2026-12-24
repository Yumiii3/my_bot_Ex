import unittest
from types import SimpleNamespace
from unittest import mock

import test_update

app = test_update.app
call = test_update.call
message = test_update.message


def future_slot(**overrides):
    slot = {
        "id": 5, "service_id": 1, "date": "2099-01-01", "time": "10:00",
        "is_booked": 0, "client_id": None, "client_name": None,
        "service_name": "Услуга", "price": 1000, "duration": 60,
    }
    slot.update(overrides)
    return slot


class PhoneHelpersTest(unittest.TestCase):
    def test_normalize_phone(self):
        self.assertEqual(app.normalize_phone("+7 (999) 123-45-67"), "+79991234567")
        self.assertEqual(app.normalize_phone("8 999 123 45 67"), "89991234567")
        self.assertEqual(app.normalize_phone("12345"), "12345")
        self.assertEqual(app.normalize_phone("1234"), "")
        self.assertEqual(app.normalize_phone("привет 12345"), "")
        self.assertEqual(app.normalize_phone(""), "")

    def test_set_client_phone_checks_q_exec_result(self):
        with mock.patch.object(app, "q_exec", return_value=1) as q_exec:
            self.assertTrue(app.set_client_phone(1, "+79991234567"))
        self.assertIn("phone", q_exec.call_args.args[0])
        with mock.patch.object(app, "q_exec", return_value=-1):
            self.assertFalse(app.set_client_phone(1, "+79991234567"))

    def test_client_card_text_shows_phone(self):
        client = {
            "user_id": 1, "name": "Анна", "username": "anna",
            "phone": "+79991234567", "notes": "", "is_blacklisted": False,
        }
        with mock.patch.object(app, "client_stats", return_value={
                    "visits": 1, "first_date": None, "last_date": None,
                    "next_date": None, "total": 0}), \
                mock.patch.object(app, "client_visits", return_value=[]), \
                mock.patch.object(app, "client_cancel_stats", return_value={"n": 0}):
            text = app.client_card_text(client)
        self.assertIn("📞 +79991234567", text)


class PhoneFlowTest(unittest.TestCase):
    def tearDown(self):
        app.clear_state(1)

    def test_ask_phone_shows_saved_phone_hint(self):
        with mock.patch.object(app, "get_client", return_value={"phone": "+79991234567"}), \
                mock.patch.object(app, "set_state") as set_state, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.ask_phone(1, 1, 5)
        text = send_screen.call_args.args[1]
        self.assertIn("У тебя уже сохранён номер", text)
        self.assertIn("+79991234567", text)
        self.assertIn("Пропустить", text)
        self.assertIn("останется", text)
        set_state.assert_called_once_with(1, "await_phone", slot_id=5)

    def test_ask_phone_without_saved_phone_prompts_phone(self):
        with mock.patch.object(app, "get_client", return_value=None), \
                mock.patch.object(app, "set_state"), \
                mock.patch.object(app, "send_screen") as send_screen:
            app.ask_phone(1, 1, 5)
        text = send_screen.call_args.args[1]
        self.assertIn("Напиши номер", text)
        self.assertNotIn("уже сохранён", text)

    def test_start_confirm_existing_name_goes_to_phone(self):
        c = call("slot:5", 1)
        with mock.patch.object(app, "get_slot", return_value=future_slot()), \
                mock.patch.object(app, "get_client_name", return_value="Анна"), \
                mock.patch.object(app, "is_preview", return_value=False), \
                mock.patch.object(app, "ask_phone") as ask_phone:
            app.start_confirm(c, 5)
        ask_phone.assert_called_once_with(c.message.chat.id, 1, 5, edit_call=c)

    def test_await_name_goes_to_phone(self):
        state = {"step": "await_name", "data": {"slot_id": 5}}
        with mock.patch.object(app, "get_state", return_value=state), \
                mock.patch.object(app, "is_admin", return_value=False), \
                mock.patch.object(app, "is_preview", return_value=False), \
                mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "save_client") as save_client, \
                mock.patch.object(app, "clear_state"), \
                mock.patch.object(app, "get_slot", return_value=future_slot()), \
                mock.patch.object(app, "ask_phone") as ask_phone:
            app.on_text(message(1, "Анна"))
        save_client.assert_called_once()
        ask_phone.assert_called_once_with(1, 1, 5)

    def test_await_phone_text_saves_normalized_phone(self):
        state = {"step": "await_phone", "data": {"slot_id": 5}}
        with mock.patch.object(app, "get_state", return_value=state), \
                mock.patch.object(app, "is_admin", return_value=False), \
                mock.patch.object(app, "is_preview", return_value=False), \
                mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "get_slot", return_value=future_slot()), \
                mock.patch.object(app, "set_client_phone", return_value=True) as set_phone, \
                mock.patch.object(app, "ask_comment") as ask_comment:
            app.on_text(message(1, "+7 (999) 123-45-67"))
        set_phone.assert_called_once_with(1, "+79991234567")
        ask_comment.assert_called_once_with(1, 1, 5)

    def test_await_phone_skip_does_not_erase_existing_phone(self):
        state = {"step": "await_phone", "data": {"slot_id": 5}}
        for skip_text in ("-", "Пропустить", "➡️ Пропустить"):
            with self.subTest(text=skip_text), \
                    mock.patch.object(app, "get_state", return_value=state), \
                    mock.patch.object(app, "is_admin", return_value=False), \
                    mock.patch.object(app, "is_preview", return_value=False), \
                    mock.patch.object(app, "_drop_input"), \
                    mock.patch.object(app, "get_slot", return_value=future_slot()), \
                    mock.patch.object(app, "set_client_phone") as set_phone, \
                    mock.patch.object(app, "ask_comment") as ask_comment:
                app.on_text(message(1, skip_text))
            set_phone.assert_not_called()
            ask_comment.assert_called_once_with(1, 1, 5)

    def test_await_phone_invalid_stays_and_explains(self):
        state = {"step": "await_phone", "data": {"slot_id": 5}}
        with mock.patch.object(app, "get_state", return_value=state), \
                mock.patch.object(app, "is_admin", return_value=False), \
                mock.patch.object(app, "is_preview", return_value=False), \
                mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "get_slot", return_value=future_slot()), \
                mock.patch.object(app, "set_client_phone") as set_phone, \
                mock.patch.object(app, "ask_phone") as ask_phone:
            app.on_text(message(1, "abc"))
        set_phone.assert_not_called()
        self.assertIn("распознать", ask_phone.call_args.kwargs["notice"])

    def test_await_phone_save_failure_shows_notice(self):
        state = {"step": "await_phone", "data": {"slot_id": 5}}
        with mock.patch.object(app, "get_state", return_value=state), \
                mock.patch.object(app, "is_admin", return_value=False), \
                mock.patch.object(app, "is_preview", return_value=False), \
                mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "get_slot", return_value=future_slot()), \
                mock.patch.object(app, "set_client_phone", return_value=False), \
                mock.patch.object(app, "ask_phone") as ask_phone, \
                mock.patch.object(app, "ask_comment") as ask_comment:
            app.on_text(message(1, "+79991234567"))
        ask_comment.assert_not_called()
        self.assertIn("сохранить", ask_phone.call_args.kwargs["notice"])

    def test_contact_handler_saves_phone_and_moves_to_comment(self):
        msg = message(1, "")
        msg.contact = SimpleNamespace(phone_number="+7 (999) 123-45-67")
        state = {"step": "await_phone", "data": {"slot_id": 5}}
        with mock.patch.object(app, "get_state", return_value=state), \
                mock.patch.object(app, "is_preview", return_value=False), \
                mock.patch.object(app, "get_slot", return_value=future_slot()), \
                mock.patch.object(app, "set_client_phone", return_value=True) as set_phone, \
                mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "ask_comment") as ask_comment, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.on_other_content(msg)
        set_phone.assert_called_once_with(1, "+79991234567")
        ask_comment.assert_called_once_with(1, 1, 5)
        send_screen.assert_not_called()

    def test_pskip_callback_moves_to_comment_without_phone_write(self):
        c = call("pskip:5", 1)
        with mock.patch.object(app.bot, "answer_callback_query"), \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app, "is_preview", return_value=False), \
                mock.patch.object(app, "get_slot", return_value=future_slot()), \
                mock.patch.object(app, "set_client_phone") as set_phone, \
                mock.patch.object(app, "ask_comment") as ask_comment:
            app.on_callback(c)
        set_phone.assert_not_called()
        ask_comment.assert_called_once_with(c.message.chat.id, 1, 5, edit_call=c)

    def test_bphone_callback_returns_to_phone(self):
        c = call("bphone:5", 1)
        with mock.patch.object(app.bot, "answer_callback_query"), \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app, "is_preview", return_value=False), \
                mock.patch.object(app, "get_slot", return_value=future_slot()), \
                mock.patch.object(app, "ask_phone") as ask_phone:
            app.on_callback(c)
        ask_phone.assert_called_once_with(c.message.chat.id, 1, 5, edit_call=c)

    def test_do_book_admin_notification_includes_phone(self):
        c = call("conf:5", 1)
        c.from_user.username = "anna"
        slot = future_slot(is_booked=1, client_id=1, client_name="Анна")
        client = {
            "user_id": 1, "name": "Анна", "username": "anna",
            "phone": "+79991234567", "notes": "", "is_blacklisted": False,
        }
        with mock.patch.object(app, "is_preview", return_value=False), \
                mock.patch.object(app, "is_admin", return_value=False), \
                mock.patch.object(app, "is_client_blacklisted", return_value=False), \
                mock.patch.object(app, "get_state", return_value=None), \
                mock.patch.object(app, "get_client_name", return_value="Анна"), \
                mock.patch.object(app, "get_slot", return_value=slot), \
                mock.patch.object(app, "book_slot", return_value="created"), \
                mock.patch.object(app, "safe_edit"), \
                mock.patch.object(app, "_delete_user_inputs"), \
                mock.patch.object(app, "render_success_banner", return_value=None), \
                mock.patch.object(app.bot, "send_chat_action"), \
                mock.patch.object(app, "schedule_slot_reminders"), \
                mock.patch.object(app, "get_client", return_value=client), \
                mock.patch.object(app, "notify_admin") as notify_admin:
            app.do_book(c, 5)
        admin_text = notify_admin.call_args.args[0]
        self.assertIn("📞 +79991234567", admin_text)


if __name__ == "__main__":
    unittest.main()
