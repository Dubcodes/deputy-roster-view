"""Source-shaped shared schedule, scope, precedence and Day-route checks."""
import gc
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
TEMP = tempfile.TemporaryDirectory(prefix="shared-vehicles-")
os.environ.update(DATA_DIR=TEMP.name, DB_PATH=str(Path(TEMP.name) / "test.sqlite3"),
                  APP_SECRET_KEY="offline-fixture", COOKIE_SECURE="false", TZ="Pacific/Auckland")

from fastapi.testclient import TestClient
from app import database as db
from app.deputy_web import _extract_schedule_shifts
from app.interpreted_workdays import interpret_deputy_workdays
from app.main import app
from app.notifications import _group_deputy_notification_workdays
from app.roster_note_interpretation import standalone_vehicle_note, note_vehicle_allocations_from_text
from app.security import hash_pin

DAY = "2026-12-15"
ROLE = "Travel then Overnighter"
NAMES = ["Alpha", "Beta", "Gamma", "Delta", "Echo", "Foxtrot"]
NOTES = ["Rav91", "684", "OB", "", "Tender", "685"]
PERSON = {"deputy_employee_id": 17, "app_user_id": 1, "aliases": ["Alpha"]}


def wire(i):
    return dict(id=42557+i, employee=17+i, area=1412, areaName=ROLE,
                location=105 if i < 5 else 106, note=NOTES[i], isPublished=True,
                isOpen=False, start=DAY+"T12:00:00+13:00", end=DAY+"T17:00:00+13:00")


def shared(**changes):
    row = dict(source_shift_id=42557, employee_id=17, employee_name="Alpha", area_name=ROLE,
               area_location_id=105, location_name="Travel", date=DAY, is_published=1, is_open=0,
               start_at=wire(0)["start"], end_at=wire(0)["end"], note="Rav91")
    return {**row, **changes}


def project(*rows):
    return interpret_deputy_workdays([shared(note="")], person_identity=PERSON, structured_rows=rows)[0]


def crew(html):
    return dict(re.findall(
        r'class="crew-name"[^>]*>\s*<span>([^<]+)</span>.*?</strong>\s*<span role="cell">([^<]+)</span>',
        html, re.S,
    ))


class SharedVehicles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db.init_db()
        with db.get_connection() as conn:
            team = conn.execute("SELECT id FROM crew_teams WHERE stable_key='northern-team'").fetchone()[0]
            for i, name in enumerate(NAMES):
                user = i+1 if i < 2 else None
                if user:
                    conn.execute("""INSERT INTO app_users(id,deputy_email,display_name,pin_hash,deputy_web_url,
                                  is_active,created_at,updated_at) VALUES(?,?,?,?,'',1,'','')""",
                                 (user, f"crew{i}@example.test", name, hash_pin("1234")))
                person = conn.execute("""INSERT INTO crew_people(canonical_display_name,deputy_employee_id,
                                      app_user_id,is_active,created_at,updated_at) VALUES(?,?,?,1,'','')""",
                                      (name, 17+i, user)).lastrowid
                conn.execute("""INSERT INTO crew_person_teams(crew_person_id,team_id,is_primary,active,
                              created_at,updated_at) VALUES(?,?,0,1,'','')""", (person, team))
        for label, aliases in (("Transit", ["Shuttle", "Van", "1100"]), ("Tender", ["Van"])):
            db.save_crew_vehicle(vehicle_id=None, display_label=label, aliases=aliases, active=True,
                                 sort_order=10, team_id=None, notes="", actor_user_id=None)
        source = _extract_schedule_shifts({
            "data": {"shifts": [wire(i) for i in range(6)]},
            "metadata": {"employee": [{"id": i+17, "displayName": n} for i, n in enumerate(NAMES)]},
        })
        assert [r["note"] for r in source] == NOTES
        for i in range(2):
            db.save_deputy_web_schedule({
                "captured_at": f"2026-12-14T1{i}:00:00+13:00", "authenticated_employee_id": 17+i,
                "locations": [{"id": 105, "name": "Travel"}, {"id": 106, "name": "Other"}],
                "extracted_schedule_shifts": source,
                "extracted_shifts": [{**wire(i), "note": "Private fixture" if i == 0 else ""}],
            }, owner_user_id=i+1)
        assert {r["employee_id"]: r["note"] for r in db.fetch_deputy_schedule_for_date(DAY)} == dict(enumerate(NOTES, 17))

    def test_routes(self):
        for i in range(2):
            client = TestClient(app, follow_redirects=False)
            login = client.post("/login", data={"deputy_email": f"crew{i}@example.test", "pin": "1234"})
            self.assertEqual(login.status_code, 303)
            for suffix in ("?scope=global&location_id=105", ""):
                with self.subTest(viewer=i, suffix=suffix):
                    page = client.get(f"/day/{DAY}{suffix}")
                    self.assertEqual(page.status_code, 200)
                    if i or suffix:
                        self.assertNotIn("Private fixture", page.text)
                    self.assertEqual(crew(page.text), dict(zip(NAMES[:5], [v or "-" for v in NOTES])))
                    if not suffix:
                        self.assertIn(f'class="header-vehicle-label">- {NOTES[i]}</span>', page.text)
            other = client.get(f"/day/{DAY}?scope=global&location_id=106")
            self.assertEqual(crew(other.text), {"Foxtrot": "685"})

    def test_scope(self):
        self.assertEqual(project(shared())["vehicle"], "Rav91")
        for invalid in (dict(employee_id=None), dict(employee_id=18), dict(is_published=0), dict(is_open=1),
                        dict(deleted_from_source=1), dict(source_status="cancelled"), dict(source_shift_id=None),
                        dict(area_location_id=106, location_name="Other"),
                        dict(start_at=wire(0)["end"], end_at=DAY+"T19:00:00+13:00")):
            self.assertFalse(project(shared(**invalid))["vehicle"], invalid)
        conflict = project(shared(), shared(source_shift_id=2, note="685"))
        self.assertTrue(conflict["vehicle_conflict"])
        self.assertFalse(conflict["vehicle"])
        structured = project(shared(vehicle_label="684"))
        self.assertEqual(structured["vehicle"], "684")
        self.assertTrue(structured["vehicle_conflict"])
        self.assertEqual(project(shared(note="685 Alpha", vehicle_label="684"))["vehicle"], "685")

    def test_duties(self):
        from app.main import apply_crew_vehicles, schedule_people

        first = shared()
        later = shared(source_shift_id=42580, note="685", start_at=DAY+"T18:00:00+13:00",
                       end_at=DAY+"T20:00:00+13:00")
        rows = [first, later]
        self.assertFalse(schedule_people([shared(is_published=0)]))
        people = schedule_people(rows)
        apply_crew_vehicles(people, rows, db.crew_identity_records(), [])
        self.assertEqual(people[0]["vehicle_label"], "Rav91, 685")
        other = shared(source_shift_id=42581, area_location_id=107, location_name="Elsewhere", note="OB")
        separated = interpret_deputy_workdays([first, other], structured_rows=[first, other], person_identity=PERSON)
        self.assertEqual({w["location"]: w["vehicle"] for w in separated}, {"Travel": "Rav91", "Elsewhere": "OB"})
        conflicting = [shared(area_name="684", note=""), shared(area_name="685", note="", source_shift_id=12),
                       shared(area_name="Sound", note="", source_shift_id=13)]
        people = schedule_people(conflicting)
        apply_crew_vehicles(people, conflicting, db.crew_identity_records(), [])
        self.assertFalse(people[0]["vehicle_label"])
        self.assertIn("684 / 685", people[0]["vehicle_conflict_warning"])

    def test_aliases(self):
        self.assertEqual(standalone_vehicle_note("Shuttle"), "Transit")
        self.assertEqual(note_vehicle_allocations_from_text("Shuttle Alpha")[0]["vehicle"], "Transit")
        for value in ("Van", "1100", "7 races 1315 | 1649", "Rav91 or 684"):
            self.assertFalse(standalone_vehicle_note(value))
        self.assertFalse(note_vehicle_allocations_from_text("Van Alpha"))
        self.assertFalse(project(shared(note=""), shared(employee_id=99, source_shift_id=2,
                                 employee_name="Alpha", note="685 Alpha"))["vehicle"])

    def test_itinerary(self):
        race = shared(date="2026-12-16", start_at="2026-12-16T11:00:00+13:00",
                      end_at="2026-12-16T23:00:00+13:00", location_name="Ruakaka", area_name="Sound",
                      area_location_id=64, note="On track 1100\n7 races 1315 | 1649")
        for prior in (shared(), shared(location_name="Other", area_location_id=106, vehicle_label="685"),
                      shared(date="2026-12-10", vehicle_label="684")):
            self.assertFalse(interpret_deputy_workdays([race], person_identity=PERSON,
                             preceding_structured_rows=[prior])[0]["vehicle"])
        linked = shared(location_name="Ruakaka", area_location_id=64)
        self.assertEqual(interpret_deputy_workdays([race], person_identity=PERSON,
                         preceding_structured_rows=[linked])[0]["vehicle"], "Rav91")
        self.assertEqual(interpret_deputy_workdays([{**race, "vehicle_label": "685"}], person_identity=PERSON,
                         preceding_structured_rows=[linked])[0]["vehicle"], "685")

    def test_ten_travellers(self):
        from app.main import apply_crew_vehicles, schedule_people

        vehicles = ["OB", "Rav91", "685", "Rav91", "685", "Tender", "685", "Rav91", "Rav91", "685"]
        rows = [shared(source_shift_id=3000+i, employee_id=100+i, employee_name=f"Traveller {i}",
                       note=label) for i, label in enumerate(vehicles)]
        people = schedule_people(rows)
        apply_crew_vehicles(people, rows, [], [])
        self.assertEqual(len(people), 10)
        self.assertEqual({p["employee_id"]: p["vehicle_label"] for p in people},
                         dict(enumerate(vehicles, 100)))

    def test_replacement_with_same_display_name(self):
        from app.main import reconcile_personal_assignment_evidence

        shared_person = {"employee_id": 22, "employee_name": "Alpha", "position_label": "CCU1",
                         "canonical_person_id": 2, "vehicle_label": "OB"}
        personal = {"deputy_employee_id": 17, "employee_name": "Alpha", "position_label": "CCU1",
                    "canonical_person_id": 1, "evidence_type": "production_position"}
        reconcile_personal_assignment_evidence([shared_person], [personal])
        self.assertTrue(shared_person.get("assignment_conflict"))
        self.assertFalse(shared_person.get("personal_evidence"))
        self.assertEqual((shared_person["employee_id"], shared_person["vehicle_label"]), (22, "OB"))

    def test_mixed_capture_routes(self):
        from datetime import datetime
        from unittest.mock import patch

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 12, 29, 18, tzinfo=tz)

        day = "2026-12-31"
        def duty(uid, area, role, start, end):
            return dict(id=uid, employee=17, employeeName="Alpha", location=20, locationName="H-Alexandra Park",
                        area=area, areaName=role, isPublished=True, isOpen=False,
                        start=f"{day}T{start}:00+13:00", end=f"{day}T{end}:00+13:00")
        old = duty(49001, 3001, "CCU2", "14:00", "23:00")
        updated = [duty(49002, 3002, "684", "11:30", "13:00"), duty(49001, 3003, "VT", "13:00", "22:00")]
        with patch.object(db, "datetime", Clock):
            db.save_deputy_web_schedule({"authenticated_employee_id": 17, "extracted_shifts": [old],
                                         "captured_at": "2026-12-29T10:23:00+13:00"}, owner_user_id=1)
            db.save_deputy_web_schedule({"extracted_schedule_shifts": updated,
                                         "captured_at": "2026-12-29T16:53:00+13:00"}, owner_user_id=2)
            client = TestClient(app, follow_redirects=False)
            login = client.post("/login", data={"deputy_email": "crew0@example.test", "pin": "1234"})
            self.assertEqual(login.status_code, 303)
            page = client.get("/day/" + day)
            self.assertEqual(page.status_code, 200)
            self.assertIn("Newer shared roster", page.text)
            self.assertEqual(crew(page.text), {"Alpha": "684"})
            self.assertEqual(page.text.count('class="detail-card"'), 1)
            for view, badge in (("month", "Shared update"), ("list", "Newer shared roster")):
                page = client.get("/month?year=2026&month=12&view=" + view)
                self.assertEqual(page.status_code, 200)
                self.assertIn(badge, page.text)
            db.save_deputy_web_schedule({"authenticated_employee_id": 17, "extracted_shifts": updated,
                                         "captured_at": "2026-12-29T18:00:00+13:00"}, owner_user_id=1)
            self.assertNotIn("Newer shared roster", client.get("/day/" + day).text)

    def test_self_travel(self):
        shifts = [dict(r) for r in db.fetch_shifts_for_date(DAY, 1)]
        with db.get_connection() as conn:
            person = conn.execute("SELECT id FROM crew_people WHERE app_user_id=1").fetchone()[0]
        args = dict(user_id=1, canonical_person_id=person, event_kind="deputy_shift",
                    event_id=str(shifts[0]["id"]), event_date=DAY, location_key="travel")
        self.assertTrue(db.set_user_event_self_travel(**args, self_travel=True))
        try:
            item, = _group_deputy_notification_workdays(shifts, 1)
            self.assertEqual(item["notification_transport"], "Making own way")
        finally:
            db.set_user_event_self_travel(**args, self_travel=False)

    def test_notifications(self):
        shifts = [dict(r) for r in db.fetch_shifts_for_date(DAY, 1)]
        item, = _group_deputy_notification_workdays(shifts, 1)
        self.assertEqual(item["notification_transport"], "Rav91")
        self.assertFalse(item["changed_since_viewed"])
        self.assertEqual(item["notification_workday_id"],
                         _group_deputy_notification_workdays(shifts, 1)[0]["notification_workday_id"])


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        gc.collect()
        TEMP.cleanup()
