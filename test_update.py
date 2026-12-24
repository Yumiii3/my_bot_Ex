import os
import re
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ["TOKEN"] = "123:TEST"
os.environ["DATABASE_URL"] = "postgresql://postgres@127.0.0.1:1/test"
os.environ["ADMIN_ID"] = "999"
os.environ["MASTER_NAME"] = "Тестовый мастер"
os.environ["STUDIO_NAME"] = "Тестовая студия"
os.environ["STUDIO_ADDRESS"] = "Тестовый адрес, 1"
os.environ["STUDIO_HOURS"] = "10:00–18:00"
os.environ["STUDIO_CONTACT"] = "Telegram: @test_studio"
os.environ["BOT_TIMEZONE"] = "Europe/Moscow"
os.environ["TZ_OFFSET"] = "3"
os.environ["BOT_DISABLE_SCHEDULER"] = "1"

import bot as app


def message(user_id=1, text="/start"):
    return SimpleNamespace(
        chat=SimpleNamespace(id=user_id, type="private"),
        from_user=SimpleNamespace(id=user_id, first_name="Test", username="test"),
        message_id=1,
        text=text,
    )


def call(data, user_id=999):
    return SimpleNamespace(
        data=data,
        id="cb",
        from_user=SimpleNamespace(id=user_id),
        message=SimpleNamespace(
            chat=SimpleNamespace(id=user_id),
            message_id=10,
        ),
    )


def labels(kb):
    result = []
    for row in kb.keyboard:
        for button in row:
            if isinstance(button, dict):
                result.append(button.get("text", ""))
            else:
                result.append(button.text)
    return result


class MenuTest(unittest.TestCase):
    def tearDown(self):
        app.set_preview(999, False)

    def test_admin_start_opens_panel_without_admin_button(self):
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "_clear_active"), \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app, "main_menu") as main_menu:
            app.cmd_start(message(999))
        self.assertIn("Панель управления", send_screen.call_args.args[1])
        self.assertIn("👁 Посмотреть глазами клиента",
                      labels(send_screen.call_args.args[2]))
        main_menu.assert_not_called()

    def test_client_start_keeps_three_client_buttons(self):
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "_clear_active"), \
                mock.patch.object(app.os.path, "exists", return_value=False), \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app, "main_menu", return_value="MENU"):
            app.cmd_start(message(1))
        first = send_screen.call_args_list[0]
        self.assertIn("Красота в каждой детали", first.args[1])
        self.assertEqual(
            labels(first.args[2]),
            ["📅 Записаться", "📁 Портфолио", "💬 Вопросы"],
        )
        self.assertEqual(send_screen.call_args_list[1].args[2], "MENU")

    def test_admin_panel_preview_button_is_last_row(self):
        kb = app.admin_menu_kb()
        self.assertIn("👁 Посмотреть глазами клиента", labels(kb))
        self.assertEqual(kb.keyboard[-1][0].callback_data, "preview:enter")

    def test_admin_reply_keyboard_contains_all_panel_sections(self):
        kb = app.admin_reply_menu()
        self.assertEqual(
            labels(kb),
            ["📅 Записи", "🗓 Расписание", "🧾 Услуги", "👥 Клиенты",
             "📊 Статистика", "⚙️ Ещё", "👁 Посмотреть глазами клиента"],
        )
        self.assertIsInstance(kb, app.types.ReplyKeyboardMarkup)

    def test_admin_more_has_only_portfolio_and_commands(self):
        kb = app.admin_more_kb()
        self.assertEqual(
            labels(kb),
            ["📁 Портфолио", "📖 Команды", "◀️ Назад"],
        )
        btn_labels = labels(kb)
        self.assertNotIn("📊 Статистика", btn_labels)
        self.assertNotIn("⚙️ Админ-панель", btn_labels)
        self.assertNotIn("📝 Текст FAQ", btn_labels)
        self.assertNotIn("📢 Рассылка", btn_labels)
        self.assertNotIn("🔎 Поиск по ID", btn_labels)
        self.assertNotIn("❓ Вопросы клиентов", btn_labels)
        self.assertNotIn("✏️ Редактировать FAQ", btn_labels)

    def test_admin_commands_menu_has_all_four_actions_and_back_to_more(self):
        kb = app.admin_commands_kb()
        self.assertEqual(
            labels(kb),
            ["📢 Рассылка", "🔎 Поиск по ID", "❓ Вопросы клиентов",
             "✏️ Редактировать FAQ", "◀️ Назад"],
        )
        callbacks = [b.callback_data for row in kb.keyboard for b in row]
        self.assertEqual(callbacks, [
            "adm:broadcast", "adm:find_id", "adm:questions",
            "adm:edit_faq", "adm:more",
        ])

    def test_admin_reply_keyboard_action_routes_to_existing_admin_handler(self):
        msg = message(999, "📅 Записи")
        with mock.patch.object(app, "get_state", return_value=None), \
                mock.patch.object(app, "_drop_tap"), \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app, "clear_state"), \
                mock.patch.object(app, "_clear_active"), \
                mock.patch.object(app, "handle_admin_callback") as handle:
            app.on_text(msg)
        handle.assert_called_once()
        self.assertEqual(handle.call_args.args[1], "adm:bookings")

    def test_preview_client_reply_keyboard_has_return_button(self):
        kb = app.preview_client_reply_menu()
        self.assertEqual(
            labels(kb),
            ["📅 Записаться", "📁 Портфолио", "💬 Вопросы и связь",
             "⬅️ Вернуться к управлению"],
        )


class PreviewTest(unittest.TestCase):
    def tearDown(self):
        app.set_preview(999, False)
        app.clear_state(999)
        app._question_prompts.pop(999, None)
        app._cover_messages.pop(999, None)
        app._user_inputs.pop(999, None)
        app._portfolio_messages.pop(999, None)

    def test_clear_active_deletes_all_preview_cover_and_prompt_messages(self):
        chat_id = 999
        app._cover_messages[chat_id] = [11, 12]
        app._question_prompts[chat_id] = [13, 14]
        app._user_inputs[chat_id] = [15]
        app._portfolio_messages[chat_id] = [16]
        with mock.patch.object(app, "_screen_clear", return_value=17), \
                mock.patch.object(app.bot, "delete_message") as delete_message:
            app._clear_active(chat_id)
        deleted = {call.args[1] for call in delete_message.call_args_list}
        self.assertEqual(deleted, {11, 12, 13, 14, 15, 16, 17})
        self.assertNotIn(chat_id, app._cover_messages)
        self.assertNotIn(chat_id, app._question_prompts)

    def test_drop_question_prompt_deletes_all_tracked_prompts(self):
        chat_id = 999
        app._question_prompts[chat_id] = [21, 22]
        with mock.patch.object(app.bot, "delete_message") as delete_message:
            app._drop_question_prompt(chat_id)
        deleted = {call.args[1] for call in delete_message.call_args_list}
        self.assertEqual(deleted, {21, 22})
        self.assertNotIn(chat_id, app._question_prompts)

    def test_client_cannot_enter_preview(self):
        with mock.patch.object(app, "safe_edit") as safe_edit, \
                mock.patch.object(app, "send_client_welcome") as welcome, \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app.bot, "answer_callback_query"):
            app.on_callback(call("preview:enter", 1))
        self.assertFalse(app.is_preview(1))
        welcome.assert_not_called()
        self.assertIn("только мастеру", safe_edit.call_args.args[1])

    def test_admin_enter_and_exit_preview(self):
        with mock.patch.object(app, "send_client_welcome") as welcome, \
                mock.patch.object(app, "_clear_active"), \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app.bot, "answer_callback_query"):
            app.on_callback(call("preview:enter", 999))
        welcome.assert_called_once()
        self.assertTrue(welcome.call_args.kwargs.get("preview"))
        self.assertTrue(app.is_preview(999))

        with mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app, "_clear_active"), \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app.bot, "answer_callback_query"):
            app.on_callback(call("preview:exit", 999))
        self.assertFalse(app.is_preview(999))
        self.assertIn("Панель управления", send_screen.call_args.args[1])

    def test_preview_booking_does_not_write(self):
        app.set_preview(999, True)
        with mock.patch.object(app, "book_slot") as book_slot, \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.do_book(call("conf:5", 999), 5)
        book_slot.assert_not_called()
        self.assertIn("Реальная запись не создана", safe_edit.call_args.args[1])

    def test_preview_question_does_not_write(self):
        app.set_preview(999, True)
        msg = message(999, "Тестовый вопрос")
        with mock.patch.object(app, "q_one") as q_one, \
                mock.patch.object(app, "notify_admin") as notify, \
                mock.patch.object(app, "safe_send") as safe_send, \
                mock.patch.object(app.bot, "delete_message"):
            app._submit_client_question(msg)
        q_one.assert_not_called()
        notify.assert_not_called()
        self.assertIn("Вопрос не отправлен", safe_send.call_args.args[1])

    def test_preview_portfolio_has_back(self):
        app.set_preview(999, True)
        with mock.patch.object(app, "_clear_active"), \
                mock.patch.object(app, "q_all", return_value=[{"file_id": "f", "caption": ""}]), \
                mock.patch.object(app.bot, "send_media_group", return_value=[]), \
                mock.patch.object(app, "send_screen", return_value=None) as send_screen:
            app.send_portfolio_to(999, 999)
        kb = send_screen.call_args.args[2]
        self.assertIn("⬅️ Вернуться к управлению", labels(kb))

    def test_reply_button_returns_from_preview_and_cleans_client_screen(self):
        app.set_preview(999, True)
        msg = message(999, "⬅️ Вернуться к управлению")
        with mock.patch.object(app, "_drop_tap") as drop_tap, \
                mock.patch.object(app, "_drop_question_prompt") as drop_prompt, \
                mock.patch.object(app, "clear_state") as clear_state, \
                mock.patch.object(app, "clear_pending_steps") as clear_steps, \
                mock.patch.object(app, "_clear_active") as clear_active, \
                mock.patch.object(app, "send_admin_panel") as send_panel:
            app.on_preview_back_button(msg)
        drop_tap.assert_called_once_with(msg)
        drop_prompt.assert_called_once_with(999)
        clear_state.assert_called_once_with(999)
        clear_steps.assert_called_once_with(999)
        clear_active.assert_called_once_with(999)
        send_panel.assert_called_once_with(999)
        self.assertFalse(app.is_preview(999))

    def test_preview_faq_has_back_and_tracks_question_prompt(self):
        app.set_preview(999, True)
        with mock.patch.object(app, "q_one_checked", return_value={"value": "FAQ"}), \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app, "safe_send", return_value=SimpleNamespace(message_id=1)) as safe_send, \
                mock.patch.object(app, "set_state") as set_state, \
                mock.patch.object(app, "_clear_active"), \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app.bot, "answer_callback_query"):
            app.on_callback(call("faq_start", 999))
        set_state.assert_called_once_with(999, "await_client_question")
        safe_send.assert_called_once()
        self.assertIn("✍️ Если у тебя есть вопрос", safe_send.call_args.args[1])
        self.assertIn("⬅️ Вернуться к управлению",
                      labels(send_screen.call_args.args[2]))

    def test_preview_services_has_back(self):
        app.set_preview(999, True)
        kb = app.types.InlineKeyboardMarkup()
        kb.add(app.types.InlineKeyboardButton("Услуга", callback_data="svc:1"))
        with mock.patch.object(app, "_clear_active"), \
                mock.patch.object(app, "services_kb", return_value=kb), \
                mock.patch.object(app, "send_screen") as send_screen:
            app.show_services_screen(999, 999)
        self.assertIn("⬅️ Вернуться к управлению",
                      labels(send_screen.call_args.args[2]))


    def test_preview_dates_and_times_have_back(self):
        app.set_preview(999, True)
        service = {"name": "Услуга", "price": 1000, "duration": 60}
        with mock.patch.object(app, "get_service", return_value=service), \
                mock.patch.object(app, "free_dates",
                                  return_value=[{"date": "2026-12-20", "cnt": 2}]), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.show_dates(call("svc:1", 999), 1)
        self.assertIn("⬅️ Вернуться к управлению",
                      labels(safe_edit.call_args.args[2]))

        with mock.patch.object(app, "get_service", return_value=service), \
                mock.patch.object(app, "free_slots_on_date",
                                  return_value=[{"id": 1}]), \
                mock.patch.object(app, "all_slots_on_date",
                                  return_value=[{"id": 1, "time": "10:00"}]), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.show_times(call("day:1", 999), 1, "2026-12-20")
        self.assertIn("⬅️ Вернуться к управлению",
                      labels(safe_edit.call_args.args[2]))

    def test_preview_exit_clears_state(self):
        app.set_preview(999, True)
        app.set_state(999, "await_name", slot_id=1)
        with mock.patch.object(app, "send_screen"), \
                mock.patch.object(app, "_clear_active"), \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app.bot, "answer_callback_query"):
            app.on_callback(call("preview:exit", 999))
        self.assertFalse(app.is_preview(999))
        self.assertIsNone(app.get_state(999))


    def test_preview_message_my_bookings_is_blocked(self):
        app.set_preview(999, True)
        with mock.patch.object(app, "show_my_bookings") as show, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.on_my(message(999, "Мои записи"))
        show.assert_not_called()
        self.assertIn("вернитесь к управлению",
                      send_screen.call_args.args[1].lower())

    def test_preview_message_cancel_booking_is_blocked(self):
        app.set_preview(999, True)
        with mock.patch.object(app, "my_bookings") as my_bookings, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.on_cancel_booking(message(999, "Отменить запись"))
        my_bookings.assert_not_called()
        self.assertIn("вернитесь к управлению",
                      send_screen.call_args.args[1].lower())

    def test_preview_message_faq_is_read_only(self):
        app.set_preview(999, True)
        app._screens.pop(999, None)
        app._photo_screens.pop(999, None)

        def fake_q_one(sql, params=()):
            if "chat_screens" in sql:
                return {"message_id": None, "is_photo": False}
            if "config" in sql and "faq_text" in sql:
                return {"value": "FAQ"}
            raise AssertionError("unexpected q_one: %r" % sql)

        with mock.patch.object(app, "q_one", side_effect=fake_q_one) as q_one, \
                mock.patch.object(app, "q_one_checked", side_effect=fake_q_one) as q_one_checked, \
                mock.patch.object(app, "q_exec") as q_exec, \
                mock.patch.object(app, "_drop_tap"), \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app, "safe_send", return_value=SimpleNamespace(message_id=322)) as safe_send, \
                mock.patch.object(app, "set_state") as set_state:
            app.faq_contact(message(999, "Вопросы"))

        sqls = [call.args[0] for call in q_one.call_args_list]
        sqls += [call.args[0] for call in q_one_checked.call_args_list]
        self.assertEqual(len(sqls), 2)
        self.assertTrue(any("chat_screens" in sql for sql in sqls))
        self.assertTrue(any("config" in sql and "faq_text" in sql
                            for sql in sqls))
        q_exec.assert_called_once()
        self.assertIn("DELETE FROM chat_screens", q_exec.call_args.args[0])
        self.assertNotIn("questions", q_exec.call_args.args[0])
        safe_send.assert_called_once()
        set_state.assert_called_once_with(999, "await_client_question")
        self.assertIn("✍️ Если у тебя есть вопрос", safe_send.call_args.args[1])
        self.assertEqual(send_screen.call_args.args[1], "FAQ")
        self.assertIn("⬅️ Вернуться к управлению",
                      labels(send_screen.call_args.args[2]))

    def test_preview_admin_button_does_not_open_admin_panel(self):
        app.set_preview(999, True)
        with mock.patch.object(app, "admin_menu_kb") as admin_kb, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.on_admin_button(message(999, "Панель управления"))
        admin_kb.assert_not_called()
        self.assertIn("вернитесь к управлению",
                      send_screen.call_args.args[1].lower())

    def test_preview_callback_default_deny_for_non_preview_actions(self):
        app.set_preview(999, True)
        for data in ("my:list", "cal:5", "delport_nav:0", "adm:menu",
                     "mv:5", "mvslot:5:6", "cxl:5"):
            with self.subTest(data=data), \
                    mock.patch.object(app, "safe_edit") as safe_edit, \
                    mock.patch.object(app, "q_exec") as q_exec, \
                    mock.patch.object(app, "q_all") as q_all, \
                    mock.patch.object(app.bot, "answer_callback_query"):
                app.on_callback(call(data, 999))
                self.assertIn("вернитесь к управлению",
                              safe_edit.call_args.args[1].lower())
                q_exec.assert_not_called()
                q_all.assert_not_called()


class CommandsTest(unittest.TestCase):
    def test_info_has_exactly_six_commands(self):
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "send_screen") as send_screen:
            app.cmd_info(message(999, "/info"))
        text = send_screen.call_args.args[1]
        expected = {"/add_photo", "/del_photo", "/broadcast",
                    "/myid", "/my_q", "/edit_faq"}
        found = {token for token in expected if token in text}
        self.assertEqual(found, expected)
        for absent in ("/stats", "/admin", "/reminders"):
            self.assertNotIn(absent, text)

    def test_adm_commands_has_same_six(self):
        with mock.patch.object(app, "safe_edit") as safe_edit:
            app.handle_admin_callback(call("adm:commands", 999), "adm:commands")
        text = safe_edit.call_args.args[1]
        plain_text = re.sub(r"<[^>]+>", "", text)
        expected = {"/add_photo", "/del_photo", "/broadcast",
                    "/myid", "/my_q", "/edit_faq"}
        self.assertEqual({token for token in expected if token in plain_text}, expected)
        self.assertIn("/edit_faq - изменить текст вопросы и связь", plain_text)
        for absent in ("/stats", "/admin", "/reminders"):
            self.assertNotIn(absent, plain_text)

    def test_reminder_handlers_still_exist(self):
        self.assertTrue(callable(app.cmd_reminders))
        self.assertTrue(callable(app.check_reminders))
        self.assertTrue(callable(app.cmd_stats))
        self.assertTrue(callable(app.cmd_admin))


class AAImportSafetyTest(unittest.TestCase):
    def test_import_does_not_start_scheduler_or_polling(self):
        self.assertIsNone(app._scheduler_thread)
        self.assertFalse(any(t.name == "scheduler" for t in app.threading.enumerate()))


class MasterIsolationTest(unittest.TestCase):
    def tearDown(self):
        for user_id in (1, 2):
            app.set_preview(user_id, False)
            app.clear_state(user_id)

    def test_two_masters_isolated_and_exit_is_local(self):
        with mock.patch.object(app, "is_admin", return_value=True):
            app.set_preview(1, True)
            app.set_preview(2, True)
            self.assertTrue(app.is_preview(1))
            self.assertTrue(app.is_preview(2))

            app.set_state(1, "first")
            app.set_state(2, "second")
            with mock.patch.object(app, "send_screen"), \
                    mock.patch.object(app, "clear_pending_steps"), \
                    mock.patch.object(app, "_clear_active"), \
                    mock.patch.object(app, "_drop_question_prompt"), \
                    mock.patch.object(app.bot, "answer_callback_query"):
                app.on_callback(call("preview:exit", 1))

            self.assertFalse(app.is_preview(1))
            self.assertTrue(app.is_preview(2))
            self.assertIsNone(app.get_state(1))
            self.assertEqual(app.get_state(2)["step"], "second")


class AdminProtectionTest(unittest.TestCase):
    def setUp(self):
        app.set_preview(999, True)

    def tearDown(self):
        app.set_preview(999, False)

    def _assert_blocked(self, handler, text="/broadcast test"):
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app, "q_one") as q_one, \
                mock.patch.object(app, "q_all") as q_all, \
                mock.patch.object(app, "q_exec") as q_exec, \
                mock.patch.object(app.bot, "send_message") as send_message, \
                mock.patch.object(app.bot, "register_next_step_handler") as register:
            handler(message(999, text))
        self.assertIn("вернитесь к управлению",
                      send_screen.call_args.args[1].lower())
        q_one.assert_not_called()
        q_all.assert_not_called()
        q_exec.assert_not_called()
        send_message.assert_not_called()
        register.assert_not_called()

    def test_broadcast_blocked(self):
        self._assert_blocked(app.cmd_broadcast, "/broadcast hello")

    def test_add_photo_blocked(self):
        self._assert_blocked(app.cmd_add_photo, "/add_photo")

    def test_del_photo_blocked(self):
        self._assert_blocked(app.cmd_del_photo, "/del_photo")

    def test_edit_faq_blocked(self):
        self._assert_blocked(app.cmd_edit_faq, "/edit_faq")

    def test_dbfree_blocked(self):
        self._assert_blocked(app.cmd_dbfree, "/dbfree")

    def test_dbfree_yes_blocked(self):
        self._assert_blocked(app.cmd_dbfree_yes, "/dbfree_yes")

    def test_admin_callback_blocked(self):
        with mock.patch.object(app, "safe_edit") as safe_edit, \
                mock.patch.object(app, "q_exec") as q_exec, \
                mock.patch.object(app, "q_all") as q_all:
            app.handle_admin_callback(call("adm:menu", 999), "adm:menu")
        self.assertIn("вернитесь к управлению",
                      safe_edit.call_args.args[1].lower())
        q_exec.assert_not_called()
        q_all.assert_not_called()

    def test_client_cannot_broadcast(self):
        with mock.patch.object(app, "is_admin", return_value=False), \
                mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app, "q_all") as q_all, \
                mock.patch.object(app.bot, "send_message") as send_message:
            app.cmd_broadcast(message(1, "/broadcast hello"))
        self.assertIn("только мастер", send_screen.call_args.args[1])
        q_all.assert_not_called()
        send_message.assert_not_called()


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        app._scheduler_thread = None

    def tearDown(self):
        app._scheduler_thread = None

    def test_disabled_values(self):
        for value in ("1", "true", "TRUE", "yes"):
            with mock.patch.dict(os.environ, {"BOT_DISABLE_SCHEDULER": value}):
                self.assertTrue(app.scheduler_disabled(), value)

    def test_disabled_does_not_create_thread(self):
        with mock.patch.dict(os.environ, {"BOT_DISABLE_SCHEDULER": "1"}), \
                mock.patch.object(app.threading, "Thread") as thread:
            self.assertFalse(app.start_scheduler())
        thread.assert_not_called()

    def test_enabled_starts_only_once(self):
        fake = mock.Mock()
        with mock.patch.dict(os.environ, {"BOT_DISABLE_SCHEDULER": "0"}), \
                mock.patch.object(app.threading, "Thread", return_value=fake) as thread:
            self.assertTrue(app.start_scheduler())
            self.assertFalse(app.start_scheduler())
        thread.assert_called_once()
        fake.start.assert_called_once()


class RegressionSafetyTest(unittest.TestCase):
    def test_generated_slots_never_overlap_when_end_slot_would_break_buffer(self):
        fixed_day = app.datetime(2026, 12, 20).date()
        fake_conn = mock.MagicMock()
        fake_conn.__enter__.return_value = fake_conn
        fake_cursor = fake_conn.cursor.return_value.__enter__.return_value
        with mock.patch.object(app, "get_service", return_value={"duration": 60}), \
                mock.patch.object(app, "now_local", return_value=app.datetime.combine(fixed_day, app.datetime.min.time())), \
                mock.patch.object(app, "time_str", return_value="00:00"), \
                mock.patch.object(app, "q_all", return_value=[]), \
                mock.patch.object(app, "get_conn", return_value=fake_conn):
            created, skipped, days_used, capped = app.generate_slots(7, "09:00", "12:00", 15, 1)
        self.assertEqual((created, skipped, days_used, capped), (2, 0, 1, False))
        starts = [app.datetime.strptime(row[2], "%H:%M") for row in fake_cursor.executemany.call_args.args[1]]
        for left, right in zip(starts, starts[1:]):
            self.assertGreaterEqual(right, left + app.timedelta(minutes=75))
        self.assertEqual([x.strftime("%H:%M") for x in starts], ["09:00", "10:15"])

    def test_multiple_duration_and_break_combinations_have_no_overlap(self):
        fixed_day = app.datetime(2026, 12, 20).date()
        cases = ((30, 5, "09:00", "12:00"), (45, 15, "09:00", "13:00"),
                 (60, 15, "09:00", "13:00"), (90, 0, "09:00", "13:00"))
        for duration, pause, start, end in cases:
            with self.subTest(duration=duration, break_min=pause):
                fake_conn = mock.MagicMock()
                fake_conn.__enter__.return_value = fake_conn
                fake_cursor = fake_conn.cursor.return_value.__enter__.return_value
                with mock.patch.object(app, "get_service", return_value={"duration": duration}), \
                        mock.patch.object(app, "now_local", return_value=app.datetime.combine(fixed_day, app.datetime.min.time())), \
                        mock.patch.object(app, "time_str", return_value="00:00"), \
                        mock.patch.object(app, "q_all", return_value=[]), \
                        mock.patch.object(app, "get_conn", return_value=fake_conn):
                    app.generate_slots(7, start, end, pause, 1)
                starts = [app.datetime.strptime(row[2], "%H:%M")
                          for row in fake_cursor.executemany.call_args.args[1]]
                for left, right in zip(starts, starts[1:]):
                    self.assertGreaterEqual(right, left + app.timedelta(minutes=duration + pause))

    def test_generated_slots_can_use_exactly_aligned_final_slot(self):
        fixed_day = app.datetime(2026, 12, 20).date()
        fake_conn = mock.MagicMock()
        fake_conn.__enter__.return_value = fake_conn
        fake_cursor = fake_conn.cursor.return_value.__enter__.return_value
        with mock.patch.object(app, "get_service", return_value={"duration": 60}), \
                mock.patch.object(app, "now_local", return_value=app.datetime.combine(fixed_day, app.datetime.min.time())), \
                mock.patch.object(app, "time_str", return_value="00:00"), \
                mock.patch.object(app, "q_all", return_value=[]), \
                mock.patch.object(app, "get_conn", return_value=fake_conn):
            created, _, _, _ = app.generate_slots(7, "09:00", "12:00", 0, 1)
        self.assertEqual(created, 3)
        self.assertEqual([x[2] for x in fake_cursor.executemany.call_args.args[1]],
                         ["09:00", "10:00", "11:00"])

    def test_unique_index_failure_rolls_back_to_savepoint(self):
        class Cursor:
            def __init__(self):
                self.sql = []
            def execute(self, statement):
                self.sql.append(statement)
                if statement.startswith("CREATE UNIQUE INDEX"):
                    raise RuntimeError("duplicate key")
        cur = Cursor()
        self.assertFalse(app._ensure_slots_unique_index(cur))
        self.assertEqual(cur.sql[0], "SAVEPOINT slots_unique_index")
        self.assertIn("ROLLBACK TO SAVEPOINT slots_unique_index", cur.sql)
        self.assertEqual(cur.sql[-1], "RELEASE SAVEPOINT slots_unique_index")

    def test_service_delete_refuses_when_booked_slots_exist(self):
        class Cursor:
            def __init__(self):
                self.sql = []
                self.rowcount = 0
            def execute(self, statement, params=()):
                self.sql.append(statement)
            def fetchall(self):
                return [(1, 1), (2, 1), (3, 0)]
        cur = Cursor()
        conn = mock.MagicMock()
        conn.__enter__.return_value = conn
        conn.cursor.return_value.__enter__.return_value = cur
        with mock.patch.object(app, "get_conn", return_value=conn):
            deleted, booked = app.delete_service_safely(4)
        self.assertFalse(deleted)
        self.assertEqual(booked, 2)
        self.assertEqual(len(cur.sql), 1)
        self.assertIn("ORDER BY id FOR UPDATE", cur.sql[0])

    def test_service_delete_removes_only_free_slots_and_service_atomically(self):
        class Cursor:
            def __init__(self):
                self.sql = []
                self.rowcount = 0
            def execute(self, statement, params=()):
                self.sql.append(statement)
                if statement.startswith("DELETE FROM services"):
                    self.rowcount = 1
            def fetchall(self):
                return [(1, 0), (2, 0)]
        cur = Cursor()
        conn = mock.MagicMock()
        conn.__enter__.return_value = conn
        conn.cursor.return_value.__enter__.return_value = cur
        with mock.patch.object(app, "get_conn", return_value=conn):
            deleted, booked = app.delete_service_safely(4)
        self.assertTrue(deleted)
        self.assertEqual(booked, 0)
        self.assertIn("DELETE FROM slots WHERE service_id=%s AND is_booked=0", cur.sql[1])
        self.assertIn("DELETE FROM services", cur.sql[2])

    def test_client_admin_callbacks_are_routed(self):
        callbacks = ("clp:10", "bl:11", "unbl:11", "clname:11")
        for data in callbacks:
            with self.subTest(data=data), \
                    mock.patch.object(app, "handle_admin_callback") as handler, \
                    mock.patch.object(app, "_drop_question_prompt"), \
                    mock.patch.object(app.bot, "answer_callback_query"):
                app.on_callback(call(data, 999))
            handler.assert_called_once_with(mock.ANY, data)

    def test_non_admin_cannot_delete_portfolio_photo(self):
        with mock.patch.object(app, "is_admin", return_value=False), \
                mock.patch.object(app, "safe_edit") as safe_edit, \
                mock.patch.object(app, "q_exec") as q_exec, \
                mock.patch.object(app, "cmd_del_photo") as cmd_del_photo, \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app.bot, "answer_callback_query"):
            app.on_callback(call("delport:5", 1))
        q_exec.assert_not_called()
        cmd_del_photo.assert_not_called()
        self.assertIn("только мастер", safe_edit.call_args.args[1])

    def test_non_admin_cannot_answer_client_question(self):
        with mock.patch.object(app, "is_admin", return_value=False), \
                mock.patch.object(app, "safe_edit") as safe_edit, \
                mock.patch.object(app, "q_one") as q_one, \
                mock.patch.object(app.bot, "send_message") as send_message, \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app.bot, "answer_callback_query"):
            app.on_callback(call("ans_q:5", 1))
        q_one.assert_not_called()
        send_message.assert_not_called()
        self.assertIn("только мастер", safe_edit.call_args.args[1])

    def test_non_admin_cannot_open_delete_portfolio_navigation(self):
        with mock.patch.object(app, "is_admin", return_value=False), \
                mock.patch.object(app, "safe_edit") as safe_edit, \
                mock.patch.object(app, "q_all") as q_all, \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app.bot, "answer_callback_query"):
            app.on_callback(call("delport_nav:1", 1))
        q_all.assert_not_called()
        self.assertIn("только мастеру", safe_edit.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
