import threading
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from test_update import app, call, labels


def text_message(user_id, text, message_id=1):
    return SimpleNamespace(
        chat=SimpleNamespace(id=user_id, type="private"),
        from_user=SimpleNamespace(id=user_id, first_name="Test", username="test"),
        message_id=message_id,
        text=text,
    )


class FakeCursor:
    def __init__(self, conn, handler):
        self.conn = conn
        self.handler = handler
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

    def executemany(self, sql, seq):
        rows = list(seq)
        self.conn.executed.append((sql, rows))


class FakeConn:
    def __init__(self, handler):
        self.handler = handler
        self.executed = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def cursor(self, cursor_factory=None):
        return FakeCursor(self, self.handler)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


class ReminderP1P6Tests(unittest.TestCase):
    def setUp(self):
        app.set_preview(999, False)
        self.now = datetime(2026, 12, 22, 10, 0, tzinfo=timezone(timedelta(hours=3)))
        self.reminder = {
            "id": 41,
            "user_id": 77,
            "text": "Напоминание",
            "remind_time": "2026-12-22 09:00",
            "slot_id": 5,
            "kind": "confirm",
        }
        self.slot = {
            "id": 5,
            "service_id": 1,
            "date": "2026-12-23",
            "time": "12:00",
            "is_booked": 1,
            "client_id": 77,
            "client_name": "Клиент",
            "service_name": "Стрижка",
            "price": 1000,
            "duration": 60,
            "break_min": 0,
        }

    def _run(self, handler, *, get_slot, send_side_effect=None, events=None):
        conn = FakeConn(handler)
        alerts = []
        if events is None:
            events = []

        def fake_send(*args, **kwargs):
            events.append("send")
            if send_side_effect is not None:
                return send_side_effect(*args, **kwargs)
            return SimpleNamespace(message_id=1)

        with mock.patch.object(app, "now_local", return_value=self.now), \
                mock.patch.object(app.psycopg2, "connect", return_value=conn), \
                mock.patch.object(app, "get_slot", **get_slot), \
                mock.patch.object(app, "render_reminder_banner", return_value=None), \
                mock.patch.object(app.bot, "send_message", side_effect=fake_send) as send_message, \
                mock.patch.object(app, "alert_admin_error", side_effect=lambda *a, **k: alerts.append(a)):
            app.check_reminders()
        return conn, send_message, alerts, events

    def _base_handler(self, update_mode="ok", events=None):
        def handler(sql, params, cur, conn):
            s = " ".join(sql.split())
            if "SELECT pg_try_advisory_lock" in s:
                cur._one = {"locked": True}
            elif "SELECT id, user_id, text, remind_time, slot_id, kind" in s:
                cur._all = [dict(self.reminder)]
            elif "UPDATE reminders SET is_sent=1" in s:
                if events is not None:
                    events.append("update")
                if update_mode == "error":
                    raise RuntimeError("db write failed")
                if update_mode == "zero":
                    cur.rowcount = 0
                    return
                cur.rowcount = 1
            elif "SELECT pg_advisory_unlock" in s:
                cur._one = (True,)
        return handler

    def test_slot_read_db_error_does_not_mark_sent_and_unlocks(self):
        conn, send_message, alerts, _ = self._run(
            self._base_handler(),
            get_slot={"side_effect": app.DatabaseError("db down")},
        )
        self.assertFalse(any("UPDATE reminders SET is_sent=1" in sql for sql, _ in conn.executed))
        send_message.assert_not_called()
        self.assertTrue(alerts)
        self.assertTrue(any("pg_advisory_unlock" in sql for sql, _ in conn.executed))
        self.assertTrue(conn.closed)

    def test_missing_slot_marks_sent_without_message(self):
        conn, send_message, _, _ = self._run(
            self._base_handler(),
            get_slot={"return_value": None},
        )
        updates = [(sql, params) for sql, params in conn.executed
                   if "UPDATE reminders SET is_sent=1" in " ".join(sql.split())]
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0][1], (41,))
        send_message.assert_not_called()
        self.assertTrue(any("pg_advisory_unlock" in sql for sql, _ in conn.executed))

    def test_successful_reminder_sends_then_marks_sent(self):
        events = []
        conn, send_message, alerts, _ = self._run(
            self._base_handler(events=events),
            get_slot={"return_value": dict(self.slot)},
            events=events,
        )
        send_message.assert_called_once()
        self.assertIn("Напоминание о визите", send_message.call_args.args[1])
        kb = send_message.call_args.kwargs["reply_markup"]
        self.assertIn("✅ Приду, всё в силе", labels(kb))
        self.assertIn("❌ Отменить запись", labels(kb))
        updates = [(sql, params) for sql, params in conn.executed
                   if "UPDATE reminders SET is_sent=1" in " ".join(sql.split())]
        self.assertEqual(len(updates), 1)
        self.assertEqual(events, ["send", "update"])
        self.assertFalse(alerts)
        self.assertTrue(conn.closed)

    def test_db_error_after_send_does_not_resend_same_call(self):
        events = []
        conn, send_message, alerts, _ = self._run(
            self._base_handler(update_mode="error", events=events),
            get_slot={"return_value": dict(self.slot)},
        )
        send_message.assert_called_once()
        updates = [(sql, params) for sql, params in conn.executed
                   if "UPDATE reminders SET is_sent=1" in " ".join(sql.split())]
        self.assertEqual(len(updates), 1)
        self.assertTrue(alerts)
        self.assertTrue(any("Фиксация напоминания" in str(a) for a in alerts))
        self.assertTrue(any("pg_advisory_unlock" in sql for sql, _ in conn.executed))
        self.assertTrue(conn.closed)

    def test_zero_rowcount_mark_is_reported_without_resend(self):
        conn, send_message, alerts, _ = self._run(
            self._base_handler(update_mode="zero"),
            get_slot={"return_value": dict(self.slot)},
        )
        send_message.assert_called_once()
        updates = [(sql, params) for sql, params in conn.executed
                   if "UPDATE reminders SET is_sent=1" in " ".join(sql.split())]
        self.assertEqual(len(updates), 1)
        self.assertTrue(any("Фиксация напоминания" in str(a) for a in alerts))
        self.assertTrue(any("pg_advisory_unlock" in sql for sql, _ in conn.executed))


class ScheduleP2Tests(unittest.TestCase):
    def setUp(self):
        app.set_preview(999, False)

    def test_adel_db_error_does_not_confirm_deletion(self):
        with mock.patch.object(app, "q_exec_checked", side_effect=app.DatabaseError("db")), \
                mock.patch.object(app, "alert_admin_error"), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.handle_admin_callback(call("adel:5", 999), "adel:5")
        text = safe_edit.call_args.args[1]
        self.assertIn("ошибка базы данных", text.lower())
        self.assertNotIn("Слот удалён", text)

    def test_delsl1_db_read_error_does_not_delete(self):
        with mock.patch.object(app, "q_one_checked", side_effect=app.DatabaseError("db")), \
                mock.patch.object(app, "q_exec_checked") as q_exec, \
                mock.patch.object(app, "alert_admin_error"), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.handle_admin_callback(call("delsl1:5", 999), "delsl1:5")
        q_exec.assert_not_called()
        self.assertIn("Не удалось загрузить слот", safe_edit.call_args.args[1])

    def test_delsl1_db_delete_error_does_not_confirm(self):
        row = {"service_id": 2, "date": "2026-12-23", "time": "10:30", "is_booked": 0}
        with mock.patch.object(app, "q_one_checked", return_value=row), \
                mock.patch.object(app, "q_exec_checked", side_effect=app.DatabaseError("db")), \
                mock.patch.object(app, "alert_admin_error"), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.handle_admin_callback(call("delsl1:5", 999), "delsl1:5")
        text = safe_edit.call_args.args[1]
        self.assertIn("Не удалось удалить слот", text)
        self.assertNotIn("Слот 10:30 удалён", text)

    def test_delsl1_success_and_missing_and_booked_states(self):
        row = {"service_id": 2, "date": "2026-12-23", "time": "10:30", "is_booked": 0}
        with mock.patch.object(app, "q_one_checked", return_value=row), \
                mock.patch.object(app, "q_exec_checked", return_value=1) as q_exec, \
                mock.patch.object(app, "_render_delslot_day") as render:
            app.handle_admin_callback(call("delsl1:5", 999), "delsl1:5")
        q_exec.assert_called_once()
        self.assertIn("✅ Слот 10:30 удалён.", render.call_args.args[3])

        with mock.patch.object(app, "q_one_checked", return_value=None), \
                mock.patch.object(app, "q_exec_checked") as q_exec, \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.handle_admin_callback(call("delsl1:5", 999), "delsl1:5")
        q_exec.assert_not_called()
        self.assertIn("Слот уже удалён.", safe_edit.call_args.args[1])

        booked = dict(row, is_booked=1)
        with mock.patch.object(app, "q_one_checked", return_value=booked), \
                mock.patch.object(app, "q_exec_checked") as q_exec, \
                mock.patch.object(app, "_render_delslot_day") as render:
            app.handle_admin_callback(call("delsl1:5", 999), "delsl1:5")
        q_exec.assert_not_called()
        self.assertIn("занят — удалить нельзя", render.call_args.args[3])

    def test_deldok_db_error_and_zero_and_success(self):
        with mock.patch.object(app, "q_exec_checked", side_effect=app.DatabaseError("db")), \
                mock.patch.object(app, "alert_admin_error"), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.handle_admin_callback(call("deldok:2:2026-12-23", 999), "deldok:2:2026-12-23")
        text = safe_edit.call_args.args[1]
        self.assertIn("Не удалось удалить свободные слоты", text)
        self.assertIn("Записи клиентов не тронуты", text)
        self.assertNotIn("✅", text)

        with mock.patch.object(app, "q_exec_checked", return_value=0), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.handle_admin_callback(call("deldok:2:2026-12-23", 999), "deldok:2:2026-12-23")
        text = safe_edit.call_args.args[1]
        self.assertIn("Удалено слотов: <b>0</b>", text)
        self.assertIn("Записи клиентов не тронуты", text)

        with mock.patch.object(app, "q_exec_checked", return_value=3), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.handle_admin_callback(call("deldok:2:2026-12-23", 999), "deldok:2:2026-12-23")
        text = safe_edit.call_args.args[1]
        self.assertIn("Удалено слотов: <b>3</b>", text)

    def test_delsl_schedule_load_error_is_not_shown_as_empty(self):
        with mock.patch.object(app, "get_service", return_value={"name": "Услуга"}), \
                mock.patch.object(app, "q_all_checked", side_effect=app.DatabaseError("db")), \
                mock.patch.object(app, "alert_admin_error"), \
                mock.patch.object(app, "safe_edit") as safe_edit:
            app.handle_admin_callback(call("delsl:2", 999), "delsl:2")
        text = safe_edit.call_args.args[1]
        self.assertIn("Не удалось загрузить расписание", text)
        self.assertNotIn("Свободных слотов нет", text)


class PortfolioP4Tests(unittest.TestCase):
    def setUp(self):
        app.set_preview(999, False)
        app._portfolio_messages.pop(999, None)
        app._screens.pop(999, None)
        app._photo_screens.pop(999, None)

    def tearDown(self):
        app.set_preview(999, False)
        app._portfolio_messages.pop(999, None)
        app._screens.pop(999, None)
        app._photo_screens.pop(999, None)

    def _walk(self, count, preview=False):
        rows = [{"file_id": f"f{i}", "caption": f"c{i}"} for i in range(count)]
        groups = []
        screens = []
        seq = [100]

        def fake_send_media(chat_id, media):
            groups.append([m.media for m in media])
            result = []
            for _ in media:
                seq[0] += 1
                result.append(SimpleNamespace(message_id=seq[0]))
            return result

        def fake_send_screen(chat_id, text, reply_markup=None):
            screens.append((text, reply_markup))
            seq[0] += 1
            return SimpleNamespace(message_id=seq[0])

        with mock.patch.object(app, "_clear_active"), \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app, "_cancel_portfolio_upload"), \
                mock.patch.object(app, "get_state", return_value=None), \
                mock.patch.object(app, "is_preview", return_value=preview), \
                mock.patch.object(app, "main_menu", return_value="MAIN_MENU"), \
                mock.patch.object(app, "q_all_checked", return_value=rows), \
                mock.patch.object(app.bot, "send_media_group", side_effect=fake_send_media), \
                mock.patch.object(app.bot, "answer_callback_query"), \
                mock.patch.object(app, "send_screen", side_effect=fake_send_screen):
            app.send_portfolio_to(999, 999)
            if count:
                pages = (count + app.PORTFOLIO_CHUNK_SIZE - 1) // app.PORTFOLIO_CHUNK_SIZE
                for page in range(1, pages):
                    app.on_callback(call(f"port:{page}", 999))
        return rows, groups, screens

    def test_portfolio_counts_0_9_10_11_25(self):
        _, groups, screens = self._walk(0)
        self.assertEqual(groups, [])
        self.assertIn("пока нет фото", screens[0][0])

        expected = {
            9: [9],
            10: [9, 1],
            11: [9, 2],
            25: [9, 9, 7],
        }
        for count, group_sizes in expected.items():
            rows, groups, screens = self._walk(count)
            self.assertEqual([len(g) for g in groups], group_sizes, count)
            sent_ids = [file_id for g in groups for file_id in g]
            self.assertEqual(sent_ids, [r["file_id"] for r in rows], count)
            self.assertEqual(screens[-1][0], "📁 Работы мастера ✨")
            self.assertEqual(screens[-1][1], "MAIN_MENU")

    def test_portfolio_page_buttons_and_final_screen(self):
        _, groups, screens = self._walk(11)
        self.assertEqual([len(g) for g in groups], [9, 2])
        self.assertIn("Ещё фото", screens[0][0])
        self.assertIn("➡️ Дальше", labels(screens[0][1]))
        next_callbacks = [b.callback_data for row in screens[0][1].keyboard for b in row]
        self.assertIn("port:1", next_callbacks)
        self.assertEqual(screens[-1][0], "📁 Работы мастера ✨")

    def test_repeat_portfolio_view_cleans_previous_messages(self):
        app._portfolio_messages[999] = [70, 71]
        app._screens[999] = 55
        rows = [{"file_id": "f0", "caption": ""}]
        deleted = []
        with mock.patch.object(app, "_cancel_portfolio_upload"), \
                mock.patch.object(app, "is_preview", return_value=False), \
                mock.patch.object(app, "main_menu", return_value="MAIN_MENU"), \
                mock.patch.object(app, "q_all_checked", return_value=rows), \
                mock.patch.object(app, "q_exec"), \
                mock.patch.object(app.bot, "delete_message", side_effect=lambda chat, mid: deleted.append((chat, mid))), \
                mock.patch.object(app.bot, "send_media_group", return_value=[SimpleNamespace(message_id=80)]), \
                mock.patch.object(app, "send_screen", return_value=SimpleNamespace(message_id=81)):
            app.send_portfolio_to(999, 999)
        self.assertIn((999, 70), deleted)
        self.assertIn((999, 71), deleted)
        self.assertIn((999, 55), deleted)
        self.assertEqual(app._portfolio_messages[999], [80, 81])

    def test_preview_portfolio_has_exit_and_pagination(self):
        app.set_preview(999, True)
        _, groups, screens = self._walk(10, preview=True)
        self.assertEqual([len(g) for g in groups], [9, 1])
        first_labels = labels(screens[0][1])
        self.assertIn("➡️ Дальше", first_labels)
        self.assertIn("⬅️ Вернуться к управлению", first_labels)
        final_labels = labels(screens[-1][1])
        self.assertEqual(screens[-1][0], "📁 Работы мастера ✨")
        self.assertIn("⬅️ Вернуться к управлению", final_labels)

        with mock.patch.object(app, "_drop_tap"), \
                mock.patch.object(app, "_drop_question_prompt"), \
                mock.patch.object(app, "clear_state"), \
                mock.patch.object(app, "clear_pending_steps"), \
                mock.patch.object(app, "_clear_active") as clear_active, \
                mock.patch.object(app, "send_admin_panel") as send_admin_panel:
            app.on_preview_back_button(text_message(999, app.PREVIEW_BACK_TEXT))
        self.assertFalse(app.is_preview(999))
        clear_active.assert_called_once_with(999)
        send_admin_panel.assert_called_once_with(999)


class GenerationP5Tests(unittest.TestCase):
    class GenCursor:
        def __init__(self, existing, booked):
            self.existing = existing
            self.booked = booked
            self.executed = []
            self.inserted = []
            self._one = None
            self._all = []

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql, params=()):
            s = " ".join(sql.split())
            self.executed.append((s, params))
            if "SELECT id, name, duration, price, break_min FROM services" in s:
                self._one = {"id": 7, "name": "Услуга", "duration": 60, "price": 1000, "break_min": 0}
            elif "SELECT date, time FROM slots WHERE service_id" in s:
                self._all = list(self.existing)
            elif "s.is_booked = 1" in s:
                self._all = list(self.booked)
            elif s.startswith("DELETE") or s.startswith("UPDATE"):
                raise AssertionError("generate_slots must not modify booked slots")

        def fetchone(self):
            return self._one

        def fetchall(self):
            return self._all

        def executemany(self, sql, seq):
            rows = list(seq)
            self.executed.append((sql, rows))
            self.inserted.extend(rows)

    def setUp(self):
        self.now = datetime(2026, 12, 22, 8, 0, tzinfo=timezone(timedelta(hours=3)))

    def _run(self, existing, booked, start="09:00", end="12:00", break_min=0):
        cur = self.GenCursor(existing, booked)
        with mock.patch.object(app, "now_local", return_value=self.now):
            result = app.generate_slots(7, start, end, break_min, 1, cur=cur)
        return cur, result

    def test_generation_without_intersections_creates_all_slots(self):
        cur, (created, skipped, days_used, capped) = self._run([], [])
        self.assertEqual(created, 3)
        self.assertEqual(skipped, 0)
        self.assertEqual({r[2] for r in cur.inserted}, {"09:00", "10:00", "11:00"})
        self.assertFalse(any("DELETE" in sql or "UPDATE" in sql for sql, _ in cur.executed))

    def test_generation_skips_overlap_with_other_service_booking(self):
        day = self.now.date().isoformat()
        booked = [{"date": day, "time": "09:30", "duration": 60, "break_min": 0}]
        cur, (created, skipped, _, _) = self._run([], booked)
        self.assertEqual({r[2] for r in cur.inserted}, {"11:00"})
        self.assertEqual(created, 1)
        self.assertEqual(skipped, 2)
        self.assertFalse(any("DELETE" in sql or "UPDATE" in sql for sql, _ in cur.executed))
        self.assertEqual(cur.booked, booked)

    def test_generation_overlap_takes_break_min_into_account(self):
        day = self.now.date().isoformat()
        booked = [{"date": day, "time": "11:00", "duration": 15, "break_min": 0}]
        cur, (created, skipped, _, _) = self._run(
            [], booked, start="09:00", end="12:00", break_min=15
        )
        inserted = {r[2] for r in cur.inserted}
        self.assertIn("09:00", inserted)
        self.assertNotIn("10:15", inserted)
        self.assertEqual(created, 1)
        self.assertEqual(skipped, 1)
        self.assertFalse(any("DELETE" in sql or "UPDATE" in sql for sql, _ in cur.executed))

    def test_existing_slot_and_booked_slot_are_preserved(self):
        day = self.now.date().isoformat()
        existing = [{"date": day, "time": "09:00"}]
        booked = [{"date": day, "time": "10:00", "duration": 60, "break_min": 0}]
        cur, (created, skipped, _, _) = self._run(existing, booked)
        inserted = {r[2] for r in cur.inserted}
        self.assertNotIn("09:00", inserted)
        self.assertNotIn("10:00", inserted)
        self.assertIn("11:00", inserted)
        self.assertEqual(created, 1)
        self.assertEqual(skipped, 2)
        self.assertFalse(any("DELETE" in sql or "UPDATE" in sql for sql, _ in cur.executed))

    def test_generation_without_cur_uses_same_overlap_filter(self):
        day = self.now.date().isoformat()
        existing = []
        booked = [{"date": day, "time": "09:30", "duration": 60, "break_min": 0}]
        inserted = []

        class InsertCursor:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def executemany(self, sql, rows):
                inserted.extend(list(rows))

        class InsertConn:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def cursor(self):
                return InsertCursor()

        with mock.patch.object(app, "now_local", return_value=self.now), \
                mock.patch.object(app, "get_service", return_value={"duration": 60}), \
                mock.patch.object(app, "q_all", side_effect=[existing, booked]), \
                mock.patch.object(app, "get_conn", return_value=InsertConn()):
            result = app.generate_slots(7, "09:00", "12:00", 0, 1)
        self.assertEqual(result[0], 1)
        self.assertEqual(result[1], 2)
        self.assertEqual({r[2] for r in inserted}, {"11:00"})

    def _run_no_cur(self, existing, booked, start="09:00", end="12:00", break_min=0, duration=60):
        inserted = []

        class InsertCursor:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def executemany(self, sql, rows):
                inserted.extend(list(rows))

        class InsertConn:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def cursor(self):
                return InsertCursor()

        with mock.patch.object(app, "now_local", return_value=self.now), \
                mock.patch.object(app, "get_service", return_value={"duration": duration}), \
                mock.patch.object(app, "q_all", side_effect=[list(existing), list(booked)]), \
                mock.patch.object(app, "get_conn", return_value=InsertConn()):
            result = app.generate_slots(7, start, end, break_min, 1)
        return inserted, result

    def _run_generation(self, path, booked, existing=(), **kwargs):
        if path == "cur":
            cur, result = self._run(existing, booked, **kwargs)
            return cur.inserted, result
        return self._run_no_cur(existing, booked, **kwargs)

    def test_generation_blocks_overlap_for_str_and_date_independent_of_path(self):
        day_iso = "2026-12-22"
        day_obj = self.now.date()
        for date_value in (day_iso, day_obj):
            for path in ("cur", "no_cur"):
                with self.subTest(date_type=type(date_value).__name__, path=path):
                    booked = [{"date": date_value, "time": "09:30", "duration": 60, "break_min": 0}]
                    inserted, (created, skipped, _, _) = self._run_generation(path, booked)
                    self.assertEqual({r[2] for r in inserted}, {"11:00"})
                    self.assertEqual(created, 1)
                    self.assertEqual(skipped, 2)

    def test_generation_blocks_break_aware_overlap_for_str_and_date_independent_of_path(self):
        day_iso = "2026-12-22"
        day_obj = self.now.date()
        for date_value in (day_iso, day_obj):
            for path in ("cur", "no_cur"):
                with self.subTest(date_type=type(date_value).__name__, path=path):
                    booked = [{"date": date_value, "time": "11:00", "duration": 15, "break_min": 0}]
                    inserted, (created, skipped, _, _) = self._run_generation(
                        path, booked, start="09:00", end="12:00", break_min=15
                    )
                    self.assertEqual({r[2] for r in inserted}, {"09:00"})
                    self.assertEqual(created, 1)
                    self.assertEqual(skipped, 1)

    def test_generation_keeps_slots_when_no_overlap_for_str_and_date_independent_of_path(self):
        day_iso = "2026-12-22"
        day_obj = self.now.date()
        for date_value in (day_iso, day_obj):
            for path in ("cur", "no_cur"):
                with self.subTest(date_type=type(date_value).__name__, path=path):
                    booked = [{"date": date_value, "time": "12:00", "duration": 30, "break_min": 0}]
                    inserted, (created, skipped, _, _) = self._run_generation(path, booked)
                    self.assertEqual({r[2] for r in inserted}, {"09:00", "10:00", "11:00"})
                    self.assertEqual(created, 3)
                    self.assertEqual(skipped, 0)

    def test_existing_slot_with_date_object_is_not_reinserted(self):
        day_obj = self.now.date()
        existing = [{"date": day_obj, "time": "09:00"}]
        inserted, (created, skipped, _, _) = self._run_generation("cur", [], existing=existing)
        self.assertEqual({r[2] for r in inserted}, {"10:00", "11:00"})
        self.assertEqual(created, 2)
        self.assertEqual(skipped, 1)


class MasterReplyP7Tests(unittest.TestCase):
    def setUp(self):
        app.set_preview(999, False)
        app._reply_locks.clear()
        self.state = {"step": "reply_to_q", "data": {"q_id": 5, "client_id": 1}}
        self.msg = text_message(999, "Ответ клиенту", 70)

    def tearDown(self):
        app._reply_locks.clear()

    def test_read_error_does_not_save_or_send_and_keeps_state(self):
        with mock.patch.object(app, "get_state", return_value=self.state), \
                mock.patch.object(app, "q_one_checked", side_effect=app.DatabaseError("db down")) as read, \
                mock.patch.object(app, "q_exec") as q_exec, \
                mock.patch.object(app, "alert_admin_error"), \
                mock.patch.object(app, "clear_state") as clear_state, \
                mock.patch.object(app, "_safe_delete") as safe_delete, \
                mock.patch.object(app.bot, "send_message") as send_message, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.save_master_reply(self.msg)
        read.assert_called_once()
        q_exec.assert_not_called()
        clear_state.assert_not_called()
        safe_delete.assert_not_called()
        send_message.assert_not_called()
        self.assertIn("Не удалось загрузить вопрос", send_screen.call_args.args[1])
        self.assertEqual(self.state["step"], "reply_to_q")
        self.assertFalse(app._reply_locks[999].locked())

    def test_save_error_keeps_state_for_retry_and_releases_lock(self):
        question = {"question_text": "Вопрос?", "confirmation_message_id": None}
        with mock.patch.object(app, "get_state", return_value=self.state), \
                mock.patch.object(app, "q_one_checked", return_value=question), \
                mock.patch.object(app, "q_exec", return_value=-1) as q_exec, \
                mock.patch.object(app, "alert_admin_error"), \
                mock.patch.object(app, "clear_state") as clear_state, \
                mock.patch.object(app, "_safe_delete") as safe_delete, \
                mock.patch.object(app.bot, "send_message") as send_message, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.save_master_reply(self.msg)
        q_exec.assert_called_once()
        clear_state.assert_not_called()
        safe_delete.assert_not_called()
        send_message.assert_not_called()
        self.assertIn("Не удалось сохранить ответ", send_screen.call_args.args[1])
        self.assertEqual(self.state["step"], "reply_to_q")
        self.assertFalse(app._reply_locks[999].locked())

    def test_successful_reply_reads_then_saves_then_sends(self):
        order = []
        question = {"question_text": "<b>Вопрос &</b>", "confirmation_message_id": None}

        def fake_read(*args, **kwargs):
            order.append("read")
            return question

        def fake_exec(*args, **kwargs):
            order.append("save")
            return 1

        def fake_send(*args, **kwargs):
            order.append("send")
            return SimpleNamespace(message_id=80)

        with mock.patch.object(app, "get_state", return_value=self.state), \
                mock.patch.object(app, "q_one_checked", side_effect=fake_read) as read, \
                mock.patch.object(app, "q_exec", side_effect=fake_exec) as q_exec, \
                mock.patch.object(app, "clear_state", side_effect=lambda uid: order.append("clear")) as clear_state, \
                mock.patch.object(app, "_safe_delete", side_effect=lambda *a: order.append("delete")) as safe_delete, \
                mock.patch.object(app.bot, "send_message", side_effect=fake_send) as send_message, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.save_master_reply(self.msg)
        read.assert_called_once()
        q_exec.assert_called_once()
        self.assertIn("UPDATE questions SET answer_text", q_exec.call_args.args[0])
        self.assertEqual(q_exec.call_args.args[1], ("Ответ клиенту", 5))
        send_message.assert_called_once()
        self.assertEqual(send_message.call_args.args[0], 1)
        outbound = send_message.call_args.args[1]
        self.assertIn("Ответ от мастера", outbound)
        self.assertIn("&lt;b&gt;Вопрос &amp;&lt;/b&gt;", outbound)
        self.assertIn("Ответ клиенту", outbound)
        self.assertIn("✅ Ответ сохранён! Он отправлен клиенту.", send_screen.call_args.args[1])
        self.assertEqual(order[:2], ["read", "save"])
        self.assertLess(order.index("save"), order.index("delete"))
        self.assertLess(order.index("clear"), order.index("send"))
        clear_state.assert_called_once_with(999)
        safe_delete.assert_called_once_with(999, 70)
        self.assertFalse(app._reply_locks[999].locked())

    def test_concurrent_calls_do_not_double_save_or_send(self):
        entered = threading.Event()
        release = threading.Event()
        saved = []
        sent = []
        errors = []

        def fake_read(*args, **kwargs):
            entered.set()
            release.wait(2)
            return {"question_text": "Вопрос?", "confirmation_message_id": None}

        def fake_exec(sql, params=()):
            saved.append((sql, params))
            return 1

        def fake_send(*args, **kwargs):
            sent.append(args)
            return SimpleNamespace(message_id=80)

        def worker():
            try:
                app.save_master_reply(self.msg)
            except Exception as exc:
                errors.append(exc)

        with mock.patch.object(app, "get_state", return_value=self.state), \
                mock.patch.object(app, "q_one_checked", side_effect=fake_read), \
                mock.patch.object(app, "q_exec", side_effect=fake_exec), \
                mock.patch.object(app, "clear_state"), \
                mock.patch.object(app, "_safe_delete"), \
                mock.patch.object(app.bot, "send_message", side_effect=fake_send), \
                mock.patch.object(app, "send_screen") as send_screen:
            first = threading.Thread(target=worker)
            first.start()
            self.assertTrue(entered.wait(2))
            second = threading.Thread(target=worker)
            second.start()
            second.join(2)
            self.assertFalse(second.is_alive())
            release.set()
            first.join(2)
            self.assertFalse(first.is_alive())
        self.assertFalse(errors)
        self.assertEqual(len(saved), 1)
        self.assertEqual(len(sent), 1)
        self.assertFalse(app._reply_locks[999].locked())


class StrictSlotP3Tests(unittest.TestCase):
    def setUp(self):
        app.set_preview(999, False)

    def test_slot_read_error_in_slot_callback_shows_error_without_action(self):
        with mock.patch.object(app, "get_slot", side_effect=app.DatabaseError("db down")), \
                mock.patch.object(app, "alert_admin_error"), \
                mock.patch.object(app, "safe_edit") as safe_edit, \
                mock.patch.object(app, "ask_phone") as ask_phone:
            app.start_confirm(call("slot:5", 1), 5)
        ask_phone.assert_not_called()
        self.assertIn("Не удалось загрузить данные о времени", safe_edit.call_args.args[1])

    def test_slot_read_error_in_await_name_keeps_state(self):
        state = {"step": "await_name", "data": {"slot_id": 5}}
        msg = text_message(1, "Имя")
        with mock.patch.object(app, "get_state", return_value=state), \
                mock.patch.object(app, "get_slot", side_effect=app.DatabaseError("db down")), \
                mock.patch.object(app, "alert_admin_error"), \
                mock.patch.object(app, "save_client") as save_client, \
                mock.patch.object(app, "clear_state") as clear_state, \
                mock.patch.object(app, "send_screen") as send_screen:
            app.on_text(msg)
        save_client.assert_not_called()
        clear_state.assert_not_called()
        self.assertIn("Не удалось загрузить данные о времени", send_screen.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
