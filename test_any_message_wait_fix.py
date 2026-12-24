import unittest
from types import SimpleNamespace
from unittest import mock

from telebot import util as tb_util

import test_update

app = test_update.app
call = test_update.call

KNOWN_TYPES = sorted(set(
    tb_util.content_type_media
    + tb_util.content_type_service
    + ["live_photo", "rich_message", "future_unknown_type"]
))
NON_PHOTO_TYPES = [ctype for ctype in KNOWN_TYPES if ctype != "photo"]


def make_message(content_type, message_id=100, text=None, photo=False, user_id=999):
    return SimpleNamespace(
        chat=SimpleNamespace(id=user_id, type="private"),
        from_user=SimpleNamespace(id=user_id, first_name="Test", username="test"),
        message_id=message_id,
        content_type=content_type,
        text=text,
        photo=[SimpleNamespace(file_id="FILE_PHOTO")] if photo else None,
        caption="Подпись" if photo else None,
        reply_to_message=None,
        contact=None,
    )


class WaitAnyMessageFixTest(unittest.TestCase):
    def setUp(self):
        app.set_preview(999, False)
        app.set_preview(1, False)
        app.clear_state(999)
        app.clear_state(1)
        with app.PORTFOLIO_UPLOAD_LOCK:
            app._portfolio_upload_pending.clear()
        for store in (
            app._screens, app._photo_screens, app._cover_messages,
            app._portfolio_messages, app._user_inputs,
            app._question_prompts, app._faq_extra_messages,
        ):
            store.pop(999, None)
            store.pop(1, None)

    def tearDown(self):
        self.setUp()

    def start_upload(self, instruction_id=77):
        with mock.patch.object(
            app.bot, "send_message", return_value=SimpleNamespace(message_id=instruction_id)
        ) as send_message, \
                mock.patch.object(app, "clear_pending_steps"), \
                mock.patch.object(app.bot, "register_next_step_handler") as register:
            app._start_add_photo(999, 999)
        self.assertEqual(send_message.call_args.args[0], 999)
        self.assertIn("Отправь фото", send_message.call_args.args[1])
        register.assert_not_called()

    def dispatch(self, msg):
        old_threaded = app.bot.threaded
        app.bot.threaded = False
        try:
            app.bot.process_new_messages([msg])
        finally:
            app.bot.threaded = old_threaded

    def test_pre_handler_filter_matches_all_known_and_future_types(self):
        handler = app.bot.message_handlers[0]
        self.assertEqual(handler["function"].__name__, "pre_handle_pending_actions")
        for ctype in KNOWN_TYPES:
            with self.subTest(content_type=ctype):
                fake = SimpleNamespace(content_type=ctype)
                self.assertTrue(app.bot._test_message_handler(handler, fake))

    def test_every_non_photo_type_cancels_wait_and_deletes_only_instruction(self):
        for index, ctype in enumerate(NON_PHOTO_TYPES):
            with self.subTest(content_type=ctype):
                self.setUp()
                self.start_upload(77)
                msg = make_message(
                    ctype,
                    message_id=100 + index,
                    text="обычный текст" if ctype == "text" else None,
                )
                with mock.patch.object(app.bot, "delete_message") as delete_message:
                    result = app.pre_handle_pending_actions(msg)
                self.assertIsInstance(result, app.telebot.ContinueHandling)
                self.assertFalse(app._has_portfolio_upload(999, 999))
                self.assertNotIn(999, app._portfolio_upload_pending)
                delete_message.assert_called_once_with(999, 77)

    def test_idle_keeps_instruction_and_active_wait(self):
        self.start_upload(77)
        with mock.patch.object(app.bot, "delete_message") as delete_message:
            self.assertTrue(app._has_portfolio_upload(999, 999))
        delete_message.assert_not_called()
        self.assertEqual(app._portfolio_upload_pending[999]["instruction_id"], 77)

    def test_text_and_document_are_processed_once_by_normal_handlers(self):
        for ctype, text in (("text", "привет"), ("document", None)):
            with self.subTest(content_type=ctype):
                self.setUp()
                self.start_upload(77)
                msg = make_message(ctype, message_id=120, text=text)
                with mock.patch.object(app.bot, "delete_message") as delete_message, \
                        mock.patch.object(app, "send_screen") as send_screen, \
                        mock.patch.object(app, "q_exec_checked") as save:
                    self.dispatch(msg)
                save.assert_not_called()
                delete_message.assert_called_once_with(999, 77)
                send_screen.assert_called_once()
                if ctype == "text":
                    self.assertIn("Панель управления", send_screen.call_args.args[1])
                else:
                    self.assertIn("Я всего лишь бот", send_screen.call_args.args[1])
                self.assertFalse(app._has_portfolio_upload(999, 999))

    def test_command_is_processed_once_by_normal_command_handler(self):
        self.start_upload(77)
        msg = make_message("text", message_id=121, text="/start")
        with mock.patch.object(app.bot, "delete_message") as delete_message, \
                mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "_clear_active"), \
                mock.patch.object(app, "clear_pending_steps"), \
                mock.patch.object(app, "send_admin_panel") as send_admin_panel:
            self.dispatch(msg)
        delete_message.assert_called_once_with(999, 77)
        send_admin_panel.assert_called_once_with(999)
        self.assertFalse(app._has_portfolio_upload(999, 999))

    def test_callback_transition_keeps_existing_behavior(self):
        self.start_upload(77)
        with mock.patch.object(app.bot, "delete_message") as delete_message, \
                mock.patch.object(app.bot, "answer_callback_query"), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.on_callback(call("adm:schedule", 999))
        delete_message.assert_called_once_with(999, 77)
        self.assertIn("Расписание", safe_edit.call_args.args[1])
        self.assertFalse(app._has_portfolio_upload(999, 999))

    def test_photo_during_wait_is_saved_by_existing_flow(self):
        self.start_upload(77)
        msg = make_message("photo", message_id=122, photo=True)
        with mock.patch.object(app.bot, "delete_message") as delete_message, \
                mock.patch.object(app, "q_exec_checked", return_value=1) as save, \
                mock.patch.object(app, "send_screen") as send_screen:
            self.dispatch(msg)
        save.assert_called_once()
        self.assertIn("INSERT INTO portfolio", save.call_args.args[0])
        self.assertEqual(save.call_args.args[1], (999, "FILE_PHOTO", "Подпись"))
        deleted = {c.args[1] for c in delete_message.call_args_list}
        self.assertEqual(deleted, {122, 77})
        self.assertIn("Фото добавлено", send_screen.call_args.args[1])
        self.assertFalse(app._has_portfolio_upload(999, 999))

    def test_photo_save_error_keeps_photo_instruction_and_wait(self):
        self.start_upload(77)
        msg = make_message("photo", message_id=123, photo=True)
        with mock.patch.object(app.bot, "delete_message") as delete_message, \
                mock.patch.object(app, "q_exec_checked", side_effect=app.DatabaseError("db down")), \
                mock.patch.object(app, "alert_admin_error") as alert, \
                mock.patch.object(app, "send_screen") as send_screen:
            self.dispatch(msg)
        alert.assert_called_once()
        delete_message.assert_not_called()
        self.assertIn("Не удалось сохранить фото", send_screen.call_args.args[1])
        self.assertNotIn("Фото добавлено", send_screen.call_args.args[1])
        self.assertTrue(app._has_portfolio_upload(999, 999))
        self.assertEqual(app._portfolio_upload_pending[999]["instruction_id"], 77)

    def test_repeated_cleanup_does_not_delete_twice_or_register_duplicates(self):
        self.start_upload(77)
        self.assertEqual(
            sum(
                1 for h in app.bot.message_handlers
                if h.get("function").__name__ == "pre_handle_pending_actions"
            ),
            1,
        )
        with mock.patch.object(app.bot, "delete_message") as delete_message:
            app.pre_handle_pending_actions(make_message("venue", message_id=124))
            self.assertFalse(app._cancel_portfolio_upload(999))
        delete_message.assert_called_once_with(999, 77)


if __name__ == "__main__":
    unittest.main()
