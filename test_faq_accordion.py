import os
import unittest
from types import SimpleNamespace
from unittest import mock

import test_update

app = test_update.app
call = test_update.call
message = test_update.message

FAQ_RAW = (
    "💬 Вопросы и связь\n\n"
    "Напишите прямо в этот чат, и мастер ответит, как только освободится.\n\n"
    "<b>Часто спрашивают:</b>\n"
    "• можно ли с дизайном? — да\n"
    "• можно ли раньше/позже? — если есть окно, бот покажет\n"
    "• можно ли перенести запись? — да, через «Мои записи» или сообщением мастеру"
)
QUESTIONS = [
    "можно ли с дизайном?",
    "можно ли раньше/позже?",
    "можно ли перенести запись?",
]
ANSWERS = [
    "да",
    "если есть окно, бот покажет",
    "да, через «Мои записи» или сообщением мастеру",
]


def kb_buttons(kb):
    result = []
    for row in kb.keyboard:
        for button in row:
            result.append((
                getattr(button, "text", ""),
                getattr(button, "callback_data", None),
            ))
    return result


def kb_callbacks(kb):
    return {data: text for text, data in kb_buttons(kb) if data}


class FaqAccordionTest(unittest.TestCase):
    def setUp(self):
        for uid in (1, 999):
            app.set_preview(uid, False)
            app.clear_state(uid)
            app._screens.pop(uid, None)
            app._photo_screens.pop(uid, None)
            app._question_prompts.pop(uid, None)
            app._cover_messages.pop(uid, None)
            app._user_inputs.pop(uid, None)
            app._faq_extra_messages.pop(uid, None)

    def tearDown(self):
        self.setUp()

    def test_closed_faq_shows_question_list_without_answers(self):
        text, kb = app._faq_screen(FAQ_RAW)
        self.assertIn("💬 Вопросы и связь", text)
        self.assertIn("Часто спрашивают", text)
        self.assertNotIn("— да", text)
        self.assertNotIn("если есть окно", text)
        self.assertNotIn("через «Мои записи»", text)
        callbacks = kb_callbacks(kb)
        self.assertIn("faq_open:0", callbacks)
        self.assertIn("faq_open:1", callbacks)
        self.assertIn("faq_open:2", callbacks)
        self.assertIn("faq_open:howto", callbacks)
        self.assertNotIn("faq_close:0", callbacks)
        self.assertNotIn("faq_list", callbacks)
        self.assertIn("back_to_main", callbacks)

    def test_each_ordinary_question_expands_only_selected_answer(self):
        for index, (question, answer) in enumerate(zip(QUESTIONS, ANSWERS)):
            with self.subTest(index=index):
                text, kb = app._faq_screen(FAQ_RAW, str(index))
                self.assertIn(question, text)
                self.assertIn(f"<b>{question}</b>", text)
                self.assertIn(answer, text)
                for other_index, other_question in enumerate(QUESTIONS):
                    if other_index != index:
                        self.assertNotIn(other_question, text)
                callbacks = kb_callbacks(kb)
                self.assertIn(f"faq_close:{index}", callbacks)
                self.assertIn("faq_list", callbacks)
                self.assertIn("back_to_main", callbacks)
                for other_index in range(len(QUESTIONS)):
                    if other_index != index:
                        self.assertIn(f"faq_open:{other_index}", callbacks)

    def test_closing_via_callback_returns_closed_list(self):
        closed_text, _ = app._faq_screen(FAQ_RAW)
        with mock.patch.object(app, "_faq_raw_text", return_value=FAQ_RAW), \
                mock.patch.object(app, "safe_edit") as safe_edit, \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app.bot, "send_message") as send_message, \
                mock.patch.object(app.bot, "answer_callback_query"):
            app.on_callback(call("faq_close:0", 1))
        safe_edit.assert_called_once()
        text, kb = safe_edit.call_args.args[1], safe_edit.call_args.args[2]
        self.assertEqual(text, closed_text)
        self.assertIn("faq_open:0", kb_callbacks(kb))
        self.assertNotIn("faq_list", kb_callbacks(kb))
        send_screen.assert_not_called()
        send_message.assert_not_called()

    def test_switching_questions_replaces_open_answer(self):
        first_text, _ = app._faq_screen(FAQ_RAW, "0")
        second_text, second_kb = app._faq_screen(FAQ_RAW, "2")
        self.assertIn(ANSWERS[0], first_text)
        self.assertNotIn(ANSWERS[1], second_text)
        self.assertIn(ANSWERS[2], second_text)
        self.assertNotIn(QUESTIONS[0], second_text)
        callbacks = kb_callbacks(second_kb)
        self.assertIn("faq_close:2", callbacks)
        self.assertIn("faq_open:0", callbacks)
        self.assertIn("faq_list", callbacks)

    def test_howto_expands_with_address_description_and_landmarks(self):
        text, kb = app._faq_screen(FAQ_RAW, "howto")
        cfg = app.FAQ_HOWTO_CONFIG
        self.assertIn(cfg["address"], text)
        self.assertIn(cfg["description"], text)
        self.assertIn(cfg["landmarks"], text)
        self.assertIn("Как добраться?", text)
        callbacks = kb_callbacks(kb)
        self.assertIn("faq_close:howto", callbacks)
        self.assertNotIn("faq_open:howto", callbacks)
        self.assertIn("faq_list", callbacks)

    def test_howto_custom_config_is_escaped(self):
        custom = {
            "question": "📍 Как добраться?",
            "address": "Адрес <тест> & 1",
            "description": "Описание <b>маршрута</b>",
            "landmarks": "Ориентир & рядом",
            "photo": "",
        }
        with mock.patch.object(app, "FAQ_HOWTO_CONFIG", custom):
            text = app._faq_howto_text()
        self.assertIn("Адрес &lt;тест&gt; &amp; 1", text)
        self.assertIn("Описание &lt;b&gt;маршрута&lt;/b&gt;", text)
        self.assertIn("Ориентир &amp; рядом", text)

    def test_howto_photo_detection_for_path_file_id_and_missing(self):
        self.assertIsNone(app._faq_howto_photo())
        with mock.patch.object(app, "FAQ_HOWTO_CONFIG", dict(app.FAQ_HOWTO_CONFIG, photo="cover.jpg")):
            self.assertEqual(
                app._faq_howto_photo(),
                ("path", os.path.join(app.BASE_DIR, "cover.jpg")),
            )
        with mock.patch.object(app, "FAQ_HOWTO_CONFIG", dict(app.FAQ_HOWTO_CONFIG, photo="AgAC_test_file_id")):
            self.assertEqual(app._faq_howto_photo(), ("file_id", "AgAC_test_file_id"))
        with mock.patch.object(app, "FAQ_HOWTO_CONFIG", dict(app.FAQ_HOWTO_CONFIG, photo="missing.jpg")):
            self.assertIsNone(app._faq_howto_photo())

    def test_howto_photo_is_sent_and_old_text_message_removed(self):
        config = dict(
            app.FAQ_HOWTO_CONFIG,
            photo="cover.jpg",
            address="Тестовый адрес для FAQ",
        )
        sent = SimpleNamespace(message_id=55)
        with mock.patch.object(app, "FAQ_HOWTO_CONFIG", config), \
                mock.patch.object(app, "_faq_raw_text", return_value=FAQ_RAW), \
                mock.patch.object(app.bot, "answer_callback_query"), \
                mock.patch.object(app.bot, "send_photo", return_value=sent) as send_photo, \
                mock.patch.object(app, "_safe_delete") as safe_delete, \
                mock.patch.object(app, "_remember_screen") as remember_screen, \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.on_callback(call("faq_open:howto", 1))
        send_photo.assert_called_once()
        args, kwargs = send_photo.call_args
        self.assertEqual(args[0], 1)
        self.assertIsNotNone(args[1])
        self.assertIn("Тестовый адрес для FAQ", kwargs["caption"])
        self.assertEqual(kwargs["parse_mode"], "HTML")
        self.assertIn("faq_close:howto", kb_callbacks(kwargs["reply_markup"]))
        self.assertIn("faq_list", kb_callbacks(kwargs["reply_markup"]))
        safe_delete.assert_called_once_with(1, 10)
        remember_screen.assert_called_once_with(1, sent, photo=True)
        safe_edit.assert_not_called()

    def test_howto_file_id_is_passed_to_send_photo(self):
        config = dict(app.FAQ_HOWTO_CONFIG, photo="AgAC_test_file_id")
        text, kb = app._faq_screen(FAQ_RAW, "howto")
        with mock.patch.object(app, "FAQ_HOWTO_CONFIG", config), \
                mock.patch.object(app.bot, "send_photo", return_value=SimpleNamespace(message_id=77)) as send_photo:
            sent = app._send_faq_howto_photo(1, text, kb)
        self.assertIsNotNone(sent)
        send_photo.assert_called_once_with(
            1, "AgAC_test_file_id", caption=text,
            parse_mode="HTML", reply_markup=kb,
        )

    def test_howto_without_photo_uses_same_message_text(self):
        config = dict(app.FAQ_HOWTO_CONFIG, photo="")
        with mock.patch.object(app, "FAQ_HOWTO_CONFIG", config), \
                mock.patch.object(app, "_faq_raw_text", return_value=FAQ_RAW), \
                mock.patch.object(app.bot, "answer_callback_query"), \
                mock.patch.object(app.bot, "send_photo") as send_photo, \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.on_callback(call("faq_open:howto", 1))
        send_photo.assert_not_called()
        safe_edit.assert_called_once()
        text, kb = safe_edit.call_args.args[1], safe_edit.call_args.args[2]
        self.assertIn(config["address"], text)
        self.assertIn(config["description"], text)
        self.assertIn("faq_close:howto", kb_callbacks(kb))

    def test_howto_missing_photo_falls_back_to_text_without_error(self):
        config = dict(app.FAQ_HOWTO_CONFIG, photo="missing.jpg")
        with mock.patch.object(app, "FAQ_HOWTO_CONFIG", config), \
                mock.patch.object(app, "_faq_raw_text", return_value=FAQ_RAW), \
                mock.patch.object(app.bot, "answer_callback_query"), \
                mock.patch.object(app.bot, "send_photo") as send_photo, \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.on_callback(call("faq_open:howto", 1))
        send_photo.assert_not_called()
        safe_edit.assert_called_once()
        self.assertIn(config["address"], safe_edit.call_args.args[1])

    def test_admin_cannot_edit_or_delete_reserved_howto(self):
        new_text = (
            "💬 Вопросы и связь\n\n<b>Часто спрашивают:</b>\n"
            "• Новый вопрос — новый ответ\n"
            "• Как добраться? — чужой адрес"
        )
        with mock.patch.object(app, "q_exec_checked") as q_exec, \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app, "_drop_input"):
            app.save_new_faq(message(999, new_text))
        q_exec.assert_not_called()
        self.assertIn("Как добраться", send_screen.call_args.args[1])
        self.assertIn("закреплён", send_screen.call_args.args[1])

    def test_admin_can_edit_ordinary_questions(self):
        new_text = (
            "💬 Вопросы и связь\n\n<b>Часто спрашивают:</b>\n"
            "• Новый вопрос — новый ответ"
        )
        with mock.patch.object(app, "q_exec_checked") as q_exec, \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app, "_drop_input"):
            app.save_new_faq(message(999, new_text))
        q_exec.assert_called_once_with(
            "UPDATE config SET value=%s WHERE key='faq_text'",
            (new_text,), min_rows=1,
        )
        self.assertIn("обновлён", send_screen.call_args.args[1])
        closed_text, closed_kb = app._faq_screen(new_text)
        self.assertNotIn("новый ответ", closed_text)
        self.assertIn("faq_open:0", kb_callbacks(closed_kb))
        self.assertIn("faq_open:howto", kb_callbacks(closed_kb))
        open_text, _ = app._faq_screen(new_text, "0")
        self.assertIn("новый ответ", open_text)
        self.assertIn("Новый вопрос", open_text)

    def test_reserved_howto_line_in_legacy_faq_text_is_ignored(self):
        raw = FAQ_RAW + "\n• Как добраться? — чужой адрес"
        header, items = app._faq_parse_items(raw)
        howto_items = [item for item in items if item["key"] == "howto"]
        self.assertEqual(len(howto_items), 1)
        self.assertTrue(howto_items[0]["protected"])
        self.assertIn(app.FAQ_HOWTO_CONFIG["address"], howto_items[0]["answer"])
        self.assertNotIn("чужой адрес", header)
        self.assertNotIn("чужой адрес", howto_items[0]["answer"])
        text, kb = app._faq_screen(raw, "howto")
        self.assertNotIn("чужой адрес", text)
        callbacks = kb_callbacks(kb)
        self.assertIn("faq_close:howto", callbacks)
        self.assertEqual(
            sum(1 for data in callbacks if data.endswith("howto")),
            1,
        )

    def test_admin_edit_screen_explains_protected_howto_and_format(self):
        with mock.patch.object(app, "q_one_checked", return_value={"value": FAQ_RAW}), \
                mock.patch.object(app, "set_state") as set_state, \
                mock.patch.object(app, "send_screen") as send_screen:
            app._start_edit_faq(999, 999)
        set_state.assert_called_once_with(999, "edit_faq_text")
        text = send_screen.call_args.args[1]
        self.assertIn("Как добраться?» закреплён", text)
        self.assertIn("• вопрос — ответ", text)

    def test_faq_toggle_preserves_client_question_prompt_and_state(self):
        app._question_prompts[1] = [777]
        app.set_state(1, "await_client_question")
        with mock.patch.object(app, "_faq_raw_text", return_value=FAQ_RAW), \
                mock.patch.object(app, "safe_edit") as safe_edit, \
                mock.patch.object(app, "_drop_question_prompt") as drop_prompt, \
                mock.patch.object(app, "clear_state") as clear_state, \
                mock.patch.object(app.bot, "answer_callback_query"):
            app.on_callback(call("faq_open:0", 1))
        drop_prompt.assert_not_called()
        clear_state.assert_not_called()
        self.assertEqual(app._question_prompts.get(1), [777])
        state = app.get_state(1)
        self.assertIsNotNone(state)
        self.assertEqual(state["step"], "await_client_question")
        safe_edit.assert_called_once()

    def test_faq_contact_sends_prompt_and_sets_question_state(self):
        with mock.patch.object(app, "_drop_tap") as drop_tap, \
                mock.patch.object(app, "_clear_active") as clear_active, \
                mock.patch.object(app, "_faq_raw_text", return_value=FAQ_RAW), \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app, "safe_send", return_value=SimpleNamespace(message_id=321)) as safe_send, \
                mock.patch.object(app, "_track_id") as track_id, \
                mock.patch.object(app, "set_state") as set_state:
            app.faq_contact(message(1, app.BTN_FAQ))
        drop_tap.assert_called_once()
        clear_active.assert_called_once_with(1)
        send_screen.assert_called_once()
        text, kb = send_screen.call_args.args[1], send_screen.call_args.args[2]
        self.assertNotIn("— да", text)
        self.assertIn("faq_open:howto", kb_callbacks(kb))
        self.assertIn("✍️ Если у тебя есть вопрос", safe_send.call_args.args[1])
        track_id.assert_called_once_with(app._question_prompts, 1, safe_send.return_value)
        set_state.assert_called_once_with(1, "await_client_question")

    def test_faq_callbacks_edit_in_place_without_sending_new_messages(self):
        with mock.patch.object(app, "_faq_raw_text", return_value=FAQ_RAW), \
                mock.patch.object(app, "safe_edit") as safe_edit, \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app.bot, "send_message") as send_message, \
                mock.patch.object(app.bot, "send_photo") as send_photo, \
                mock.patch.object(app.bot, "answer_callback_query"):
            for data in ("faq_open:0", "faq_close:0", "faq_list", "faq_open:1"):
                app.on_callback(call(data, 1))
        self.assertEqual(safe_edit.call_count, 4)
        send_screen.assert_not_called()
        send_message.assert_not_called()
        send_photo.assert_not_called()

    def test_preview_faq_callbacks_are_allowed_and_keep_preview_back(self):
        self.assertTrue(app.preview_callback_allowed("faq_open:0"))
        self.assertTrue(app.preview_callback_allowed("faq_close:howto"))
        self.assertTrue(app.preview_callback_allowed("faq_list"))
        self.assertFalse(app.preview_callback_allowed("adm:menu"))
        self.assertFalse(app.preview_callback_allowed("howto:open"))
        text, kb = app._faq_screen(FAQ_RAW, "0", preview=True)
        callbacks = kb_callbacks(kb)
        self.assertIn("preview:exit", callbacks)
        self.assertNotIn("back_to_main", callbacks)

    def test_legacy_labeled_faq_format_is_supported(self):
        raw = (
            "💬 Вопросы и связь\n\n"
            "Вопрос: Можно ли с дизайном?\n"
            "Ответ: Да, можно.\n\n"
            "Вопрос: Можно ли перенести запись?\n"
            "Ответ: Да, через «Мои записи»."
        )
        header, items = app._faq_parse_items(raw)
        self.assertEqual(header, "💬 Вопросы и связь")
        self.assertEqual(
            [item["question"] for item in items[:-1]],
            ["Можно ли с дизайном?", "Можно ли перенести запись?"],
        )
        self.assertEqual(items[0]["answer"], "Да, можно.")
        self.assertEqual(items[1]["answer"], "Да, через «Мои записи».")
        closed_text, closed_kb = app._faq_screen(raw)
        self.assertNotIn("Да, можно.", closed_text)
        self.assertIn("faq_open:0", kb_callbacks(closed_kb))
        open_text, _ = app._faq_screen(raw, "0")
        self.assertIn("Да, можно.", open_text)

    def test_legacy_numbered_multiline_faq_format_is_supported(self):
        raw = (
            "💬 Вопросы и связь\n\n"
            "1. Можно ли с дизайном?\n"
            "Да, можно.\n"
            "2. Можно ли перенести запись?\n"
            "Да, через «Мои записи»."
        )
        header, items = app._faq_parse_items(raw)
        self.assertEqual(header, "💬 Вопросы и связь")
        self.assertEqual(
            [item["answer"] for item in items[:-1]],
            ["Да, можно.", "Да, через «Мои записи»."],
        )
        closed_text, _ = app._faq_screen(raw)
        self.assertNotIn("Да, можно.", closed_text)
        open_text, _ = app._faq_screen(raw, "1")
        self.assertIn("Да, через «Мои записи».", open_text)

    def test_legacy_question_answer_lines_format_is_supported(self):
        raw = (
            "💬 Вопросы и связь\n\n"
            "Можно ли с дизайном?\n"
            "Да, можно.\n\n"
            "Можно ли перенести запись?\n"
            "Да, через «Мои записи»."
        )
        _, items = app._faq_parse_items(raw)
        self.assertEqual(
            [item["question"] for item in items[:-1]],
            ["Можно ли с дизайном?", "Можно ли перенести запись?"],
        )
        self.assertEqual(items[0]["answer"], "Да, можно.")
        text, _ = app._faq_screen(raw, "0")
        self.assertIn("Да, можно.", text)

    def test_legacy_single_line_without_bullet_is_supported(self):
        raw = (
            "💬 Вопросы и связь\n\n"
            "Можно ли с дизайном? — да\n"
            "Можно ли перенести запись? — да, через «Мои записи»."
        )
        _, items = app._faq_parse_items(raw)
        self.assertEqual(
            [item["question"] for item in items[:-1]],
            ["Можно ли с дизайном?", "Можно ли перенести запись?"],
        )

    def test_legacy_plain_intro_is_not_lost(self):
        raw = (
            "💬 Вопросы и связь\n\n"
            "Напишите прямо в этот чат, и мастер ответит, как только освободится."
        )
        header, items = app._faq_parse_items(raw)
        self.assertEqual(header, raw)
        self.assertEqual([item["key"] for item in items], ["howto"])
        text, _ = app._faq_screen(raw)
        self.assertEqual(text, raw)

    def test_photo_caption_over_limit_falls_back_to_full_text(self):
        long_desc = "Д" * 1200
        config = dict(app.FAQ_HOWTO_CONFIG, photo="cover.jpg", description=long_desc)
        with mock.patch.object(app, "FAQ_HOWTO_CONFIG", config), \
                mock.patch.object(app, "_faq_raw_text", return_value=FAQ_RAW), \
                mock.patch.object(app.bot, "answer_callback_query"), \
                mock.patch.object(app.bot, "send_photo") as send_photo, \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.on_callback(call("faq_open:howto", 1))
        send_photo.assert_not_called()
        safe_edit.assert_called_once()
        text, kb = safe_edit.call_args.args[1], safe_edit.call_args.args[2]
        self.assertIn(long_desc, text)
        self.assertIn(config["address"], text)
        self.assertGreater(app._utf16_len(text), app.TELEGRAM_PHOTO_CAPTION_LIMIT)
        self.assertLessEqual(app._utf16_len(text), app.MAX_MSG_LEN)
        self.assertIn("faq_close:howto", kb_callbacks(kb))

    def test_photo_caption_limit_rejects_oversized_caption(self):
        text = "x" * (app.TELEGRAM_PHOTO_CAPTION_LIMIT + 1)
        with mock.patch.object(app.bot, "send_photo") as send_photo:
            sent = app._send_faq_howto_photo(
                1, text, None, photo_info=("file_id", "AgAC_test_file_id"),
            )
        self.assertIsNone(sent)
        send_photo.assert_not_called()

    def test_long_howto_text_over_message_limit_splits_without_loss(self):
        long_desc = "Д" * 5000
        config = dict(app.FAQ_HOWTO_CONFIG, photo="cover.jpg", description=long_desc)
        sent_msgs = []

        def fake_send(chat_id, chunk, reply_markup=None):
            msg = SimpleNamespace(message_id=100 + len(sent_msgs))
            sent_msgs.append(msg)
            return msg

        with mock.patch.object(app, "FAQ_HOWTO_CONFIG", config), \
                mock.patch.object(app, "_faq_raw_text", return_value=FAQ_RAW), \
                mock.patch.object(app.bot, "answer_callback_query"), \
                mock.patch.object(app.bot, "send_photo") as send_photo, \
                mock.patch.object(app.bot, "send_message", side_effect=fake_send) as send_message, \
                mock.patch.object(app, "_safe_delete") as safe_delete, \
                mock.patch.object(app, "_remember_screen") as remember_screen:
            expected_text, _ = app._faq_screen(FAQ_RAW, "howto")
            app.on_callback(call("faq_open:howto", 1))
        send_photo.assert_not_called()
        self.assertGreater(send_message.call_count, 1)
        chunks = [c.args[1] for c in send_message.call_args_list]
        self.assertEqual("".join(chunks), expected_text)
        self.assertIn(long_desc, "".join(chunks))
        self.assertTrue(all(app._utf16_len(chunk) <= app.MAX_MSG_LEN for chunk in chunks))
        for index, call_args in enumerate(send_message.call_args_list):
            if index == len(chunks) - 1:
                self.assertIsNotNone(call_args.kwargs.get("reply_markup"))
            else:
                self.assertIsNone(call_args.kwargs.get("reply_markup"))
        safe_delete.assert_any_call(1, 10)
        remember_screen.assert_called_once_with(1, sent_msgs[-1], photo=False)
        self.assertEqual(
            app._faq_extra_messages.get(1),
            [msg.message_id for msg in sent_msgs[:-1]],
        )

    def test_long_faq_overflow_cleaned_when_returning_to_list(self):
        app._faq_extra_messages[1] = [100, 101]
        app._screens[1] = 102
        closed_text, _ = app._faq_screen(FAQ_RAW)
        with mock.patch.object(app, "_faq_raw_text", return_value=FAQ_RAW), \
                mock.patch.object(app, "_safe_delete") as safe_delete, \
                mock.patch.object(app, "safe_edit") as safe_edit, \
                mock.patch.object(app.bot, "answer_callback_query"):
            app.on_callback(call("faq_close:howto", 1))
        self.assertIsNone(app._faq_extra_messages.get(1))
        safe_delete.assert_any_call(1, 100)
        safe_delete.assert_any_call(1, 101)
        safe_edit.assert_called_once()
        self.assertEqual(safe_edit.call_args.args[1], closed_text)

    def test_clear_active_deletes_faq_overflow_messages(self):
        app._faq_extra_messages[1] = [201, 202]
        with mock.patch.object(app, "_safe_delete") as safe_delete, \
                mock.patch.object(app, "_screen_clear", return_value=None):
            app._clear_active(1)
        safe_delete.assert_any_call(1, 201)
        safe_delete.assert_any_call(1, 202)
        self.assertNotIn(1, app._faq_extra_messages)


if __name__ == "__main__":
    unittest.main()
