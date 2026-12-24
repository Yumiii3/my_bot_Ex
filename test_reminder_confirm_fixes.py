import copy
import threading
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

from test_update import app, call
from test_fixes import FakeConn


def visit_text(dt):
    return dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M")


class ReminderFakeDB:
    def __init__(self, slot=None, reminders=None, fail_select=False, fail_insert_at=None):
        self.slot = dict(slot) if slot else {"is_booked": 1, "client_id": 42}
        self.reminders = copy.deepcopy(list(reminders or []))
        self.fail_select = fail_select
        self.fail_insert_at = fail_insert_at
        self.insert_attempts = 0
        self.commits = 0
        self.rollbacks = 0
        self.next_id = max([r["id"] for r in self.reminders] + [0]) + 1
        self.executed = []

    def get_conn(self):
        return ReminderConn(self)


class ReminderConn:
    def __init__(self, db):
        self.db = db
        self.tx_reminders = copy.deepcopy(db.reminders)
        self._tx_started = False

    def __enter__(self):
        self._tx_started = True
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.db.reminders = self.tx_reminders
            self.db.commits += 1
        else:
            self.db.rollbacks += 1
        return False

    def cursor(self, cursor_factory=None):
        return ReminderCursor(self)


class ReminderCursor:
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
        self.conn.db.executed.append((s, params))
        self._one = None
        self.rowcount = 0
        db = self.conn.db
        if "SELECT is_booked, client_id FROM slots" in s:
            if db.fail_select:
                raise RuntimeError("select failed")
            self._one = dict(db.slot)
        elif "SELECT 1 FROM reminders WHERE slot_id" in s:
            if db.fail_select:
                raise RuntimeError("select failed")
            slot_id, kind = params
            found = any(r["slot_id"] == slot_id and r["kind"] == kind and r["is_sent"] == 0
                        for r in self.conn.tx_reminders)
            self._one = {"?column?": 1} if found else None
        elif s.startswith("UPDATE reminders SET is_sent = 1 WHERE slot_id"):
            slot_id, kind = params
            changed = 0
            for r in self.conn.tx_reminders:
                if r["slot_id"] == slot_id and r["kind"] == kind and r["is_sent"] == 0:
                    r["is_sent"] = 1
                    changed += 1
            self.rowcount = changed
        elif s.startswith("INSERT INTO reminders"):
            db.insert_attempts += 1
            if db.fail_insert_at is not None and db.insert_attempts == db.fail_insert_at:
                raise RuntimeError("insert failed")
            user_id, text, remind_time, slot_id, kind = params
            self.conn.tx_reminders.append({
                "id": db.next_id, "user_id": user_id, "text": text,
                "remind_time": remind_time, "slot_id": slot_id,
                "kind": kind, "is_sent": 0,
            })
            db.next_id += 1
            self.rowcount = 1
        else:
            raise AssertionError("Unexpected SQL: " + s)

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


class ReminderScheduleFixTests(unittest.TestCase):
    NOW = datetime(2026, 12, 23, 12, 0, tzinfo=ZoneInfo("Europe/Moscow"))

    def setUp(self):
        app.set_preview(999, False)
        app._set_active_timezone("Europe/Moscow")

    def tearDown(self):
        app._set_active_timezone("Europe/Moscow")

    def _run(self, visit_dt, db=None, now=None):
        db = db or ReminderFakeDB()
        date_iso, time_hm = visit_text(visit_dt)
        with mock.patch.object(app, "now_local", return_value=now or self.NOW), \
                mock.patch.object(app, "get_conn", db.get_conn), \
                mock.patch.object(app, "alert_admin_error") as alert:
            status = app.schedule_slot_reminders(5, 42, "Услуга", date_iso, time_hm)
        return status, db, alert

    def test_far_visit_creates_both_reminders(self):
        status, db, alert = self._run(datetime(2026, 12, 25, 10, 0, tzinfo=ZoneInfo("Europe/Moscow")))
        self.assertEqual(status, "ok")
        self.assertEqual(sorted(r["kind"] for r in db.reminders), ["confirm", "nudge"])
        self.assertEqual({r["kind"]: r["remind_time"] for r in db.reminders},
                         {"confirm": "2026-12-24 10:00", "nudge": "2026-12-25 07:00"})
        alert.assert_not_called()

    def test_visit_within_24h_creates_only_nudge(self):
        status, db, alert = self._run(datetime(2026, 12, 23, 20, 0, tzinfo=ZoneInfo("Europe/Moscow")))
        self.assertEqual(status, "ok")
        self.assertEqual([r["kind"] for r in db.reminders], ["nudge"])
        self.assertEqual(db.reminders[0]["remind_time"], "2026-12-23 17:00")
        alert.assert_not_called()

    def test_visit_within_3h_returns_none_due(self):
        status, db, alert = self._run(datetime(2026, 12, 23, 14, 0, tzinfo=ZoneInfo("Europe/Moscow")))
        self.assertEqual(status, "none_due")
        self.assertEqual(db.reminders, [])
        alert.assert_not_called()

    def test_one_existing_pending_is_not_duplicated(self):
        existing = {"id": 1, "user_id": 42, "text": "old", "remind_time": "2026-12-24 10:00",
                    "slot_id": 5, "kind": "confirm", "is_sent": 0}
        status, db, _ = self._run(
            datetime(2026, 12, 25, 10, 0, tzinfo=ZoneInfo("Europe/Moscow")),
            db=ReminderFakeDB(reminders=[existing]),
        )
        self.assertEqual(status, "ok")
        self.assertEqual(len([r for r in db.reminders if r["kind"] == "confirm"]), 1)
        self.assertEqual(len([r for r in db.reminders if r["kind"] == "nudge"]), 1)

    def test_both_existing_pending_returns_ok_without_insert(self):
        reminders = [
            {"id": 1, "user_id": 42, "text": "a", "remind_time": "2026-12-24 10:00",
             "slot_id": 5, "kind": "confirm", "is_sent": 0},
            {"id": 2, "user_id": 42, "text": "b", "remind_time": "2026-12-25 07:00",
             "slot_id": 5, "kind": "nudge", "is_sent": 0},
        ]
        db = ReminderFakeDB(reminders=reminders)
        status, db, _ = self._run(datetime(2026, 12, 25, 10, 0, tzinfo=ZoneInfo("Europe/Moscow")), db=db)
        self.assertEqual(status, "ok")
        self.assertEqual(len(db.reminders), 2)
        self.assertFalse(any("INSERT INTO reminders" in sql for sql, _ in db.executed))

    def test_inactive_free_or_other_client(self):
        for slot in ({"is_booked": 0, "client_id": None}, {"is_booked": 1, "client_id": 77}):
            with self.subTest(slot=slot):
                status, db, _ = self._run(
                    datetime(2026, 12, 25, 10, 0, tzinfo=ZoneInfo("Europe/Moscow")),
                    db=ReminderFakeDB(slot=slot),
                )
                self.assertEqual(status, "inactive")
                self.assertEqual(db.reminders, [])

    def test_select_error_returns_error_and_alerts(self):
        status, db, alert = self._run(
            datetime(2026, 12, 25, 10, 0, tzinfo=ZoneInfo("Europe/Moscow")),
            db=ReminderFakeDB(fail_select=True),
        )
        self.assertEqual(status, "error")
        self.assertEqual(db.reminders, [])
        alert.assert_called_once()

    def test_insert_error_rolls_back_partial_set(self):
        status, db, alert = self._run(
            datetime(2026, 12, 25, 10, 0, tzinfo=ZoneInfo("Europe/Moscow")),
            db=ReminderFakeDB(fail_insert_at=2),
        )
        self.assertEqual(status, "error")
        self.assertEqual(db.reminders, [])
        self.assertGreaterEqual(db.rollbacks, 1)
        self.assertEqual(db.insert_attempts, 2)
        alert.assert_called_once()

    def test_repeated_schedule_has_no_duplicates(self):
        db = ReminderFakeDB()
        dt = datetime(2026, 12, 25, 10, 0, tzinfo=ZoneInfo("Europe/Moscow"))
        self.assertEqual(self._run(dt, db=db)[0], "ok")
        self.assertEqual(self._run(dt, db=db)[0], "ok")
        self.assertEqual(sorted(r["kind"] for r in db.reminders), ["confirm", "nudge"])
        self.assertEqual(len(db.reminders), 2)

    def test_past_pending_reminders_are_cancelled(self):
        reminders = [
            {"id": 1, "user_id": 42, "text": "a", "remind_time": "2026-12-22 10:00",
             "slot_id": 5, "kind": "confirm", "is_sent": 0},
            {"id": 2, "user_id": 42, "text": "b", "remind_time": "2026-12-23 09:00",
             "slot_id": 5, "kind": "nudge", "is_sent": 0},
        ]
        status, db, _ = self._run(
            datetime(2026, 12, 23, 14, 0, tzinfo=ZoneInfo("Europe/Moscow")),
            db=ReminderFakeDB(reminders=reminders),
        )
        self.assertEqual(status, "none_due")
        self.assertTrue(all(r["is_sent"] == 1 for r in db.reminders))

        mixed = [
            {"id": 1, "user_id": 42, "text": "a", "remind_time": "2026-12-22 10:00",
             "slot_id": 5, "kind": "confirm", "is_sent": 0},
        ]
        status2, db2, _ = self._run(
            datetime(2026, 12, 23, 20, 0, tzinfo=ZoneInfo("Europe/Moscow")),
            db=ReminderFakeDB(reminders=mixed),
        )
        self.assertEqual(status2, "ok")
        self.assertEqual(db2.reminders[0]["is_sent"], 1)
        self.assertEqual([r["kind"] for r in db2.reminders if r["kind"] == "nudge"], ["nudge"])
        self.assertEqual(len(db2.reminders), 2)

    def test_midnight_transition(self):
        now = datetime(2026, 12, 23, 23, 0, tzinfo=ZoneInfo("Europe/Moscow"))
        status, db, _ = self._run(
            datetime(2026, 12, 25, 0, 30, tzinfo=ZoneInfo("Europe/Moscow")),
            now=now,
        )
        self.assertEqual(status, "ok")
        self.assertEqual({r["kind"]: r["remind_time"] for r in db.reminders},
                         {"confirm": "2026-12-24 00:30", "nudge": "2026-12-24 21:30"})

    def test_salon_timezone_used_for_remind_time(self):
        app._set_active_timezone("Asia/Yekaterinburg")
        now = datetime(2026, 12, 23, 12, 0, tzinfo=ZoneInfo("Asia/Yekaterinburg"))
        status, db, _ = self._run(
            datetime(2026, 12, 25, 10, 0, tzinfo=ZoneInfo("Asia/Yekaterinburg")),
            now=now,
        )
        self.assertEqual(status, "ok")
        self.assertEqual({r["kind"]: r["remind_time"] for r in db.reminders},
                         {"confirm": "2026-12-24 10:00", "nudge": "2026-12-25 07:00"})

    def test_threshold_boundaries(self):
        tz = ZoneInfo("Europe/Moscow")
        cases = [
            (datetime(2026, 12, 24, 12, 0, tzinfo=tz), "ok", ["nudge"]),
            (datetime(2026, 12, 24, 12, 1, tzinfo=tz), "ok", ["confirm", "nudge"]),
            (datetime(2026, 12, 24, 11, 59, tzinfo=tz), "ok", ["nudge"]),
            (datetime(2026, 12, 23, 15, 0, tzinfo=tz), "none_due", []),
            (datetime(2026, 12, 23, 15, 1, tzinfo=tz), "ok", ["nudge"]),
            (datetime(2026, 12, 23, 14, 59, tzinfo=tz), "none_due", []),
        ]
        for visit, expected_status, expected_kinds in cases:
            with self.subTest(visit=visit.isoformat()):
                status, db, _ = self._run(visit)
                self.assertEqual(status, expected_status)
                self.assertEqual(sorted(r["kind"] for r in db.reminders), expected_kinds)


class DoBookStatusFixTests(unittest.TestCase):
    def setUp(self):
        self.slot = {
            "id": 5, "service_id": 1, "date": "2099-01-01", "time": "10:00",
            "is_booked": 0, "client_id": None, "client_name": None,
            "service_name": "Услуга", "price": 1000, "duration": 60,
        }

    def tearDown(self):
        app.set_preview(999, False)
        app.clear_state(1)

    def _do_book(self, status="ok", side_effect=None, book_result="created",
                 recheck_slot=None, alert_side_effect=None):
        c = call("conf:5", 1)
        c.from_user.username = "anna"
        slot_initial = dict(self.slot)
        slot_recheck = (
            dict(self.slot, is_booked=1, client_id=1)
            if recheck_slot is None else recheck_slot
        )
        schedule_patch = {"side_effect": side_effect} if side_effect is not None else {"return_value": status}
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(app, "is_preview", return_value=False))
            stack.enter_context(mock.patch.object(app, "is_admin", return_value=False))
            stack.enter_context(mock.patch.object(app, "is_client_blacklisted", return_value=False))
            stack.enter_context(mock.patch.object(app, "get_state", return_value=None))
            stack.enter_context(mock.patch.object(app, "get_client_name", return_value="Анна"))
            get_slot = stack.enter_context(mock.patch.object(
                app, "get_slot", side_effect=[slot_initial, slot_recheck]
            ))
            book_slot = stack.enter_context(mock.patch.object(app, "book_slot", return_value=book_result))
            safe_edit = stack.enter_context(mock.patch.object(app, "safe_edit"))
            stack.enter_context(mock.patch.object(app, "_delete_user_inputs"))
            stack.enter_context(mock.patch.object(app, "render_success_banner", return_value=None))
            stack.enter_context(mock.patch.object(app.bot, "send_chat_action"))
            schedule = stack.enter_context(mock.patch.object(app, "schedule_slot_reminders", **schedule_patch))
            alert = stack.enter_context(mock.patch.object(app, "alert_admin_error", side_effect=alert_side_effect))
            notify = stack.enter_context(mock.patch.object(app, "notify_admin"))
            stack.enter_context(mock.patch.object(app, "get_client", return_value=None))
            app.do_book(c, 5)
        return safe_edit, book_slot, schedule, alert, notify, get_slot

    def test_ok_text_promises_reminder(self):
        safe_edit, book_slot, schedule, alert, _, _ = self._do_book("ok")
        book_slot.assert_called_once()
        schedule.assert_called_once()
        self.assertIn("Накануне пришлем напоминание.", safe_edit.call_args.args[1])
        alert.assert_not_called()

    def test_none_due_text_does_not_promise_reminder(self):
        safe_edit, _, _, _, _, _ = self._do_book("none_due")
        text = safe_edit.call_args.args[1]
        self.assertIn("Запись успешно оформлена", text)
        self.assertNotIn("Накануне пришлем напоминание.", text)
        self.assertIn("осталось мало времени", text)

    def test_inactive_recheck_inactive_aborts_success(self):
        inactive = dict(self.slot, is_booked=0, client_id=None)
        safe_edit, _, _, _, _, get_slot = self._do_book("inactive", recheck_slot=inactive)
        self.assertEqual(get_slot.call_count, 2)
        text = safe_edit.call_args.args[1]
        self.assertIn("уже неактивна", text)
        self.assertNotIn("Запись успешно оформлена", text)
        self.assertNotIn("Накануне пришлем напоминание", text)

    def test_inactive_but_still_active_does_not_promise(self):
        safe_edit, _, _, _, _, _ = self._do_book("inactive")
        text = safe_edit.call_args.args[1]
        self.assertIn("Запись успешно оформлена", text)
        self.assertNotIn("Накануне пришлем напоминание.", text)
        self.assertIn("Автоматическое напоминание сейчас не настроено", text)

    def test_error_booking_kept_and_no_promise(self):
        safe_edit, book_slot, schedule, alert, _, _ = self._do_book("error")
        book_slot.assert_called_once()
        schedule.assert_called_once()
        text = safe_edit.call_args.args[1]
        self.assertIn("Запись успешно оформлена", text)
        self.assertNotIn("Накануне пришлем напоминание", text)
        self.assertIn("Напоминания сейчас не настроены", text)
        alert.assert_not_called()

    def test_schedule_exception_treated_as_error(self):
        safe_edit, book_slot, schedule, alert, _, _ = self._do_book(
            side_effect=RuntimeError("schedule crash")
        )
        book_slot.assert_called_once()
        schedule.assert_called_once()
        text = safe_edit.call_args.args[1]
        self.assertNotIn("Накануне пришлем напоминание", text)
        self.assertIn("Напоминания сейчас не настроены", text)
        alert.assert_called_once()

    def test_error_alert_failure_does_not_break_booking(self):
        safe_edit, book_slot, schedule, alert, _, _ = self._do_book(
            side_effect=RuntimeError("schedule crash"),
            alert_side_effect=RuntimeError("telegram down"),
        )
        book_slot.assert_called_once()
        self.assertIn("Запись успешно оформлена", safe_edit.call_args.args[1])
        self.assertNotIn("Накануне пришлем напоминание", safe_edit.call_args.args[1])
        alert.assert_called_once()

    def test_repeated_already_booked_does_not_create_new_booking_or_promise(self):
        safe_edit, book_slot, schedule, _, notify, _ = self._do_book(
            "none_due", book_result="already"
        )
        book_slot.assert_called_once()
        schedule.assert_called_once()
        notify.assert_not_called()
        text = safe_edit.call_args.args[1]
        self.assertIn("Запись успешно оформлена", text)
        self.assertNotIn("Накануне пришлем напоминание.", text)
        self.assertIn("осталось мало времени", text)


class SlotFakeDB:
    def __init__(self, slots):
        self.slots = {k: dict(v) for k, v in slots.items()}
        self.lock = threading.Lock()
        self.executed = []
        self.select_count = 0
        self.fail_select_at = None
        self.fail_update = False
        self.force_zero_update = False
        self.reminders = []

    def get_conn(self):
        return SlotConn(self)


class SlotConn:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def cursor(self, cursor_factory=None):
        return SlotCursor(self.db)


class SlotCursor:
    def __init__(self, db):
        self.db = db
        self._one = None
        self._all = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        self.db.executed.append((s, params))
        self._one = None
        self.rowcount = 0
        if "SELECT s.id, s.service_id, s.date, s.time, s.is_booked, s.client_id, s.client_name" in s:
            with self.db.lock:
                self.db.select_count += 1
                if self.db.fail_select_at == self.db.select_count:
                    raise RuntimeError("select failed")
                row = self.db.slots.get(params[0])
                self._one = dict(row) if row else None
        elif s.startswith("UPDATE slots SET client_confirmed = 1"):
            with self.db.lock:
                if self.db.fail_update:
                    raise RuntimeError("update failed")
                slot_id, user_id = params
                row = self.db.slots.get(slot_id)
                if self.db.force_zero_update:
                    self.rowcount = 0
                elif (row and row.get("is_booked") == 1 and row.get("client_id") == user_id
                        and int(row.get("client_confirmed") or 0) == 0):
                    row["client_confirmed"] = 1
                    self.rowcount = 1
                else:
                    self.rowcount = 0
        else:
            raise AssertionError("Unexpected SQL: " + s)

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


class ConfirmVisitFixTests(unittest.TestCase):
    def setUp(self):
        self.slot = {
            "id": 5, "service_id": 1, "date": "2099-01-01", "time": "10:00",
            "is_booked": 1, "client_id": 42, "client_name": "Анна",
            "client_confirmed": 0, "service_name": "Услуга", "price": 1000, "duration": 60,
        }

    def tearDown(self):
        app.set_preview(999, False)

    def _run(self, db, user_id=42):
        with mock.patch.object(app, "get_conn", db.get_conn), \
                mock.patch.object(app, "_call_screen") as screen, \
                mock.patch.object(app, "notify_admin") as notify, \
                mock.patch.object(app, "alert_admin_error") as alert:
            app.confirm_visit(call("cf:5", user_id), 5)
        return screen, notify, alert

    def test_first_confirmation_sets_flag_and_notifies_once(self):
        db = SlotFakeDB({5: self.slot})
        screen, notify, alert = self._run(db)
        self.assertEqual(db.slots[5]["client_confirmed"], 1)
        updates = [(s, p) for s, p in db.executed if s.startswith("UPDATE slots SET client_confirmed = 1")]
        self.assertEqual(len(updates), 1)
        self.assertIn("is_booked = 1", updates[0][0])
        self.assertIn("client_id = %s", updates[0][0])
        self.assertIn("client_confirmed = 0", updates[0][0])
        self.assertEqual(updates[0][1], (5, 42))
        self.assertIn("Спасибо, ждём вас", screen.call_args.args[1])
        self.assertEqual(notify.call_count, 1)
        alert.assert_not_called()

    def test_repeat_confirmation_shows_already_without_notify(self):
        db = SlotFakeDB({5: dict(self.slot, client_confirmed=1)})
        screen, notify, alert = self._run(db)
        self.assertEqual(db.slots[5]["client_confirmed"], 1)
        self.assertIn("уже подтверждена", screen.call_args.args[1])
        notify.assert_not_called()
        alert.assert_not_called()

    def test_first_click_with_sent_reminder_still_confirms(self):
        db = SlotFakeDB({5: self.slot})
        db.reminders.append({"slot_id": 5, "kind": "confirm", "is_sent": 1})
        screen, notify, alert = self._run(db)
        self.assertEqual(db.slots[5]["client_confirmed"], 1)
        self.assertIn("Спасибо, ждём вас", screen.call_args.args[1])
        self.assertEqual(notify.call_count, 1)
        self.assertEqual(db.reminders[0]["is_sent"], 1)
        alert.assert_not_called()

    def test_no_reminders_but_active_still_confirms(self):
        db = SlotFakeDB({5: self.slot})
        screen, notify, _ = self._run(db)
        self.assertEqual(db.slots[5]["client_confirmed"], 1)
        self.assertIn("Спасибо, ждём вас", screen.call_args.args[1])
        self.assertEqual(notify.call_count, 1)

    def test_cancelled_other_client_missing_rejected_without_update(self):
        for row, user_id, expected in (
            (dict(self.slot, is_booked=0, client_id=None), 42, "не найдена или уже отменена"),
            (self.slot, 77, "не найдена или уже отменена"),
            (None, 42, "не найдена или уже отменена"),
        ):
            with self.subTest(row=row, user_id=user_id):
                slots = {5: row} if row is not None else {}
                db = SlotFakeDB(slots)
                screen, notify, _ = self._run(db, user_id)
                self.assertIn(expected, screen.call_args.args[1])
                self.assertFalse(any(s.startswith("UPDATE slots") for s, _ in db.executed))
                notify.assert_not_called()

    def test_update_error_no_success_and_alert(self):
        db = SlotFakeDB({5: self.slot})
        db.fail_update = True
        screen, notify, alert = self._run(db)
        self.assertEqual(db.slots[5]["client_confirmed"], 0)
        self.assertNotIn("Спасибо, ждём вас", screen.call_args.args[1])
        self.assertIn("Не удалось подтвердить", screen.call_args.args[1])
        notify.assert_not_called()
        alert.assert_called_once()

    def test_read_error_after_zero_update_no_success(self):
        db = SlotFakeDB({5: self.slot})
        # Initial load is SELECT #1; UPDATE returns 0; the strict post-read
        # is SELECT #2 and must fail.
        db.force_zero_update = True
        db.fail_select_at = 2
        screen, notify, alert = self._run(db)
        self.assertNotIn("Спасибо, ждём вас", screen.call_args.args[1])
        self.assertIn("Не удалось подтвердить", screen.call_args.args[1])
        notify.assert_not_called()
        alert.assert_called_once()

    def test_parallel_clicks_only_one_update_and_one_notify(self):
        db = SlotFakeDB({5: self.slot})
        barrier = threading.Barrier(2)
        screens = []

        def worker():
            barrier.wait(5)
            screens.append(self._run(db))

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start(); t2.start(); t1.join(10); t2.join(10)
        self.assertFalse(t1.is_alive() or t2.is_alive())
        updates = [(s, p) for s, p in db.executed if s.startswith("UPDATE slots SET client_confirmed = 1")]
        self.assertEqual(len(updates), 2)
        self.assertEqual(db.slots[5]["client_confirmed"], 1)
        notify_calls = sum(res[1].call_count for res in screens)
        self.assertEqual(notify_calls, 1)
        texts = [res[0].call_args.args[1] for res in screens]
        self.assertTrue(any("Спасибо, ждём вас" in t for t in texts))
        self.assertTrue(any("уже подтверждена" in t for t in texts))


class InitDbClientConfirmedTests(unittest.TestCase):
    def test_init_db_contains_client_confirmed_migration(self):
        def handler(sql, params, cur, conn):
            if "SELECT COUNT(*) FROM reminders" in " ".join(sql.split()):
                cur._one = (0,)
        conn = FakeConn(handler)
        with mock.patch.object(app, "get_conn", return_value=conn):
            app.init_db()
        sqls = [" ".join(sql.split()) for sql, _ in conn.executed]
        self.assertTrue(any("client_confirmed INTEGER NOT NULL DEFAULT 0" in s for s in sqls))
        self.assertTrue(any("ALTER TABLE slots ADD COLUMN IF NOT EXISTS client_confirmed" in s for s in sqls))

    def test_init_db_fails_when_client_confirmed_migration_fails(self):
        def handler(sql, params, cur, conn):
            s = " ".join(sql.split())
            if "ALTER TABLE slots ADD COLUMN IF NOT EXISTS client_confirmed" in s:
                raise RuntimeError("cannot add client_confirmed")
            if "SELECT COUNT(*) FROM reminders" in s:
                cur._one = (0,)
        conn = FakeConn(handler)
        with mock.patch.object(app, "get_conn", return_value=conn), \
                mock.patch.object(app, "alert_admin_error") as alert:
            with self.assertRaises(RuntimeError):
                app.init_db()
        alert.assert_called_once()


if __name__ == "__main__":
    unittest.main()
