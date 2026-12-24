import unittest
from types import SimpleNamespace
from unittest import mock

import test_update

app = test_update.app
call = test_update.call


def text_message(user_id=999, text="Текст", message_id=50):
    return SimpleNamespace(
        chat=SimpleNamespace(id=user_id, type="private"),
        from_user=SimpleNamespace(id=user_id, first_name="Test", username="test"),
        message_id=message_id,
        text=text,
        photo=None,
        caption=None,
    )


def photo_message(user_id=999, message_id=55, file_id="FILE_PHOTO", caption=""):
    return SimpleNamespace(
        chat=SimpleNamespace(id=user_id, type="private"),
        from_user=SimpleNamespace(id=user_id, first_name="Test", username="test"),
        message_id=message_id,
        text=None,
        caption=caption,
        photo=[SimpleNamespace(file_id=file_id)],
    )


def kb_callbacks(kb):
    result = []
    for row in getattr(kb, "keyboard", []) or []:
        for button in row:
            if isinstance(button, dict):
                result.append(button.get("callback_data"))
            else:
                result.append(getattr(button, "callback_data", None))
    return result


class BaseFixTest(unittest.TestCase):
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


class PortfolioUploadFixTest(BaseFixTest):
    def start_upload(self, instruction_id=77):
        with mock.patch.object(
            app.bot, "send_message", return_value=SimpleNamespace(message_id=instruction_id)
        ) as send_message, \
                mock.patch.object(app, "clear_pending_steps") as clear_steps, \
                mock.patch.object(app.bot, "register_next_step_handler") as register:
            app._start_add_photo(999, 999)
        self.assertEqual(send_message.call_args.args[0], 999)
        self.assertIn("Отправь фото", send_message.call_args.args[1])
        clear_steps.assert_called_once_with(999)
        register.assert_not_called()
        return send_message

    def test_success_saves_then_deletes_photo_and_instruction_and_confirms(self):
        self.start_upload(77)
        self.assertTrue(app._has_portfolio_upload(999, 999))
        events = []

        def fake_save(sql, params=(), min_rows=0):
            events.append(("save", sql, params))
            return 1

        def fake_delete(chat_id, message_id):
            events.append(("delete", message_id))

        def fake_screen(chat_id, text, reply_markup=None):
            events.append(("screen", text))
            return SimpleNamespace(message_id=88)

        msg = photo_message(999, 55, "FILE_1", "Подпись")
        with mock.patch.object(app, "q_exec_checked", side_effect=fake_save) as save, \
                mock.patch.object(app, "_safe_delete", side_effect=fake_delete), \
                mock.patch.object(app, "send_screen", side_effect=fake_screen):
            app.catch_file_id(msg)

        save.assert_called_once()
        sql, params = save.call_args.args[0], save.call_args.args[1]
        self.assertIn("INSERT INTO portfolio", sql)
        self.assertEqual(params, (999, "FILE_1", "Подпись"))
        kinds = [item[0] for item in events]
        self.assertEqual(kinds[0], "save")
        self.assertLess(kinds.index("save"), kinds.index("delete"))
        self.assertLess(kinds.index("delete"), kinds.index("screen"))
        deleted = [item[1] for item in events if item[0] == "delete"]
        self.assertEqual(set(deleted), {55, 77})
        screen_text = [item[1] for item in events if item[0] == "screen"][-1]
        self.assertIn("Фото добавлено", screen_text)
        self.assertFalse(app._has_portfolio_upload(999, 999))

    def test_next_photo_without_command_is_not_saved(self):
        self.start_upload(77)
        with mock.patch.object(app, "q_exec_checked", return_value=1) as save, \
                mock.patch.object(app, "_safe_delete"), \
                mock.patch.object(app, "send_screen"):
            app.catch_file_id(photo_message(999, 55, "FILE_1"))
        save.assert_called_once()
        with mock.patch.object(app, "q_exec_checked") as save2, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.catch_file_id(photo_message(999, 56, "FILE_2"))
        save2.assert_not_called()
        self.assertIn("file_id получен", send_screen.call_args.args[1])

    def test_save_error_keeps_photo_and_instruction_and_allows_retry(self):
        self.start_upload(77)
        with mock.patch.object(
            app, "q_exec_checked",
            side_effect=[app.DatabaseError("db down"), 1],
        ) as save, \
                mock.patch.object(app, "alert_admin_error") as alert, \
                mock.patch.object(app, "_safe_delete") as safe_delete, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.catch_file_id(photo_message(999, 55, "FILE_1"))
            self.assertEqual(save.call_count, 1)
            safe_delete.assert_not_called()
            self.assertIn("Не удалось сохранить фото", send_screen.call_args.args[1])
            self.assertNotIn("Фото добавлено", send_screen.call_args.args[1])
            pending = app._portfolio_upload_pending.get(999)
            self.assertIsNotNone(pending)
            self.assertEqual(pending["instruction_id"], 77)
            self.assertFalse(pending["processing"])
            alert.assert_called_once()

            app.catch_file_id(photo_message(999, 56, "FILE_2"))
        self.assertEqual(save.call_count, 2)
        deleted = {c.args[1] for c in safe_delete.call_args_list}
        self.assertEqual(deleted, {56, 77})
        self.assertIn("Фото добавлено", send_screen.call_args.args[1])
        self.assertFalse(app._has_portfolio_upload(999, 999))

    def test_idle_does_not_delete_messages_or_finish_wait(self):
        with mock.patch.object(app.bot, "delete_message") as delete_message, \
                mock.patch.object(app.bot, "send_message", return_value=SimpleNamespace(message_id=77)), \
                mock.patch.object(app, "clear_pending_steps"):
            app._start_add_photo(999, 999)
        delete_message.assert_not_called()
        self.assertTrue(app._has_portfolio_upload(999, 999))
        self.assertEqual(app._portfolio_upload_pending[999]["instruction_id"], 77)

    def test_text_finishes_wait_cleans_only_instruction_and_is_processed_normally(self):
        self.start_upload(77)
        msg = text_message(999, "обычный текст", 90)
        with mock.patch.object(app.bot, "delete_message") as delete_message, \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app, "q_exec_checked") as save:
            result = app.pre_handle_pending_actions(msg)
            self.assertIsInstance(result, app.telebot.ContinueHandling)
            delete_message.assert_called_once_with(999, 77)
            app.on_text(msg)
        save.assert_not_called()
        self.assertIn("Панель управления", send_screen.call_args.args[1])
        self.assertFalse(app._has_portfolio_upload(999, 999))

    def test_command_finishes_wait_and_runs_as_usual(self):
        self.start_upload(77)
        msg = text_message(999, "/start", 91)
        with mock.patch.object(app.bot, "delete_message") as delete_message, \
                mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "_clear_active"), \
                mock.patch.object(app, "clear_pending_steps"), \
                mock.patch.object(app, "send_admin_panel") as send_admin_panel:
            result = app.pre_handle_pending_actions(msg)
            self.assertIsInstance(result, app.telebot.ContinueHandling)
            delete_message.assert_called_once_with(999, 77)
            app.cmd_start(msg)
        send_admin_panel.assert_called_once_with(999)
        self.assertFalse(app._has_portfolio_upload(999, 999))

    def test_callback_button_finishes_wait_and_handles_section(self):
        self.start_upload(77)
        with mock.patch.object(app.bot, "delete_message") as delete_message, \
                mock.patch.object(app.bot, "answer_callback_query"), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.on_callback(call("adm:schedule", 999))
        delete_message.assert_called_once_with(999, 77)
        self.assertIn("Расписание", safe_edit.call_args.args[1])
        self.assertFalse(app._has_portfolio_upload(999, 999))

    def test_reply_button_text_finishes_wait_and_routes_to_existing_handler(self):
        self.start_upload(77)
        msg = text_message(999, "📅 Записи", 92)
        with mock.patch.object(app.bot, "delete_message") as delete_message, \
                mock.patch.object(app, "_drop_tap"), \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app, "clear_state"), \
                mock.patch.object(app, "_clear_active"), \
                mock.patch.object(app, "handle_admin_callback") as handle:
            result = app.pre_handle_pending_actions(msg)
            self.assertIsInstance(result, app.telebot.ContinueHandling)
            delete_message.assert_called_once_with(999, 77)
            app.on_text(msg)
        handle.assert_called_once_with(mock.ANY, "adm:bookings")
        self.assertFalse(app._has_portfolio_upload(999, 999))

    def test_relaunch_removes_old_instruction_and_does_not_accumulate_handlers(self):
        with mock.patch.object(
            app.bot, "send_message",
            side_effect=[SimpleNamespace(message_id=77), SimpleNamespace(message_id=78)],
        ), \
                mock.patch.object(app, "clear_pending_steps"), \
                mock.patch.object(app.bot, "delete_message") as delete_message, \
                mock.patch.object(app.bot, "register_next_step_handler") as register:
            app._start_add_photo(999, 999)
            app._start_add_photo(999, 999)
        delete_message.assert_called_once_with(999, 77)
        register.assert_not_called()
        self.assertEqual(len(app._portfolio_upload_pending), 1)
        self.assertEqual(app._portfolio_upload_pending[999]["instruction_id"], 78)

    def test_no_double_save_for_same_photo_or_while_processing(self):
        self.start_upload(77)
        msg = photo_message(999, 55, "FILE_1")
        with mock.patch.object(app, "q_exec_checked", return_value=1) as save, \
                mock.patch.object(app, "_safe_delete"), \
                mock.patch.object(app, "send_screen"):
            self.assertTrue(app.save_portfolio_photo(msg))
            self.assertFalse(app.save_portfolio_photo(msg))
        self.assertEqual(save.call_count, 1)

        self.start_upload(78)
        with app.PORTFOLIO_UPLOAD_LOCK:
            app._portfolio_upload_pending[999]["processing"] = True
        with mock.patch.object(app, "q_exec_checked") as save2:
            self.assertFalse(app.save_portfolio_photo(photo_message(999, 56, "FILE_2")))
        save2.assert_not_called()

    def test_deletion_errors_do_not_break_cancel_or_success(self):
        self.start_upload(77)
        msg = text_message(999, "текст", 93)
        with mock.patch.object(app.bot, "delete_message", side_effect=RuntimeError("forbidden")) as delete_message, \
                mock.patch.object(app, "clear_state"):
            result = app.pre_handle_pending_actions(msg)
        self.assertIsInstance(result, app.telebot.ContinueHandling)
        delete_message.assert_called_once_with(999, 77)
        self.assertFalse(app._cancel_portfolio_upload(999))
        self.assertEqual(delete_message.call_count, 1)

        self.start_upload(78)
        with mock.patch.object(app.bot, "delete_message", side_effect=RuntimeError("forbidden")), \
                mock.patch.object(app, "q_exec_checked", return_value=1), \
                mock.patch.object(app, "send_screen") as send_screen:
            self.assertTrue(app.save_portfolio_photo(photo_message(999, 57, "FILE_3")))
        self.assertIn("Фото добавлено", send_screen.call_args.args[1])
        self.assertFalse(app._has_portfolio_upload(999, 999))

    def test_other_messages_and_sections_are_not_deleted(self):
        app._screens[999] = 111
        app._portfolio_messages[999] = [112]
        app._cover_messages[999] = [113]
        app._question_prompts[999] = [114]
        app._user_inputs[999] = [115]
        self.start_upload(77)
        with mock.patch.object(app.bot, "delete_message") as delete_message, \
                mock.patch.object(app, "clear_state"):
            app.pre_handle_pending_actions(text_message(999, "привет", 94))
        delete_message.assert_called_once_with(999, 77)
        self.assertEqual(app._screens[999], 111)
        self.assertEqual(app._portfolio_messages[999], [112])
        self.assertEqual(app._cover_messages[999], [113])
        self.assertEqual(app._question_prompts[999], [114])
        self.assertEqual(app._user_inputs[999], [115])

    def test_pre_handler_is_registered_before_other_message_handlers(self):
        names = [h.get("function").__name__ for h in app.bot.message_handlers]
        self.assertEqual(names[0], "pre_handle_pending_actions")


class MasterReplyFixTest(BaseFixTest):
    def test_master_can_answer_question_and_text_is_saved_before_deletion(self):
        with mock.patch.object(app, "q_one_checked", return_value={"user_id": 1, "question_text": "Вопрос?"}), \
                mock.patch.object(app.bot, "send_message", return_value=SimpleNamespace(message_id=50)) as send_message, \
                mock.patch.object(app, "clear_pending_steps"), \
                mock.patch.object(app.bot, "register_next_step_handler") as register, \
                mock.patch.object(app.bot, "answer_callback_query"):
            app.on_callback(call("ans_q:5", 999))
        register.assert_not_called()
        send_message.assert_called_once()
        self.assertEqual(app.get_state(999)["step"], "reply_to_q")

        events = []

        def fake_q_exec(sql, params=()):
            events.append(("save", sql, params))
            return 1

        def fake_delete(chat_id, message_id):
            events.append(("delete", message_id))

        msg = text_message(999, "Ответ клиенту", 70)
        with mock.patch.object(app, "q_exec", side_effect=fake_q_exec) as q_exec, \
                mock.patch.object(app, "_safe_delete", side_effect=fake_delete), \
                mock.patch.object(app, "q_one_checked", return_value={
                    "question_text": "Вопрос?", "confirmation_message_id": None}), \
                mock.patch.object(app.bot, "send_message", return_value=SimpleNamespace(message_id=80)) as client_send, \
                mock.patch.object(app, "send_screen") as send_screen:
            result = app.pre_handle_pending_actions(msg)
            self.assertIsInstance(result, app.telebot.ContinueHandling)
            self.assertEqual(app.get_state(999)["step"], "reply_to_q")
            app.on_text(msg)

        self.assertEqual(q_exec.call_count, 1)
        sql, params = q_exec.call_args.args[0], q_exec.call_args.args[1]
        self.assertIn("UPDATE questions", sql)
        self.assertEqual(params, ("Ответ клиенту", 5))
        self.assertEqual([e[0] for e in events][0], "save")
        self.assertIn(("delete", 70), events)
        self.assertLess(
            [e[0] for e in events].index("save"),
            [e[0] for e in events].index("delete"),
        )
        client_send.assert_called_once()
        self.assertEqual(client_send.call_args.args[0], 1)
        self.assertIn("Ответ клиенту", client_send.call_args.args[1])
        self.assertIn("Ответ сохранён", send_screen.call_args.args[1])
        self.assertIsNone(app.get_state(999))

    def test_reply_save_error_keeps_text_and_state_for_retry(self):
        app.set_state(999, "reply_to_q", q_id=5, client_id=1)
        msg = text_message(999, "Ответ", 71)
        with mock.patch.object(app, "q_exec", return_value=-1), \
                mock.patch.object(app, "q_one_checked", return_value={
                    "question_text": "Вопрос", "confirmation_message_id": None}), \
                mock.patch.object(app, "alert_admin_error"), \
                mock.patch.object(app, "_safe_delete") as safe_delete, \
                mock.patch.object(app.bot, "send_message") as client_send, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.save_master_reply(msg)
        safe_delete.assert_not_called()
        client_send.assert_not_called()
        self.assertIn("Не удалось сохранить ответ", send_screen.call_args.args[1])
        self.assertEqual(app.get_state(999)["step"], "reply_to_q")

        with mock.patch.object(app, "q_exec", return_value=1), \
                mock.patch.object(app, "_safe_delete") as safe_delete, \
                mock.patch.object(app, "q_one_checked", return_value={
                    "question_text": "Вопрос", "confirmation_message_id": None}), \
                mock.patch.object(app.bot, "send_message", return_value=SimpleNamespace(message_id=80)), \
                mock.patch.object(app, "send_screen"):
            app.save_master_reply(msg)
        safe_delete.assert_called_once_with(999, 71)
        self.assertIsNone(app.get_state(999))

    def test_section_transition_clears_reply_wait_and_new_text_is_not_saved(self):
        app.set_state(999, "reply_to_q", q_id=5, client_id=1)
        with mock.patch.object(app.bot, "answer_callback_query"), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.on_callback(call("adm:schedule", 999))
        self.assertIsNone(app.get_state(999))
        self.assertIn("Расписание", safe_edit.call_args.args[1])

        msg = text_message(999, "Просто текст", 72)
        with mock.patch.object(app, "q_exec_checked") as save, \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app.bot, "send_message") as client_send:
            result = app.pre_handle_pending_actions(msg)
            self.assertIsInstance(result, app.telebot.ContinueHandling)
            app.on_text(msg)
        save.assert_not_called()
        client_send.assert_not_called()
        self.assertIn("Панель управления", send_screen.call_args.args[1])

    def test_menu_button_during_reply_wait_is_not_saved_as_answer(self):
        app.set_state(999, "reply_to_q", q_id=5, client_id=1)
        msg = text_message(999, "📅 Записи", 73)
        result = app.pre_handle_pending_actions(msg)
        self.assertIsInstance(result, app.telebot.ContinueHandling)
        self.assertIsNone(app.get_state(999))
        with mock.patch.object(app, "q_exec_checked") as save, \
                mock.patch.object(app, "_drop_tap"), \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app, "_clear_active"), \
                mock.patch.object(app, "handle_admin_callback") as handle:
            app.on_text(msg)
        save.assert_not_called()
        handle.assert_called_once_with(mock.ANY, "adm:bookings")

    def test_command_during_reply_wait_clears_state_and_works_normally(self):
        app.set_state(999, "reply_to_q", q_id=5, client_id=1)
        msg = text_message(999, "/start", 74)
        result = app.pre_handle_pending_actions(msg)
        self.assertIsInstance(result, app.telebot.ContinueHandling)
        self.assertIsNone(app.get_state(999))
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "_clear_active"), \
                mock.patch.object(app, "clear_pending_steps"), \
                mock.patch.object(app, "send_admin_panel") as send_admin_panel:
            app.cmd_start(msg)
        send_admin_panel.assert_called_once_with(999)

    def test_completed_state_does_not_wait_for_old_answer(self):
        msg = text_message(999, "Новый текст", 75)
        with mock.patch.object(app, "q_exec_checked") as save, \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app.bot, "send_message") as client_send:
            app.on_text(msg)
        save.assert_not_called()
        client_send.assert_not_called()
        self.assertIn("Панель управления", send_screen.call_args.args[1])


class AdminFreeSlotsFixTest(BaseFixTest):
    def candidate(self, slot_id=1, date="2099-01-01", time="10:00",
                  service_name="Услуга", duration=30, break_min=0):
        return {
            "id": slot_id, "date": date, "time": time,
            "service_name": service_name, "duration": duration,
            "break_min": break_min,
        }

    def booked(self, date="2099-01-01", time="10:00", duration=60, break_min=0):
        return {"date": date, "time": time, "duration": duration, "break_min": break_min}

    def run_free(self, candidates, booked, limit=40):
        with mock.patch.object(app, "q_all_checked", side_effect=[candidates, booked]) as q_all, \
                mock.patch.object(app, "today_str", return_value="2026-12-22"), \
                mock.patch.object(app, "time_str", return_value="09:00"):
            result = app.admin_free_slots(limit=limit)
        return result, q_all

    def test_free_interval_without_overlap_is_shown(self):
        result, q_all = self.run_free(
            [self.candidate(1, time="10:00", duration=60)],
            [self.booked(time="12:00", duration=60)],
        )
        self.assertEqual([r["id"] for r in result], [1])
        self.assertEqual(q_all.call_count, 2)

    def test_occupied_interval_of_another_service_is_hidden(self):
        result, _ = self.run_free(
            [self.candidate(1, time="10:30", duration=30, service_name="B")],
            [self.booked(time="10:00", duration=60)],
        )
        self.assertEqual(result, [])

    def test_different_service_durations_and_break_are_respected(self):
        result, _ = self.run_free(
            [
                self.candidate(1, time="10:45", duration=30),
                self.candidate(2, time="11:15", duration=30),
                self.candidate(3, time="11:00", duration=30),
            ],
            [self.booked(time="10:00", duration=60, break_min=15)],
        )
        self.assertEqual([r["id"] for r in result], [2])

    def test_booking_starts_inside_checked_interval(self):
        result, _ = self.run_free(
            [self.candidate(1, time="10:00", duration=60)],
            [self.booked(time="10:30", duration=30)],
        )
        self.assertEqual(result, [])

    def test_booking_ends_inside_checked_interval(self):
        result, _ = self.run_free(
            [self.candidate(1, time="10:00", duration=60)],
            [self.booked(time="09:30", duration=45)],
        )
        self.assertEqual(result, [])

    def test_long_candidate_interval_overlaps_short_booking(self):
        result, _ = self.run_free(
            [self.candidate(1, time="09:00", duration=90)],
            [self.booked(time="10:00", duration=30)],
        )
        self.assertEqual(result, [])

    def test_boundaries_are_consistent_with_client_booking_overlap(self):
        cases = [
            ("free_before", "09:00", 30, "10:00", 60, 0, True),
            ("touching_start", "10:00", 30, "10:30", 30, 0, True),
            ("touching_end", "11:00", 30, "10:00", 60, 0, True),
            ("inside", "10:15", 30, "10:00", 60, 0, False),
            ("break_blocks", "11:00", 30, "10:00", 60, 15, False),
            ("break_boundary", "11:15", 30, "10:00", 60, 15, True),
        ]
        for name, cand_time, cand_len, booked_time, booked_len, brk, expected in cases:
            with self.subTest(name=name):
                result, _ = self.run_free(
                    [self.candidate(1, time=cand_time, duration=cand_len)],
                    [self.booked(time=booked_time, duration=booked_len, break_min=brk)],
                )
                self.assertEqual(bool(result), expected)

    def test_booking_on_other_date_does_not_hide_slot(self):
        result, _ = self.run_free(
            [self.candidate(1, date="2099-01-02", time="10:00", duration=60)],
            [self.booked(date="2099-01-01", time="10:00", duration=120)],
        )
        self.assertEqual([r["id"] for r in result], [1])

    def test_limit_is_applied_after_overlap_filtering(self):
        candidates = [
            self.candidate(1, time="09:00", duration=120),
            self.candidate(2, time="11:00", duration=10),
        ]
        for index in range(3, 44):
            candidates.append(self.candidate(index, time="12:00", duration=10))
        result, _ = self.run_free(candidates, [self.booked(time="09:00", duration=60)], limit=40)
        self.assertEqual(len(result), 40)
        ids = [r["id"] for r in result]
        self.assertNotIn(1, ids)
        self.assertIn(2, ids)

    def test_zero_duration_booked_service_falls_back_to_candidate_length(self):
        self.assertEqual(
            app._windows_for([{"time": "10:00", "duration": 0, "break_min": 0}], 30),
            [(600, 630)],
        )

    def test_adm_free_shows_only_filtered_slots_and_keeps_existing_ui(self):
        row = self.candidate(11, date="2099-01-01", time="10:00", service_name="Маникюр", duration=60)
        with mock.patch.object(app, "admin_free_slots", return_value=[row]), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.handle_admin_callback(call("adm:free", 999), "adm:free")
        self.assertIn("Свободные слоты", safe_edit.call_args.args[1])
        callbacks = kb_callbacks(safe_edit.call_args.args[2])
        self.assertIn("adel:11", callbacks)
        self.assertIn("adm:bookings", callbacks)

    def test_adm_free_empty_and_database_error_messages(self):
        with mock.patch.object(app, "admin_free_slots", return_value=[]), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.handle_admin_callback(call("adm:free", 999), "adm:free")
        self.assertIn("Свободных слотов нет", safe_edit.call_args.args[1])

        with mock.patch.object(app, "admin_free_slots", side_effect=app.DatabaseError("down")), \
                mock.patch.object(app, "alert_admin_error") as alert, \
                mock.patch.object(app, "admin_bookings_kb"), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.handle_admin_callback(call("adm:free", 999), "adm:free")
        alert.assert_called_once()
        self.assertIn("Не удалось загрузить свободные слоты", safe_edit.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
