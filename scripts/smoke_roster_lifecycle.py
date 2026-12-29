"""Offline personal capture, historical lock and rostered-hours regressions."""
from __future__ import annotations

import gc
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
TEMP = tempfile.TemporaryDirectory(prefix="roster-lifecycle-")
os.environ.update(DATA_DIR=TEMP.name, DB_PATH=str(Path(TEMP.name) / "test.sqlite3"), TZ="Pacific/Auckland")

from app import database as db, deputy_web as web
from app.main import build_timesheet_summary, combine_adjacent_shifts, decorate_shift

NOW = datetime.fromisoformat("2026-12-14T09:00:00+13:00")
DAY = "2026-12-17"


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


def shift(uid, role, start, end, day=17, location=121, **fields):
    return dict(id=uid, area=uid, areaName=role, location=location, employee=17,
                start=f"2026-12-{day}T{start}:00+13:00", end=f"2026-12-{day}T{end}:00+13:00",
                isPublished=True, isOpen=False, **fields)


OLD = shift(42570, "CCU1", "15:00", "21:00")
PAIR = [shift(43799, "684", "14:45", "15:15"), shift(42568, "SVT", "15:15", "21:30")]
WINDOW = dict(start_date="2026-12-14", end_date="2026-12-20", status="complete",
              employee_id=17, pagination_complete=True, records_returned=2)


def save(minute, rows, windows=(), shared=(), employee=17):
    return db.save_deputy_web_schedule({
        "captured_at": (NOW + timedelta(minutes=minute)).isoformat(),
        "authenticated_employee_id": employee, "extracted_shifts": rows,
        "own_roster_coverage": list(windows), "extracted_schedule_shifts": list(shared),
    }, owner_user_id=1)


def status():
    with db.get_connection() as conn:
        return tuple(conn.execute("""SELECT status, missing_capture_count FROM deputy_personal_assignment_evidence
                                     WHERE source_shift_id='42570'""").fetchone())


@patch.object(db, "datetime", Clock)
class Lifecycle(unittest.TestCase):
    def setUp(self):
        os.environ["DB_PATH"] = str(Path(TEMP.name) / (self._testMethodName + ".sqlite3"))
        db.get_settings.cache_clear()
        self.addCleanup(gc.collect)
        db.init_db()
        with db.get_connection() as conn:
            conn.execute("""INSERT INTO app_users(id, deputy_email, display_name, pin_hash, deputy_web_url,
                          is_active, created_at, updated_at) VALUES(1,'a@example.test','A','x','',1,'','')""")
            conn.execute("""INSERT INTO crew_people(deputy_employee_id,canonical_display_name,app_user_id,
                          is_active,created_at,updated_at) VALUES(17,'A',1,1,'','')""")

    def test_window(self):
        start, end = NOW.replace(hour=0), NOW.replace(day=20, hour=23, minute=59, second=59)
        body = dict(success=True, data=PAIR)
        def complete(pages, **query):
            params = dict(employee="17", published="TRUE", start=start.isoformat(), end=end.isoformat())
            params.update(query)
            return web._verified_personal_window(params, pages, "17", start.tzinfo)
        self.assertTrue(complete([body]))
        for bad in (dict(data=[]), dict(success=False), dict(nextCursor="next"),
                    dict(data=[{**OLD, "employee": 18}]), dict(data=[{}]), dict(hasMore=True),
                    dict(metadata={"total": 3}), dict(metadata={"nextCursor": "later"})):
            self.assertFalse(complete([{**body, **bad}]))
        for query in (dict(employee="18"), dict(cursor="later"), dict(area="1"),
                      dict(published="FALSE"), dict(start=NOW.isoformat())):
            self.assertFalse(complete([body], **query))
        self.assertTrue(complete([{**body, "nextCursor": "second"}, dict(success=True, data=[OLD])]))
        self.assertTrue(web._extract_management_shifts({"data": [{**OLD, "isCancelled": True}]})[0]["isCancelled"])

    def test_empty_and_wrong_scope(self):
        save(0, [OLD])
        for i, (rows, changes, employee) in enumerate([
            ([], {"records_returned": 0}, 17), ([], {}, 17), (PAIR, {"status": "failed"}, 17),
            (PAIR, {"status": "partial"}, 17), (PAIR, {"pagination_complete": False}, 17),
            (PAIR, {"employee_id": 18}, 17), (PAIR, {}, 18), (PAIR, {}, None),
            ([{**OLD, "id": 23, "employee": 18}], {"records_returned": 1}, 17),
        ], 1):
            save(i, rows, [{**WINDOW, **changes}], employee=employee)
            self.assertEqual(status(), ("confirmed", 0), i)

    def test_merge(self):
        other = {**OLD, "employee": 18, "employeeName": "B", "note": "OB", "areaName": "DIR"}
        save(1, [OLD], shared=[other])
        self.assertEqual([r["deputy_employee_id"] for r in db.fetch_personal_assignment_evidence_for_date(DAY)], [17])
        row, = db.fetch_shifts_for_date(DAY, 1)
        self.assertFalse(row["description"])
        self.assertIn("CCU1", row["title"])
        save(2, [{**OLD, "isCancelled": True}], shared=[{**other, "employee": 17}])
        self.assertEqual(status()[0], "cancelled")

    def test_shared_baseline_and_cancellation(self):
        from app.notifications import _group_deputy_notification_workdays

        initial = {**OLD, "employeeName": "A", "note": "OB"}
        save(0, [], shared=[initial])
        item, = _group_deputy_notification_workdays([dict(r) for r in db.fetch_shifts_for_date(DAY, 1)], 1)
        self.assertFalse(item["first_seen_at"])
        self.assertEqual(item["notification_transport"], "OB")
        save(1, [], shared=[{**initial, "isCancelled": True}])
        self.assertTrue(db.fetch_shifts_for_date(DAY, 1)[0]["deleted_from_source"])

    def test_shared_replay(self):
        latest = {**OLD, "employeeName": "A", "note": "OB"}
        save(2, [], shared=[latest])
        save(1, [], shared=[{**latest, "note": ""}])
        self.assertEqual(db.fetch_deputy_schedule_for_date(DAY)[0]["note"], "OB")

    def test_current_week_spans_completed_work(self):
        completed = shift(42557, "Travel then Overnighter", "12:00", "17:00", 15, 105, note="Rav91")
        save(0, [OLD, completed])
        db.lock_completed_events(now=NOW.replace(day=16))
        for minute in (2881, 2882):
            save(minute, [completed, *PAIR], [{**WINDOW, "records_returned": 3}])
        self.assertEqual(status(), ("cancelled", 2))
        row, = db.fetch_personal_assignment_evidence_for_date("2026-12-15")
        self.assertEqual(row["status"], "historical_locked")
        self.assertEqual(row["last_seen_at"], NOW.isoformat())

    def test_sequence(self):
        save(0, [OLD])
        two = [WINDOW, {**WINDOW, "start_date": DAY}]
        save(2, PAIR, two)
        with db.get_connection() as conn:
            flags = conn.execute("SELECT known_shift_ids_checked FROM deputy_personal_capture_coverage").fetchall()
            self.assertEqual([r[0] for r in flags], [1, 1])
        save(2, PAIR, two)
        save(1, PAIR, [WINDOW])
        self.assertEqual(status(), ("possibly_missing", 1))
        save(3, [OLD])
        self.assertEqual(status(), ("confirmed", 0))
        save(4, PAIR, [WINDOW])
        save(5, PAIR, [WINDOW])
        self.assertEqual(status(), ("cancelled", 2))
        save(3, [OLD])
        self.assertEqual(status(), ("cancelled", 2))
        save(6, [OLD])
        self.assertEqual(status(), ("confirmed", 0))

    def test_lock(self):
        save(0, [OLD], shared=[{**PAIR[1], "employeeName": "A"}])
        save(1, PAIR, [WINDOW])
        save(2, PAIR, [WINDOW])
        self.assertEqual(status(), ("cancelled", 2))
        db.lock_completed_events(now=NOW + timedelta(days=6))
        self.assertEqual(status(), ("cancelled", 2))
        with db.get_connection() as conn:
            conn.execute("UPDATE deputy_personal_assignment_evidence SET status='historical_locked'")
        self.assertNotIn("42570", {r["source_shift_id"] for r in db.fetch_personal_assignment_evidence_for_date(DAY)})
        sql = Path(__file__).with_name("audit_historical_assignments.sql").read_text(encoding="utf-8")
        with db.get_connection() as conn:
            conn.execute("PRAGMA query_only=ON")
            for _ in range(2):
                suspect, = conn.execute(sql, {"start_date": DAY, "end_date": DAY}).fetchall()
                self.assertEqual(suspect["review_reason"], "inactive_backing_shift")
            self.assertEqual(conn.total_changes, 0)
        save(3, [OLD, {**PAIR[1], "areaName": "DIR"}])
        self.assertEqual([r["title"].split()[-1] for r in db.fetch_shifts_for_date(DAY, 1)
                          if not r["deleted_from_source"]], ["684", "SVT"])

    def test_personal_only_lock(self):
        save(0, [OLD])
        db.lock_completed_events(now=NOW + timedelta(days=6))
        save(1, PAIR, [WINDOW])
        save(2, PAIR, [WINDOW])
        self.assertEqual(status(), ("historical_locked", 0))

    def test_historical_replacement_with_different_source_id(self):
        # Shared CCU1 changed hands under a different shift ID. The old
        # personal row is still active, with no qualifying pre-lock omission.
        other = shift(42001, "CCU1", "15:15", "21:30")
        other.update(employee=18, employeeName="B")
        current = {**PAIR[1], "employeeName": "A"}
        save(0, [OLD])
        save(1, PAIR, shared=[other, current])
        db.lock_completed_events(now=NOW + timedelta(days=6))
        self.assertEqual(status(), ("historical_locked", 0))
        sql = Path(__file__).with_name("audit_historical_assignments.sql").read_text(encoding="utf-8")
        with db.get_connection() as conn:
            conn.execute("PRAGMA query_only=ON")
            suspect, = conn.execute(sql, {"start_date": DAY, "end_date": DAY}).fetchall()
            self.assertEqual(suspect["review_reason"], "check_position_change")
            self.assertEqual(suspect["missing_capture_count"], 0)
            self.assertEqual(conn.total_changes, 0)
        self.assertEqual(build_timesheet_summary(date(2026, 12, 20), 1)["total"], 12.75)

    def test_historical_vehicle_alone_does_not_prove_position_change(self):
        other = {**shift(42001, "CCU1", "15:15", "21:30"), "employee": 18, "employeeName": "B"}
        vehicle = {**shift(42002, "684", "15:00", "16:00"), "employeeName": "A"}
        save(0, [OLD, vehicle], shared=[other, vehicle])
        db.lock_completed_events(now=NOW + timedelta(days=6))
        self.assertEqual(status(), ("historical_locked", 0))
        sql = Path(__file__).with_name("audit_historical_assignments.sql").read_text(encoding="utf-8")
        with db.get_connection() as conn:
            conn.execute("PRAGMA query_only=ON")
            self.assertEqual(conn.execute(sql, {"start_date": DAY, "end_date": DAY}).fetchall(), [])

    def test_offline_historical_repair(self):
        import json
        import sqlite3
        from contextlib import closing
        from dataclasses import replace
        from scripts.repair_historical_assignment import Scope, digest, repair

        source = Path(os.environ["DB_PATH"])
        output = source.parent / "repair-result"
        case = Scope(DAY, 1, 17, 121, 42570, 42569, 42568, 43799)
        save(0, [OLD, shift(41001, "DIR", "12:00", "21:30", 10, 66),
                 shift(41002, "CCU2", "11:30", "21:30", 11, 67),
                 shift(41003, "DIR", "08:15", "18:30", 12, 68),
                 shift(41004, "Travel then Overnighter", "12:00", "17:00", 15, 105),
                 shift(41005, "Sound", "11:00", "23:00", 16, 59),
                 shift(41006, "684", "11:00", "12:00", 18, 69),
                 shift(41007, "DIR", "12:00", "21:00", 18, 69),
                 shift(41008, "Rav91", "11:15", "11:45", 24),
                 shift(42949, "CCU1", "11:45", "21:00", 24)])
        other = {**shift(42569, "CCU1", "15:15", "21:30"), "employee": 18, "employeeName": "B"}
        save(2900, PAIR, shared=[other, *[{**r, "employeeName": "A"} for r in PAIR]])
        db.lock_completed_events(now=NOW + timedelta(days=6))
        with self.assertRaisesRegex(ValueError, "move"):
            repair(source, case)
        with closing(db.get_connection()) as conn, conn:
            conn.execute("""INSERT INTO deputy_schedule_event_changes
                (group_id,change_key,change_type,date,area_location_id,event_start_at,event_end_at,
                 old_positions,new_positions,old_employee_id,new_employee_id,changed_at,display_summary)
                VALUES ('group','change','move',?,121,?,?,'["CCU1"]','["Sound/VT"]',17,17,
                        '2026-12-15T21:47:00+13:00','fixture')""", (DAY, OLD["start"], PAIR[1]["end"]))
            conn.execute("""INSERT INTO shift_marks (shift_id,checked,private_note,personal_start_time)
                            SELECT id,1,'private fixture','15:00' FROM shifts WHERE source_uid='deputy-web:1:42570'""")
        before = build_timesheet_summary(date(2026, 12, 20), 1)
        before_hash = digest(source)
        self.assertEqual((before["days"][10]["total"], before["total"]), (12.75, 69.5))
        for wrong in (replace(case, owner=2), replace(case, employee=18), replace(case, location=122),
                      replace(case, day="2026-12-24"), replace(case, obsolete=42949)):
            with self.assertRaises(ValueError):
                repair(source, wrong)
        preview = repair(source, case)
        self.assertEqual(digest(source), before_hash)
        self.assertEqual(preview["result"], "preview")
        self.assertEqual(preview["review"]["selected_minutes_before"], 765)
        self.assertEqual(preview["review"]["selected_minutes_after"], 405)
        with self.assertRaises(ValueError):
            repair(source, case, output=output, actor="fixture", approval="stale")
        self.assertFalse(output.exists())
        result = repair(source, case, output=output, actor="fixture", approval=preview["preview_sha256"])
        self.assertEqual(digest(source), before_hash)
        self.assertEqual(json.loads((output / "receipt.json").read_text()), result)
        self.assertNotIn("private fixture", json.dumps(result))
        candidate = output / "candidate.sqlite3"
        self.assertEqual(result["candidate_sha256"], digest(candidate))
        self.assertEqual(repair(candidate, case)["result"], "already corrected")
        self.assertEqual(digest(candidate), result["candidate_sha256"])
        with self.assertRaises(FileExistsError):
            repair(source, case, output=output, actor="fixture", approval=preview["preview_sha256"])
        with patch.dict(os.environ, DB_PATH=str(candidate)):
            db.get_settings.cache_clear()
            after = build_timesheet_summary(date(2026, 12, 20), 1)
            self.assertEqual((after["days"][10]["total"], after["total"]), (6.75, 63.5))
            self.assertEqual(sum(d["total"] for d in after["days"][7:]), 33.75)
            self.assertEqual(status(), ("cancelled", 0))
            self.assertNotIn("42570", {r["source_shift_id"] for r in db.fetch_personal_assignment_evidence_for_date(DAY)})
            self.assertEqual(sum(r["raw_hours"] for r in db.fetch_shifts_for_date("2026-12-24", 1)), 9.75)
            with closing(sqlite3.connect(candidate)) as conn, closing(sqlite3.connect(
                source.as_uri() + "?mode=ro&immutable=1", uri=True
            )) as original:
                for table in ("shift_marks", "shift_changes", "deputy_event_locks", "deputy_schedule_event_changes",
                              "deputy_schedule_shifts", "deputy_schedule_observations", "notification_events"):
                    self.assertEqual(conn.execute(f"SELECT * FROM {table}").fetchall(),
                                     original.execute(f"SELECT * FROM {table}").fetchall())
        db.get_settings.cache_clear()
        self.assertEqual(digest(source), before_hash)
        self.assertEqual(build_timesheet_summary(date(2026, 12, 20), 1)["total"], 69.5)

    def test_later_shared_lead_in_and_personal_role_refresh(self):
        from app.notifications import _group_deputy_notification_workdays
        earlier = shift(41010, "CCU2", "14:00", "23:00", 31, 20)
        vehicle = shift(41011, "684", "11:30", "13:00", 31, 20, employeeName="A")
        revised = shift(41010, "VT", "13:00", "22:00", 31, 20, employeeName="A")
        revised["area"] = 41012
        save(0, [earlier])
        original, = db.fetch_shifts_for_date("2026-12-31", 1)
        save(1, [], shared=[vehicle, revised])
        def active():
            return combine_adjacent_shifts([decorate_shift(r) for r in db.fetch_shifts_for_date("2026-12-31", 1)
                                            if not r["deleted_from_source"]])
        with db.get_connection() as conn:
            stored = conn.execute("SELECT * FROM shifts WHERE id=?", (original["id"],)).fetchone()
            self.assertEqual((stored["title"], stored["source_payload"]), (original["title"], original["source_payload"]))
        provisional, = active()
        self.assertIn("VT", provisional["title"])
        self.assertTrue(provisional["shared_revision"])
        self.assertEqual((provisional["start_label"], provisional["end_label"]), ("11:30", "22:00"))
        self.assertEqual(provisional["raw_hours"], 10.5)
        self.assertEqual(provisional["header_vehicle_label"], "684")
        self.assertIsNone(db.get_next_upcoming_shift("2026-12-31T13:30:00+13:00", 1))
        self.assertIsNone(db.get_current_or_next_shift("2026-12-31T22:30:00+13:00", 1))
        upcoming = db.get_upcoming_shifts(NOW.isoformat(), owner_user_id=1)
        self.assertIn("VT", upcoming[-1]["title"])
        alert, = _group_deputy_notification_workdays([dict(row) for row in upcoming], 1)
        self.assertEqual((alert["notification_role"], alert["notification_rostered_start"]), ("VT", "11:30"))
        self.assertFalse(alert["changed_since_viewed"])
        self.assertFalse(db.fetch_personal_assignment_evidence_for_date("2026-12-31"))
        save(2, [vehicle, revised])
        combined, = active()
        self.assertFalse(combined.get("shared_revision"))
        self.assertEqual(combined["id"], original["id"])
        self.assertIn("VT", combined["title"])
        self.assertEqual(combined["raw_hours"], 10.5)

    def test_shared_revision_requires_one_compatible_capture(self):
        target = "2026-12-31"
        earlier = shift(41010, "CCU2", "14:00", "23:00", 31, 20)
        vehicle = shift(41011, "684", "11:30", "13:00", 31, 20, employeeName="A")
        revised = shift(41010, "VT", "13:00", "22:00", 31, 20, employeeName="A")
        revised["area"] = 41012
        save(10, [earlier])
        def personal_role():
            return db.fetch_shift(1, 1)["title"].split()[-1]
        save(9, [], shared=[vehicle, revised])
        self.assertEqual(personal_role(), "CCU2")
        save(11, [], shared=[vehicle])
        save(12, [], shared=[revised])
        self.assertEqual(personal_role(), "CCU2")
        for minute, change in enumerate([{"employee": 18}, {"isOpen": True}, {"isPublished": False},
                                         {"location": 21}, {"start": target+"T13:30:00+13:00"}], 13):
            save(minute, [], shared=[vehicle, {**revised, **change}])
            self.assertEqual(personal_role(), "CCU2")
        save(19, [], shared=[vehicle, revised])
        self.assertEqual(personal_role(), "VT")
        with db.get_connection() as conn:
            conn.execute("UPDATE deputy_schedule_observations SET assignment_fingerprint='unmatched' WHERE source_shift_id=41011")
        self.assertEqual(personal_role(), "CCU2")
        save(20, [], shared=[vehicle, revised])
        self.assertEqual(personal_role(), "VT")
        save(21, [earlier])
        self.assertEqual(personal_role(), "CCU2")
        db.lock_completed_events(now=NOW + timedelta(days=21))
        save(22, [], shared=[vehicle, revised])
        self.assertEqual(personal_role(), "CCU2")

    def test_unchanged_refresh_notification(self):
        from app.notifications import generate_due_notifications, save_notification_preferences

        save_notification_preferences(1, {"enabled": True, "changes_enabled": True})
        with db.get_connection() as conn:
            conn.execute("UPDATE notification_preferences SET updated_at='2026-12-14T08:00:00+13:00'")
        save(0, [OLD])
        self.assertEqual(generate_due_notifications(NOW)["changes"], 1)
        save(1, [OLD])
        self.assertFalse(generate_due_notifications(NOW + timedelta(minutes=1))["changes"])
        save(2, [OLD], shared=[{**OLD, "employeeName": "A", "note": "OB"}])
        self.assertFalse(generate_due_notifications(NOW + timedelta(minutes=2))["changes"])
        save(3, [{**OLD, "end": DAY + "T22:00:00+13:00"}])
        self.assertEqual(generate_due_notifications(NOW + timedelta(minutes=3))["changes"], 1)

    def test_cancelled_notification(self):
        from app.notifications import generate_due_notifications, save_notification_preferences

        save(0, [OLD])
        save(1, [{**OLD, "isCancelled": True}])
        save_notification_preferences(1, {"enabled": True, "one_hour_before": True,
                                          "changes_enabled": True, "changes_within_24h": True})
        with db.get_connection() as conn:
            conn.execute("UPDATE notification_preferences SET updated_at='2026-12-14T09:00:30+13:00'")
        due = NOW.replace(day=17, hour=14)
        first = generate_due_notifications(due)
        self.assertEqual(first["changes"], 1)
        self.assertEqual(first["reminders"], 0)
        self.assertFalse(any(generate_due_notifications(due).values()))

    def test_december(self):
        earlier = shift(42600, "SVT", "10:00", "22:00", 16, 64)
        save(0, [OLD, earlier, shift(42949, "CCU1", "15:00", "21:00", 24),
                 shift(42000, "Director", "08:15", "18:30", 12, 66, note="684")])
        save(1, [*PAIR, shift(42557, "Travel then Overnighter", "12:00", "17:00", 15, 105, note="Rav91"),
                 shift(42600, "Sound", "11:00", "23:00", 16, 64, note="On track 1100\n7 races 1315 | 1649"),
                 shift(42700, "684", "11:00", "12:00", 18, 65), shift(42701, "DIR", "12:00", "21:00", 18, 65)])
        def totals():
            summary = build_timesheet_summary(date(2026, 12, 20), 1)
            return [item["total"] for item in summary["days"]]
        self.assertEqual(totals()[10], 12.75)
        for minute in (2, 3):
            save(minute, PAIR, [{**WINDOW, "start_date": DAY, "end_date": DAY}])
        days = totals()
        self.assertEqual(days[5:12], [10.25, 0, 0, 5, 12, 6.75, 10])
        self.assertEqual(sum(days[7:]), 33.75)
        self.assertEqual(sum(days), 44)  # Only the supplied individual days.
        active = [s for s in combine_adjacent_shifts([decorate_shift(r) for r in db.fetch_shifts_for_date(DAY, 1)])
                  if not s["deleted_from_source"]]
        self.assertEqual(len(active), 1)
        from app.interpreted_workdays import interpret_deputy_workdays
        self.assertEqual(interpret_deputy_workdays(active)[0]["vehicle"], "684")
        from app.notifications import _group_deputy_notification_workdays
        groups = _group_deputy_notification_workdays([dict(r) for r in db.fetch_shifts_for_date(DAY, 1)], 1)
        live, = [g for g in groups if not g["deleted_from_source"]]
        self.assertEqual((live["notification_rostered_start"], live["notification_transport"]), ("14:45", "684"))
        self.assertNotIn("CCU1", live["notification_role"])
        self.assertEqual(db.fetch_shifts_for_date("2026-12-24", 1)[0]["raw_hours"], 6)
        self.assertIn("role", {r["field_name"] for r in db.get_shift_changes_for_date("2026-12-16")})

    def test_full_fortnight_and_separate_later_duty(self):
        save(0, [OLD, shift(41001, "DIR", "12:00", "21:30", 10, 66),
                 shift(41002, "CCU2", "11:30", "21:30", 11, 67),
                 shift(41003, "DIR", "08:15", "18:30", 12, 68),
                 shift(42949, "CCU1", "15:00", "21:00", 24)])
        week = [shift(41004, "Travel then Overnighter", "12:00", "17:00", 15, 105),
                shift(41005, "Sound", "11:00", "23:00", 16, 59), *PAIR,
                shift(41006, "684", "11:00", "12:00", 18, 69),
                shift(41007, "DIR", "12:00", "21:00", 18, 69)]
        window = {**WINDOW, "records_returned": len(week)}
        save(1, week, [window])
        before = build_timesheet_summary(date(2026, 12, 20), 1)
        self.assertEqual(before["total"], 69.5)
        self.assertEqual(sum(day["total"] for day in before["days"][7:]), 39.75)
        save(2, week, [window])
        after = build_timesheet_summary(date(2026, 12, 20), 1)
        self.assertEqual([day["total"] for day in after["days"][:7]], [0, 0, 0, 9.5, 10, 10.25, 0])
        self.assertEqual(sum(day["total"] for day in after["days"][7:]), 33.75)
        self.assertEqual(after["total"], 63.5)
        save(3, [shift(41008, "Rav91", "11:15", "11:45", 24),
                 shift(42949, "CCU1", "11:45", "21:00", 24)])
        later = build_timesheet_summary(date(2027, 1, 3), 1)
        duty = next(day for day in later["days"] if day["iso"] == "2026-12-24")
        self.assertEqual(duty["total"], 9.75)
        self.assertEqual(len(duty["shifts"]), 1)
        self.assertIn("CCU1", duty["shifts"][0]["title"])


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        gc.collect()
        TEMP.cleanup()
