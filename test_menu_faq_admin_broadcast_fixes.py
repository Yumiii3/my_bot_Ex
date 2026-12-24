import unittest
from types import SimpleNamespace
from unittest import mock

import test_update
from test_update import app, call, labels, message


def text_msg(user_id, text, entities=None, message_id=1):
    return SimpleNamespace(
        chat=SimpleNamespace(id=user_id, type="private"),
        from_user=SimpleNamespace(id=user_id, first_name="Test", username="test"),
        message_id=message_id,
        text=text,
        entities=entities,
        content_type="text",
    )


def kb_callbacks(kb):
    result = []
    for row in kb.keyboard:
        for button in row:
            if isinstance(button, dict):
                result.append(button.get("callback_data"))
            else:
                result.append(getattr(button, "callback_data", None))
    return result


def u16_slice(text, offset, length):
    raw = text.encode("utf-16-le")
    return raw[offset * 2:(offset + length) * 2].decode("utf-16-le")


class MenuNestedFixTests(unittest.TestCase):
    def setUp(self):
        app.set_preview(999, False)
        app.clear_state(999)

    def tearDown(self):
        app.set_preview(999, False)
        app.clear_state(999)

    def test_adm_commands_opens_nested_menu_with_help_text(self):
        c = call("adm:commands", 999)
        with mock.patch.object(app, "safe_edit") as safe_edit, \
                mock.patch.object(app, "clear_state") as clear_state:
            app.handle_admin_callback(c, "adm:commands")
        clear_state.assert_called_once_with(999)
        text = safe_edit.call_args.args[1]
        self.assertIn(app.master_commands_text(), text)
        kb = safe_edit.call_args.args[2]
        self.assertEqual(
            labels(kb),
            ["📢 Рассылка", "🔎 Поиск по ID", "❓ Вопросы клиентов",
             "✏️ Редактировать FAQ", "◀️ Назад"],
        )
        self.assertEqual(
            kb_callbacks(kb),
            ["adm:broadcast", "adm:find_id", "adm:questions",
             "adm:edit_faq", "adm:more"],
        )

    def test_adm_more_returns_first_level_menu(self):
        c = call("adm:more", 999)
        with mock.patch.object(app, "safe_edit") as safe_edit, \
                mock.patch.object(app, "clear_state") as clear_state:
            app.handle_admin_callback(c, "adm:more")
        clear_state.assert_called_once_with(999)
        kb = safe_edit.call_args.args[2]
        self.assertEqual(labels(kb), ["📁 Портфолио", "📖 Команды", "◀️ Назад"])
        self.assertEqual(kb_callbacks(kb), ["adm:portfolio", "adm:commands", "adm:menu"])

    def test_nested_menu_four_actions_are_routable(self):
        c = call("adm:broadcast", 999)
        with mock.patch.object(app, "safe_edit"), \
                mock.patch.object(app, "clear_state"), \
                mock.patch.object(app, "set_state") as set_state:
            app.handle_admin_callback(c, "adm:broadcast")
        set_state.assert_called_once_with(999, "broadcast_text")

        c = call("adm:find_id", 999)
        with mock.patch.object(app, "safe_edit"), \
                mock.patch.object(app, "clear_state"), \
                mock.patch.object(app, "set_state") as set_state:
            app.handle_admin_callback(c, "adm:find_id")
        set_state.assert_called_once_with(999, "client_id_search")

        c = call("adm:questions", 999)
        with mock.patch.object(app, "clear_state"), \
                mock.patch.object(app, "_show_my_questions") as show:
            app.handle_admin_callback(c, "adm:questions")
        show.assert_called_once_with(999, 999, edit_call=c)

        c = call("adm:edit_faq", 999)
        with mock.patch.object(app, "clear_state") as clear_state, \
                mock.patch.object(app, "_start_edit_faq") as start:
            app.handle_admin_callback(c, "adm:edit_faq")
        clear_state.assert_called_once_with(999)
        start.assert_called_once_with(999, 999)


class FaqCancelFixTests(unittest.TestCase):
    def setUp(self):
        app.set_preview(999, False)
        app.clear_state(999)

    def tearDown(self):
        app.set_preview(999, False)
        app.clear_state(999)

    def test_edit_faq_screen_has_back_button(self):
        with mock.patch.object(app, "q_one_checked", return_value={"value": "FAQ"}), \
                mock.patch.object(app, "set_state") as set_state, \
                mock.patch.object(app, "send_screen") as send_screen:
            app._start_edit_faq(999, 999)
        set_state.assert_called_once_with(999, "edit_faq_text")
        kb = send_screen.call_args.args[2]
        self.assertEqual(labels(kb), ["◀️ Назад"])
        self.assertEqual(kb_callbacks(kb), ["adm:cancel_edit_faq"])

    def test_cancel_edit_faq_clears_state_without_write_and_returns_commands(self):
        app.set_state(999, "edit_faq_text")
        c = call("adm:cancel_edit_faq", 999)
        with mock.patch.object(app, "safe_edit") as safe_edit, \
                mock.patch.object(app, "q_exec_checked") as q_exec:
            app.handle_admin_callback(c, "adm:cancel_edit_faq")
        self.assertIsNone(app.get_state(999))
        q_exec.assert_not_called()
        self.assertIn(app.master_commands_text(), safe_edit.call_args.args[1])
        kb = safe_edit.call_args.args[2]
        self.assertEqual(
            labels(kb),
            ["📢 Рассылка", "🔎 Поиск по ID", "❓ Вопросы клиентов",
             "✏️ Редактировать FAQ", "◀️ Назад"],
        )

    def test_after_faq_cancel_next_admin_text_is_not_saved_as_faq(self):
        app.set_state(999, "edit_faq_text")
        with mock.patch.object(app, "safe_edit"):
            app.handle_admin_callback(call("adm:cancel_edit_faq", 999),
                                     "adm:cancel_edit_faq")
        self.assertIsNone(app.get_state(999))
        with mock.patch.object(app, "q_exec_checked") as q_exec, \
                mock.patch.object(app, "send_admin_panel") as panel, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.on_text(text_msg(999, "Новый текст после отмены"))
        q_exec.assert_not_called()
        panel.assert_called_once_with(999)
        send_screen.assert_not_called()

    def test_faq_save_short_text_and_protected_question_still_work(self):
        with mock.patch.object(app, "q_exec_checked") as q_exec, \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app, "_drop_input"):
            app.save_new_faq(text_msg(999, "Коротко"))
        q_exec.assert_not_called()
        self.assertIn("слишком короткий", send_screen.call_args.args[1])

        protected = "Обычный вопрос — ответ\n• Как добраться? — чужой адрес"
        with mock.patch.object(app, "q_exec_checked") as q_exec, \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app, "_drop_input"):
            app.save_new_faq(text_msg(999, protected))
        q_exec.assert_not_called()
        self.assertIn("Как добраться", send_screen.call_args.args[1])


class AdminKeyboardFixTests(unittest.TestCase):
    def setUp(self):
        app.set_preview(999, False)
        app.clear_state(999)

    def tearDown(self):
        app.set_preview(999, False)
        app.clear_state(999)

    def test_admin_reply_keyboard_is_persistent_and_unchanged(self):
        kb = app.admin_reply_menu()
        self.assertTrue(kb.is_persistent)
        self.assertEqual(
            labels(kb),
            ["📅 Записи", "🗓 Расписание", "🧾 Услуги", "👥 Клиенты",
             "📊 Статистика", "⚙️ Ещё", "👁 Посмотреть глазами клиента"],
        )

    def test_notify_admin_restores_keyboard_without_inline_markup(self):
        with mock.patch.object(app, "safe_send") as safe_send, \
                mock.patch.object(app, "admin_reply_menu", return_value="ADMIN_KB"):
            app.notify_admin("Уведомление")
        safe_send.assert_called_once_with(app.ADMIN_ID, "Уведомление", "ADMIN_KB")

    def test_notify_admin_with_note_keeps_inline_button_without_extra_message(self):
        note_kb = app.types.InlineKeyboardMarkup()
        note_kb.add(app.types.InlineKeyboardButton("🗒 Заметка", callback_data="clnote:7"))
        with mock.patch.object(app, "safe_send") as safe_send:
            app.notify_admin("Новая запись", note_kb)
        safe_send.assert_called_once_with(app.ADMIN_ID, "Новая запись", note_kb)
        btn = safe_send.call_args.args[2].keyboard[0][0]
        self.assertEqual(btn.callback_data, "clnote:7")

    def test_note_callback_still_starts_client_note_state(self):
        client = {"user_id": 7, "name": "Анна", "notes": ""}
        c = call("clnote:7", 999)
        with mock.patch.object(app, "get_client", return_value=client), \
                mock.patch.object(app, "safe_send", return_value=SimpleNamespace(message_id=50)) as send, \
                mock.patch.object(app, "set_state") as set_state, \
                mock.patch.object(app, "_remember_screen"):
            app.handle_admin_callback(c, "clnote:7")
        self.assertTrue(send.called)
        set_state.assert_called_once_with(999, "client_note", client_id=7, prompt_id=50)

    def test_admin_text_without_state_shows_admin_panel_not_client_stub(self):
        with mock.patch.object(app, "send_admin_panel") as panel, \
                mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app, "q_exec_checked") as q_exec:
            app.on_text(text_msg(999, "Произвольный текст мастера"))
        panel.assert_called_once_with(999)
        send_screen.assert_not_called()
        q_exec.assert_not_called()

    def test_client_text_without_state_keeps_client_stub(self):
        with mock.patch.object(app, "send_screen") as send_screen, \
                mock.patch.object(app, "send_admin_panel") as panel:
            app.on_text(text_msg(1, "Текст клиента"))
        panel.assert_not_called()
        self.assertIn("Я всего лишь бот", send_screen.call_args.args[1])

    def test_admin_text_in_active_faq_state_is_not_intercepted(self):
        app.set_state(999, "edit_faq_text")
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "save_new_faq") as save_new_faq, \
                mock.patch.object(app, "send_admin_panel") as panel:
            app.on_text(text_msg(999, "Достаточно длинный текст FAQ"))
        save_new_faq.assert_called_once()
        panel.assert_not_called()


class BroadcastEntitiesFixTests(unittest.TestCase):
    def tearDown(self):
        app.clear_state(999)

    def test_entities_custom_emoji_formatting_and_newlines_are_preserved(self):
        text = "Привет 😀!\nЖирный и ссылка"
        emoji_pos = text.index("😀")
        bold_pos = text.index("Жирный")
        link_pos = text.index("ссылка")
        entities = [
            app.types.MessageEntity(
                "custom_emoji", app._utf16_len(text[:emoji_pos]), 2,
                custom_emoji_id="5368324170671202286",
            ),
            app.types.MessageEntity("bold", app._utf16_len(text[:bold_pos]), app._utf16_len("Жирный")),
            app.types.MessageEntity(
                "text_link", app._utf16_len(text[:link_pos]), app._utf16_len("ссылка"),
                url="https://example.test/",
            ),
        ]
        payloads = app._build_entity_broadcast_chunks(text, entities)
        self.assertEqual(len(payloads), 1)
        payload = payloads[0]
        self.assertEqual(payload["text"], app.BROADCAST_PREFIX_TEXT + text)
        self.assertIn("\n", payload["text"])
        prefix_len = app._utf16_len(app.BROADCAST_PREFIX_TEXT)
        found = payload["entities"]
        prefix_ent = [e for e in found if e.type == "bold" and e.offset == 0]
        self.assertEqual(len(prefix_ent), 1)
        self.assertEqual(prefix_ent[0].length, app._utf16_len(app.BROADCAST_PREFIX_TITLE))
        custom = [e for e in found if e.type == "custom_emoji"]
        self.assertEqual(len(custom), 1)
        self.assertEqual(custom[0].offset, prefix_len + app._utf16_len(text[:emoji_pos]))
        self.assertEqual(custom[0].length, 2)
        self.assertEqual(custom[0].custom_emoji_id, "5368324170671202286")
        link = [e for e in found if e.type == "text_link"]
        self.assertEqual(len(link), 1)
        self.assertEqual(link[0].url, "https://example.test/")
        self.assertEqual(link[0].offset, prefix_len + app._utf16_len(text[:link_pos]))

    def test_long_text_splits_and_recalculates_entity_offsets(self):
        text = "Ж" * 3600
        entities = [app.types.MessageEntity("bold", 0, 3600)]
        payloads = app._build_entity_broadcast_chunks(text, entities)
        self.assertEqual(len(payloads), 2)
        prefix_len = app._utf16_len(app.BROADCAST_PREFIX_TEXT)
        self.assertEqual(payloads[0]["text"], app.BROADCAST_PREFIX_TEXT + "Ж" * 3500)
        self.assertEqual(payloads[1]["text"], "Ж" * 100)
        src1 = [e for e in payloads[0]["entities"] if e.length == 3500]
        self.assertEqual(len(src1), 1)
        self.assertEqual(src1[0].offset, prefix_len)
        src2 = [e for e in payloads[1]["entities"] if e.type == "bold"]
        self.assertEqual(len(src2), 1)
        self.assertEqual(src2[0].offset, 0)
        self.assertEqual(src2[0].length, 100)

    def test_long_text_with_custom_emoji_keeps_ids_and_offsets(self):
        text = "А" * 3400 + "\n" + "😀" * 100
        entities = [
            app.types.MessageEntity(
                "custom_emoji", app._utf16_len(text[:text.index("😀")]) + 2 * i, 2,
                custom_emoji_id="id-%d" % i,
            )
            for i in range(100)
        ]
        payloads = app._build_entity_broadcast_chunks(text, entities)
        self.assertEqual(len(payloads), 2)
        self.assertEqual(payloads[0]["text"], app.BROADCAST_PREFIX_TEXT + "А" * 3400 + "\n")
        self.assertEqual(payloads[1]["text"], "😀" * 100)
        self.assertEqual([e.offset for e in payloads[1]["entities"]], [2 * i for i in range(100)])
        self.assertEqual(payloads[1]["entities"][0].custom_emoji_id, "id-0")
        self.assertEqual(payloads[1]["entities"][99].custom_emoji_id, "id-99")

    def test_run_broadcast_sends_entities_without_html_parse_mode(self):
        text = "Привет 😀"
        pos = text.index("😀")
        entities = [app.types.MessageEntity("custom_emoji", app._utf16_len(text[:pos]), 2,
                                            custom_emoji_id="5368324170671202286")]
        rows = [{"user_id": 1}, {"user_id": 2}]
        with mock.patch.object(app, "q_all_checked", return_value=rows), \
                mock.patch.object(app.bot, "send_message", side_effect=[
                    SimpleNamespace(message_id=1), SimpleNamespace(message_id=2)
                ]) as send, \
                mock.patch.object(app.time, "sleep"), \
                mock.patch.object(app, "send_screen") as send_screen:
            app._run_broadcast(999, 999, text, entities=entities)
        self.assertEqual(send.call_count, 2)
        for c in send.call_args_list:
            self.assertEqual(c.args[1], app.BROADCAST_PREFIX_TEXT + text)
            self.assertEqual(c.kwargs.get("parse_mode"), "")
            self.assertEqual(c.kwargs.get("entities")[1].custom_emoji_id, "5368324170671202286")
        report = send_screen.call_args_list[-1].args[1]
        self.assertIn("Доставлено полностью: <b>2</b>", report)
        self.assertIn("Не доставлено: <b>0</b>", report)

    def test_run_broadcast_entities_partial_delivery_is_reported(self):
        rows = [{"user_id": 1}, {"user_id": 2}]
        payloads = [{"text": "A", "entities": [app.types.MessageEntity("bold", 0, 1)]},
                    {"text": "B", "entities": [app.types.MessageEntity("bold", 0, 1)]}]

        def send(recipient, text, **kwargs):
            if recipient == 2:
                raise RuntimeError("Telegram error")
            return SimpleNamespace(message_id=1)

        with mock.patch.object(app, "q_all_checked", return_value=rows), \
                mock.patch.object(app, "_build_entity_broadcast_chunks", return_value=payloads), \
                mock.patch.object(app.bot, "send_message", side_effect=send), \
                mock.patch.object(app.time, "sleep"), \
                mock.patch.object(app, "send_screen") as send_screen:
            app._run_broadcast(999, 999, "Текст", entities=[{"type": "bold", "offset": 0, "length": 1}])
        report = send_screen.call_args_list[-1].args[1]
        self.assertIn("Доставлено полностью: <b>1</b>", report)
        self.assertIn("Не доставлено: <b>1</b>", report)

    def test_cmd_broadcast_extracts_payload_entities_after_command(self):
        raw = "/broadcast Привет 😀!"
        pos = raw.index("😀")
        entity = app.types.MessageEntity("custom_emoji", app._utf16_len(raw[:pos]), 2,
                                         custom_emoji_id="12345")
        msg = text_msg(999, raw, [entity])
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "preview_admin_denied", return_value=False), \
                mock.patch.object(app, "is_admin", return_value=True), \
                mock.patch.object(app, "_run_broadcast") as run:
            app.cmd_broadcast(msg)
        self.assertEqual(run.call_args.args[2], "Привет 😀!")
        ents = run.call_args.kwargs.get("entities")
        self.assertEqual(len(ents), 1)
        self.assertEqual(ents[0]["offset"], app._utf16_len("Привет "))
        self.assertEqual(ents[0]["custom_emoji_id"], "12345")

    def test_on_text_broadcast_state_passes_entities_to_broadcast(self):
        raw = "Привет 😀"
        pos = raw.index("😀")
        entity = app.types.MessageEntity("custom_emoji", app._utf16_len(raw[:pos]), 2,
                                         custom_emoji_id="777")
        app.set_state(999, "broadcast_text")
        msg = text_msg(999, raw, [entity])
        with mock.patch.object(app, "_drop_input"), \
                mock.patch.object(app, "_run_broadcast") as run:
            app.on_text(msg)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[2], raw)
        self.assertEqual(run.call_args.kwargs.get("entities"), [entity])
        self.assertIsNone(app.get_state(999))

    def test_empty_text_is_still_rejected_even_with_entities(self):
        with mock.patch.object(app, "q_all_checked") as q_all, \
                mock.patch.object(app, "send_screen") as send_screen:
            app._run_broadcast(999, 999, "   ", entities=[{"type": "bold", "offset": 0, "length": 1}])
        q_all.assert_not_called()
        self.assertIn("Напиши текст рассылки", send_screen.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
