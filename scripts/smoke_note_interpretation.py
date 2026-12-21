from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import tempfile
from datetime import datetime
from unittest.mock import patch
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    temp_dir = Path(tempfile.mkdtemp(prefix="deputy-note-smoke-"))
    os.environ.update(
        DATA_DIR=str(temp_dir),
        DB_PATH=str(temp_dir / "note-smoke.sqlite3"),
        APP_SECRET_KEY="note-smoke",
        DEPUTY_WEB_URL="https://example.au.deputy.com/",
    )
    sys.path.insert(0, str(ROOT))

    from app.config import get_settings
    from app.database import _compare_event_assignments, get_travel_route, init_db, save_crew_vehicle, upsert_travel_route
    import app.main as main_module
    from fastapi.testclient import TestClient
    from app.main import (
        apply_event_changes_to_schedule_people,
        apply_roster_note_vehicles,
        apply_timing_math,
        build_race_day_summary,
        build_shift_change_summary,
        canonical_crew_name,
        compact_event_changes_for_current_state,
        decorate_change,
        decorate_event_changes,
        extract_roster_time_token,
        filter_duplicate_assignment_history,
        group_event_changes,
        parse_roster_summary,
        parse_roster_time_token,
        schedule_change_is_placeholder_noop,
        shift_hours_value,
    )

    init_db()
    save_crew_vehicle(vehicle_id=None, display_label="684", aliases=[], active=True, sort_order=10, team_id=None, notes="", is_truck=False, actor_user_id=None)
    save_crew_vehicle(vehicle_id=None, display_label="Rav91", aliases=["Rav"], active=True, sort_order=20, team_id=None, notes="", is_truck=False, actor_user_id=None)

    travel_note = "Trucks Dylan and Esq\nGrant, Todd, Lans and Junior Rav91\nJosh Jayden Nate qua684"
    travel_summary = parse_roster_summary(travel_note.splitlines())
    allocations = list(travel_summary.get("crew_allocations") or [])
    allocation_684 = next((item for item in allocations if item.get("vehicle") == "684"), None)
    allocation_rav = next((item for item in allocations if item.get("vehicle") == "Rav91"), None)
    if not allocation_684 or "Josh Jayden Nate" not in str(allocation_684.get("people") or ""):
        raise AssertionError(f"Known vehicle suffix qua684 was not retained as conservative 684 evidence: {allocations!r}")
    if not allocation_rav or not all(name in str(allocation_rav.get("people") or "") for name in ("Grant", "Todd", "Lans", "Junior")):
        raise AssertionError(f"Trailing Rav91 crew group was not parsed: {allocations!r}")
    if "qua684" not in travel_note:
        raise AssertionError("Travel parsing modified the raw roster note.")

    taupo_people = [
        {"employee_name": "James", "vehicle_label": ""},
        {"employee_name": "Grant Woolston", "vehicle_label": ""},
        {"employee_name": "Lans McGall", "vehicle_label": ""},
        {"employee_name": "Alf", "vehicle_label": "Rav91"},
        {"employee_name": "Jayden-lee", "vehicle_label": "Rav91"},
        {"employee_name": "Joshua Druett", "vehicle_label": "Rav91"},
    ]
    taupo_note = "684 james grant lans\nRav Alf jayden and josh"
    apply_roster_note_vehicles(
        taupo_people,
        [{"roster_summary": parse_roster_summary(taupo_note.splitlines())}],
    )
    taupo_vehicles = {item["employee_name"]: item["vehicle_label"] for item in taupo_people}
    expected_taupo = {
        "James": "684", "Grant Woolston": "684", "Lans McGall": "684",
        "Alf": "Rav91", "Jayden-lee": "Rav91", "Joshua Druett": "Rav91",
    }
    if taupo_vehicles != expected_taupo or "Rav91, Rav" in repr(taupo_people):
        raise AssertionError(f"Vehicle aliases were not canonicalized before aggregation: {taupo_people!r}")
    precedence_people = [{"employee_name": "Alf", "vehicle_label": "Rav91"}]
    apply_roster_note_vehicles(
        precedence_people,
        [{"roster_summary": parse_roster_summary(["684 Alf"])}],
    )
    if (
        precedence_people[0]["vehicle_label"] != "684"
        or precedence_people[0].get("structured_vehicle_label") != "Rav91"
        or precedence_people[0].get("vehicle_provenance") != "roster_note_override"
    ):
        raise AssertionError("Explicit note vehicle did not override while retaining structured provenance.")

    main_module.queue_manual_sync = lambda *_args, **_kwargs: True
    client = TestClient(main_module.app)
    signup = client.post(
        "/signup",
        data={
            "deputy_email": "travel@example.com",
            "deputy_password": "password",
            "pin": "1234",
            "pin_confirm": "1234",
            "next_url": "/settings",
        },
        follow_redirects=False,
    )
    if signup.status_code != 303:
        raise AssertionError(f"Travel render fixture signup failed: {signup.status_code}")
    with sqlite3.connect(get_settings().db_path) as conn:
        conn.row_factory = sqlite3.Row
        user_id = int(conn.execute("SELECT id FROM app_users WHERE deputy_email='travel@example.com'").fetchone()["id"])
        now = "2026-08-12T12:00:00+12:00"
        identities = {
            "Dylan Holden": ["Dylan"],
            "Esq": [],
            "Grant Woolston": ["Grant"],
            "Lans McGall": ["Lans"],
            "Joshua Druett": ["Josh"],
            "Jayden-lee": ["Jayden"],
            "Nate": [],
        }
        for employee_id, (canonical, aliases) in enumerate(identities.items(), start=100):
            cursor = conn.execute(
                "INSERT INTO crew_people(canonical_display_name,deputy_employee_id,current_deputy_name,is_active,created_at,updated_at) VALUES (?,?,?,1,?,?)",
                (canonical, employee_id, canonical, now, now),
            )
            for alias in aliases:
                conn.execute(
                    "INSERT INTO crew_aliases(person_id,alias,normalized_alias,created_at,updated_at) VALUES (?,?,?,?,?)",
                    (cursor.lastrowid, alias, alias.casefold(), now, now),
                )
        conn.execute(
            "INSERT INTO shifts(source_uid,title,description,location,start_at,end_at,date,raw_hours,paid_hours,owner_user_id,last_synced_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("travel-2026-08-14", "[Travel] Travel then Overnighter", travel_note, "Travel", "2026-08-14T12:00:00+12:00", "2026-08-14T17:00:00+12:00", "2026-08-14", 5.0, 5.0, user_id, now),
        )
        conn.execute(
            "INSERT INTO deputy_schedule_shifts(source_shift_id,captured_at,area_name,employee_id,employee_name,start_at,end_at,date,duration,is_published,changed_since_viewed,change_summary) VALUES (?,?,?,?,?,?,?,?,?,1,1,?)",
            (9001, now, "Travel then Overnighter", 999, "Rob Watson", "2026-08-14T18:00:00+12:00", "2026-08-14T20:00:00+12:00", "2026-08-14", 7200, "Mark Strachan -> Rob Watson"),
        )
        conn.execute(
            "INSERT INTO deputy_schedule_shifts(source_shift_id,captured_at,area_name,employee_id,employee_name,start_at,end_at,date,duration,is_published) VALUES (?,?,?,?,?,?,?,?,?,1)",
            (9002, now, "Travel then Overnighter", 102, "Grant Woolston", "2026-08-14T12:00:00+12:00", "2026-08-14T17:00:00+12:00", "2026-08-14", 18000),
        )
        conn.execute(
            "INSERT INTO deputy_schedule_event_changes(group_id,change_key,change_type,date,old_positions,new_positions,old_employee_name,new_employee_name,changed_at,display_summary,inline_summary) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("generic-travel", "replacement", "replacement", "2026-08-14", '["Travel then Overnighter"]', '["Travel then Overnighter"]', "Mark Strachan", "Rob Watson", now, "Travel then Overnighter: Mark Strachan -> Rob Watson", "Mark Strachan -> Rob Watson"),
        )
        conn.execute(
            "INSERT INTO deputy_schedule_assignment_history(source_shift_id,date,position_label,old_employee_name,new_employee_name,changed_at) VALUES (?,?,?,?,?,?)",
            (9001, "2026-08-14", "Travel then Overnighter", "Mark Strachan", "Rob Watson", now),
        )
        conn.commit()
    rendered = client.get("/day/2026-08-14")
    if rendered.status_code != 200:
        raise AssertionError(f"Travel day did not render: {rendered.status_code}")
    html = rendered.text
    crew_match = re.search(r'aria-label="Deputy schedule crew".*?</section>', html, re.S)
    crew_html = crew_match.group(0) if crew_match else ""
    note_only_people = ("Dylan Holden", "Esq", "Todd", "Lans McGall", "Junior", "Joshua Druett", "Jayden-lee", "Nate")
    if not crew_html or crew_html.count("Grant Woolston") != 1 or any(name in crew_html for name in note_only_people):
        raise AssertionError(f"Roster-note evidence changed structured Travel membership: {crew_html}")
    if "Rob Watson" in html or "Mark Strachan" in html:
        raise AssertionError("Rendered Travel day retained unrelated generic schedule crew/history.")
    if "Rav91" not in crew_html or "684" in crew_html:
        raise AssertionError("Rendered Travel cohort did not limit note vehicles to structured crew identities.")
    if "Rav91, Rav" in crew_html:
        raise AssertionError("Final rendered Travel cohort leaked the Rav alias beside canonical Rav91.")
    for raw_line in travel_note.splitlines():
        if raw_line not in html:
            raise AssertionError(f"Raw Travel roster note line was not preserved: {raw_line!r}")

    with sqlite3.connect(get_settings().db_path) as conn:
        conn.execute("UPDATE crew_people SET app_user_id=? WHERE deputy_employee_id=105", (user_id,))
        conn.execute(
            """INSERT INTO shifts(source_uid,title,description,location,start_at,end_at,date,
               raw_hours,paid_hours,owner_user_id,last_synced_at,source_payload)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (f"deputy-web:{user_id}:42557", "[Travel] Travel then Overnighter", "Rav91", "Travel",
             "2026-12-15T12:00:00+13:00", "2026-12-15T17:00:00+13:00", "2026-12-15",
             5.0, 5.0, user_id, now, json.dumps({"normalised": {
                 "source": "deputy_web", "employee_id": 105, "area_location_id": 105,
             }})),
        )
        for shift_id, employee_id, name in ((42557, 105, "Jayden-lee"), (42558, 102, "Grant Woolston")):
            conn.execute(
                """INSERT INTO deputy_schedule_shifts(source_shift_id,captured_at,area_name,area_location_id,
                   employee_id,employee_name,start_at,end_at,date,duration,is_published)
                   VALUES (?,?,?,?,?,?,?,?,?,?,1)""",
                (shift_id, now, "Travel then Overnighter", 105, employee_id, name,
                 "2026-12-15T12:00:00+13:00", "2026-12-15T17:00:00+13:00", "2026-12-15", 18000),
            )
    # The self-travel control is intentionally only available for today/future.
    class TravelClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 15, 10, tzinfo=tz)

    with patch.object(main_module, "datetime", TravelClock):
        personal_day = client.get("/day/2026-12-15")
    assert personal_day.status_code == 200
    assert re.search(r'<span>Jayden-lee</span>[^<]*(?:<small[^>]*>[^<]*</small>\s*)*</strong>\s*<span role="cell">Rav91</span>', personal_day.text)
    assert re.search(r'<span>Grant Woolston</span>[^<]*(?:<small[^>]*>[^<]*</small>\s*)*</strong>\s*<span role="cell">-</span>', personal_day.text)
    assert "<strong>Travel</strong><span>Rav91</span>" in personal_day.text

    expected_times = {
        "8.15am": "08:15",
        "8:15am": "08:15",
        "8.15 am": "08:15",
        "8:15 am": "08:15",
        "815am": "08:15",
        "0815": "08:15",
        "8 15 am": "08:15",
        "8.45am": "08:45",
        "10.45am": "10:45",
        "11.00am": "11:00",
        "1.05pm": "13:05",
        "12.00pm": "12:00",
        "12.00am": "00:00",
        "0930": "09:30",
        "1615": "16:15",
        "16:15": "16:15",
        "1635": "16:35",
    }
    for raw_value, expected in expected_times.items():
        actual = parse_roster_time_token(raw_value)
        if actual != expected:
            raise AssertionError(f"{raw_value!r} parsed as {actual!r}, expected {expected!r}")
    for invalid in ("28.75am", "25:90", "8 Races", "1 Taylor Street", ".15am"):
        if extract_roster_time_token(invalid):
            raise AssertionError(f"Invalid/non-time value was parsed: {invalid!r}")

    raw_note = "\n".join(
        (
            "Clow Pl 8.15am",
            "On Track 8.45am",
            "Records 10.45am",
            "On Air 11.00am",
            "8 Races",
        )
    )
    original_note = raw_note
    lines = raw_note.splitlines()
    summary = parse_roster_summary(lines)
    timing_values = {
        str(item["label"]): str(item["time"])
        for item in summary["timings"]
    }
    expected_note_times = {
        "Clow Place": "08:15",
        "On track": "08:45",
        "Records": "10:45",
        "On air": "11:00",
    }
    if timing_values != expected_note_times:
        raise AssertionError(f"Te Rapa note parsed incorrectly: {timing_values!r}")
    if summary["production_notes"] != ["8 races"]:
        raise AssertionError(f"Te Rapa race count parsed incorrectly: {summary!r}")
    race_summary = build_race_day_summary(
        {"description_lines": lines, "roster_summary": summary},
        {},
    )
    if race_summary["rows"] != [
        {"label": "Clow Place", "value": "08:15"},
        {"label": "On track", "value": "08:45"},
        {"label": "Records", "value": "10:45"},
        {"label": "On air", "value": "11:00"},
        {"label": "8 races", "value": ""},
    ]:
        raise AssertionError(f"Te Rapa race-day rows were wrong: {race_summary!r}")
    rendered_values = repr(race_summary)
    if any(fragment in rendered_values for fragment in ("15:00", "45am")):
        raise AssertionError(f"Truncated dotted time leaked into output: {race_summary!r}")
    if raw_note != original_note:
        raise AssertionError("Parsing changed the original raw roster note.")

    ellerslie_lines = [
        "Trucks & ET in place",
        "0730 Clow Place",
        "0900 On track",
        "Records to be done via Stanley St production",
        "1130 live on air.",
        "10 races 1155 | 1709",
        "Group One Prosir Plate",
    ]
    ellerslie_summary = build_race_day_summary({"description_lines": ellerslie_lines}, {})
    if ellerslie_summary["rows"] != [
        {"label": "Clow Place", "value": "07:30"},
        {"label": "On track", "value": "09:00"},
        {"label": "Live", "value": "11:30"},
        {"label": "10 races", "value": "11:55 | 17:09"},
    ]:
        raise AssertionError(f"Ellerslie race-day facts were wrong: {ellerslie_summary!r}")
    if ellerslie_summary["note_lines"] != [
        "Trucks & ET in place",
        "Records to be done via Stanley St production",
        "Group One Prosir Plate",
    ]:
        raise AssertionError(f"Ellerslie prose was lost or duplicated: {ellerslie_summary!r}")
    if ellerslie_lines != [
        "Trucks & ET in place", "0730 Clow Place", "0900 On track",
        "Records to be done via Stanley St production", "1130 live on air.",
        "10 races 1155 | 1709", "Group One Prosir Plate",
    ]:
        raise AssertionError("Race-day extraction changed the raw Deputy note.")
    mixed_summary = build_race_day_summary({"description_lines": ["Office 0830 - Dylan and Matt driving trucks"]}, {})
    if mixed_summary["rows"] != [{"label": "Office", "value": "08:30"}] or mixed_summary["note_lines"] != ["Dylan and Matt driving trucks"]:
        raise AssertionError(f"Mixed timing/prose line was not preserved safely: {mixed_summary!r}")
    prose_summary = build_race_day_summary({"description_lines": ["Group One Prosir Plate"]}, {})
    if not prose_summary["has_items"] or prose_summary["rows"] or prose_summary["note_lines"] != ["Group One Prosir Plate"]:
        raise AssertionError(f"Prose-only roster note disappeared: {prose_summary!r}")
    timing_only_summary = build_race_day_summary({"description_lines": ["0900 On track"]}, {})
    if timing_only_summary["note_lines"] or timing_only_summary["rows"] != [{"label": "On track", "value": "09:00"}]:
        raise AssertionError(f"Timing-only note gained duplicate prose: {timing_only_summary!r}")
    with sqlite3.connect(get_settings().db_path) as conn:
        visible_changes = conn.execute("SELECT COUNT(*) FROM shift_changes").fetchone()[0]
    if visible_changes:
        raise AssertionError("Parser reinterpretation created a user-visible roster change.")

    identities = [
        {
            "canonical_display_name": "Campbell Stephens",
            "current_deputy_name": "Campbell Stephens",
            "deputy_employee_id": 44,
            "aliases": ["Cambo"],
        }
    ]
    if canonical_crew_name("Cambo", None, identities) != "Campbell Stephens":
        raise AssertionError("Crew alias did not resolve to its canonical identity.")
    base_change = {
        "group_id": "te-aroha-change",
        "changed_at": "2026-07-25T20:45:00+12:00",
        "changed_since_viewed": 1,
    }
    audit_rows = [
        base_change
        | {
            "change_type": "move",
            "old_positions": ["CCU2"],
            "new_positions": ["Head On"],
            "old_employee_name": "Nate",
            "new_employee_name": "Nate",
        },
        base_change
        | {
            "change_type": "replacement",
            "old_positions": ["Head On"],
            "new_positions": ["Head On"],
            "old_employee_name": canonical_crew_name("Cambo", None, identities),
            "new_employee_name": "Nate",
        },
        base_change
        | {
            "change_type": "opened",
            "old_positions": ["CCU2"],
            "new_positions": ["CCU2"],
            "old_employee_name": "Nate",
            "new_employee_name": "TBC",
        },
    ]
    groups = group_event_changes(audit_rows)
    expected_group_lines = [
        "Nate moved CCU2 → Head On, replacing Campbell Stephens",
    ]
    if len(audit_rows) != 3 or groups[0]["lines"] != expected_group_lines:
        raise AssertionError(f"Related audit rows were not grouped coherently: {groups!r}")
    people = [
        {"position_label": "Head On", "employee_name": "Nate"},
        {"position_label": "CCU2", "employee_name": "TBC", "placeholder": True},
    ]
    apply_event_changes_to_schedule_people(people, groups)
    if people[0].get("change_summary") != "Nate moved from CCU2, replacing Campbell Stephens":
        raise AssertionError(f"Head On inline summary was wrong: {people!r}")
    if people[1].get("change_summary") != "Nate moved to Head On; position now TBC":
        raise AssertionError(f"CCU2 inline summary was wrong: {people!r}")
    simple_groups = group_event_changes([
        {
            **base_change,
            "group_id": "side-two-change",
            "change_type": "filled",
            "old_positions": ["Side 2"],
            "new_positions": ["Side 2"],
            "old_employee_name": "TBC",
            "new_employee_name": "Dylan Holden",
            "inline_summary": "TBC → Dylan Holden",
        }
    ])
    simple_people = [{"position_label": "Side 2", "employee_name": "Dylan Holden"}]
    apply_event_changes_to_schedule_people(simple_people, simple_groups)
    if simple_groups[0]["lines"] != ["Side 2 — TBC → Dylan Holden"]:
        raise AssertionError(f"Simple crew replacement was over-grouped: {simple_groups!r}")
    if simple_people[0].get("change_summary") != "TBC → Dylan Holden":
        raise AssertionError(f"Simple crew row lost its change summary: {simple_people!r}")

    placeholder_noops = decorate_event_changes([
        {
            "group_id": "noop-1", "change_type": "replacement",
            "old_positions": '["CCU2"]', "new_positions": '["CCU2"]',
            "old_employee_name": "TBC TBC", "new_employee_name": "TBC",
            "changed_at": "2026-09-07T17:01:00+12:00",
        },
        {
            "group_id": "noop-2", "change_type": "replacement",
            "old_positions": '["VT"]', "new_positions": '["VT"]',
            "old_employee_name": "tbc2 tbc2", "new_employee_name": "TBC",
            "changed_at": "2026-09-07T17:01:00+12:00",
        },
    ])
    if placeholder_noops or not schedule_change_is_placeholder_noop({"change_summary": "Person: tbc2 tbc2 -> TBC"}):
        raise AssertionError(f"Placeholder-equivalent history was not hidden semantically: {placeholder_noops!r}")

    # One capture can leave intermediate event snapshots plus row-level audit.
    # Presentation keeps only same-sync event groups that agree with final crew.
    changed_at = "2026-09-07T17:01:00+12:00"
    matamata_changes = [
        {**base_change, "group_id": "gimbal-final", "changed_at": changed_at,
         "change_type": "replacement", "old_positions": ["Gimbal"], "new_positions": ["Gimbal"],
         "old_employee_name": "Alf", "new_employee_name": "Ryan Beaven"},
        {**base_change, "group_id": "audio-intermediate", "changed_at": changed_at,
         "change_type": "roles_split", "old_positions": ["Sound/VT"], "new_positions": ["Sound", "VT"],
         "old_employee_name": "Ryan Beaven", "new_employee_name": "Ryan Beaven",
         "before_hash": "audio-before", "after_hash": "audio-intermediate"},
        {**base_change, "group_id": "audio-final", "changed_at": changed_at,
         "change_type": "roles_merged", "old_positions": ["Sound", "VT"], "new_positions": ["Sound/VT"],
         "old_employee_name": "Jayden-lee", "new_employee_name": "Ryan Beaven",
         "before_hash": "audio-intermediate", "after_hash": "audio-final"},
        {**base_change, "group_id": "gimbal-intermediate", "changed_at": changed_at,
         "change_type": "opened", "old_positions": ["Gimbal"], "new_positions": ["Gimbal"],
         "old_employee_name": "Alf", "new_employee_name": "TBC"},
    ]
    compacted = compact_event_changes_for_current_state(matamata_changes, [
        {"position_label": "Gimbal", "employee_name": "Ryan Beaven"},
        {"position_label": "Sound/VT", "employee_name": "Ryan Beaven"},
    ])
    if {row["group_id"] for row in compacted} != {"gimbal-final", "audio-final"}:
        raise AssertionError(f"Same-sync intermediate history was not compacted to final state: {compacted!r}")

    # Historical groups are judged within their capture, never against crew
    # who changed later. Both independent T1 fills and the later T2 replacement
    # must remain visible.
    historical_changes = [
        {**base_change, "group_id": "t1-side", "changed_at": "2026-09-07T10:00:00+12:00",
         "change_type": "filled", "old_positions": ["Side 1"], "new_positions": ["Side 1"],
         "old_employee_name": "TBC", "new_employee_name": "Nate"},
        {**base_change, "group_id": "t1-director", "changed_at": "2026-09-07T10:00:00+12:00",
         "change_type": "filled", "old_positions": ["Director"], "new_positions": ["Director"],
         "old_employee_name": "TBC", "new_employee_name": "Luke"},
        {**base_change, "group_id": "t2-director", "changed_at": "2026-09-07T11:00:00+12:00",
         "change_type": "replacement", "old_positions": ["Director"], "new_positions": ["Director"],
         "old_employee_name": "Luke", "new_employee_name": "Grant"},
    ]
    retained_history = compact_event_changes_for_current_state(historical_changes, [
        {"position_label": "Side 1", "employee_name": "Nate"},
        {"position_label": "Director", "employee_name": "Grant"},
    ])
    if [row["group_id"] for row in retained_history] != ["t1-side", "t1-director", "t2-director"]:
        raise AssertionError(f"Later current crew erased genuine earlier history: {retained_history!r}")

    exact_event = [
        {**historical_changes[0], "changed_at": "2026-09-07T10:00:00+12:00"},
    ]
    row_history = [
        {"position_label": "Side 1", "old_employee_name": "TBC", "new_employee_name": "Nate",
         "changed_at": "2026-09-07T10:00:00+12:00"},
        {"position_label": "Side 1", "old_employee_name": "Alf", "new_employee_name": "Nate",
         "changed_at": "2026-09-06T10:00:00+12:00"},
    ]
    deduped_row_history = filter_duplicate_assignment_history(exact_event, row_history)
    if deduped_row_history != [row_history[1]]:
        raise AssertionError(f"History dedupe was not exact by change and capture: {deduped_row_history!r}")

    event_base = {"position_key": "side2", "position_label": "Side 2", "start_at": "2026-09-01T09:00:00+12:00", "end_at": "2026-09-01T17:00:00+12:00"}
    initial = _compare_event_assignments(
        [{**event_base, "identity": "open", "employee_name": "", "employee_id": None, "is_open": False}],
        [{**event_base, "identity": "employee:7", "employee_name": "Dylan Holden", "employee_id": 7, "is_open": False}],
    )
    if len(initial) != 1 or not initial[0].get("initial_population"):
        raise AssertionError(f"Initial TBC population was not classified for user-facing suppression: {initial!r}")
    replacement = _compare_event_assignments(
        [{**event_base, "identity": "employee:7", "employee_name": "Dylan Holden", "employee_id": 7, "is_open": False}],
        [{**event_base, "identity": "employee:8", "employee_name": "Nate", "employee_id": 8, "is_open": False}],
    )
    if len(replacement) != 1 or replacement[0].get("initial_population"):
        raise AssertionError(f"Actual replacement was incorrectly hidden: {replacement!r}")

    changes = [
        decorate_change(
            {
                "field_name": "end_at",
                "old_value": "2026-07-26T18:00:00+12:00",
                "new_value": "2026-07-26T18:30:00+12:00",
            }
        ),
        decorate_change(
            {
                "field_name": "start_at",
                "old_value": "2026-07-26T09:00:00+12:00",
                "new_value": "2026-07-26T09:30:00+12:00",
            }
        ),
    ]
    if build_shift_change_summary(changes) != "Start 09:00 → 09:30 · Finish 18:00 → 18:30":
        raise AssertionError(f"Personal change summary was not compact: {changes!r}")
    if [(change["field_label"], change["old_display"], change["new_display"]) for change in changes] != [
        ("Finish time", "18:00", "18:30"),
        ("Start time", "09:00", "09:30"),
    ]:
        raise AssertionError(f"Expanded personal changes were not compact: {changes!r}")

    upsert_travel_route(
        origin_label="Office / Clow Place",
        destination_label="Te Aroha",
        travel_minutes=60,
        also_reverse=True,
    )
    calculated_shift = {
        "date": "2026-07-26",
        "track_label": "Te Aroha",
        "source_code": "T-Te Aroha",
        "start_at": "2026-07-26T09:30:00+12:00",
        "end_at": "2026-07-26T18:30:00+12:00",
        "start_label": "09:30",
        "end_label": "18:30",
        "time_range": "09:30-18:30",
        "raw_hours": 10.0,
        "raw_label": "10h",
        "paid_hours": 10.0,
        "paid_label": "10h",
        "break_minutes": 0,
        "role_segments": [],
        "description_lines": lines,
        "roster_summary": parse_roster_summary(
            ["Office 8.30am", "On track 9.30am", "8 races 12.10pm | 4.35pm"]
        ),
    }
    apply_timing_math(calculated_shift)
    if calculated_shift["display_window"] != {
        "source": "roster",
        "start_label": "09:30",
        "end_label": "18:30",
        "hours": 10.0,
        "hours_label": "10h",
        "time_range": "09:30–18:30",
    }:
        raise AssertionError(f"Primary roster display window was replaced by race-day calculation: {calculated_shift!r}")
    if calculated_shift["timing_math"]["race_day"].get("start_label") != "08:30":
        raise AssertionError("Race-day calculation was removed instead of remaining supplemental evidence.")

    roster_shift = {
        **calculated_shift,
        "start_label": "09:30",
        "end_label": "18:30",
        "time_range": "09:30-18:30",
        "raw_hours": 9.0,
        "raw_label": "9h",
        "paid_hours": 9.0,
        "paid_label": "9h",
        "roster_summary": parse_roster_summary(["Office 9.30am"]),
    }
    apply_timing_math(roster_shift)
    if roster_shift["display_window"] != {
        "source": "roster",
        "start_label": "09:30",
        "end_label": "18:30",
        "hours": 9.0,
        "hours_label": "9h",
        "time_range": "09:30–18:30",
    }:
        raise AssertionError(f"Roster-only display window mixed sources: {roster_shift!r}")

    upsert_travel_route(
        origin_label="Office / Clow Place",
        destination_label="Ruakaka",
        travel_minutes=300,
        also_reverse=True,
    )
    derived_route_shift = {
        **roster_shift,
        "date": "2026-09-02",
        "track_label": "Ruakaka",
        "source_code": "T-Ruakaka",
        "start_at": "2026-09-02T09:00:00+12:00",
        "end_at": "2026-09-02T22:00:00+12:00",
        "start_label": "09:00",
        "end_label": "22:00",
        "time_range": "09:00-22:00",
        "raw_hours": 13.0,
        "raw_label": "13h",
        "paid_hours": 13.0,
        "paid_label": "13h",
        "description_lines": ["On track 10:00", "8 races 12:00 | 16:30"],
        "roster_summary": parse_roster_summary(["On track 10:00", "8 races 12:00 | 16:30"]),
    }
    apply_timing_math(derived_route_shift)
    if (
        derived_route_shift["display_start_label"] != "09:00"
        or derived_route_shift["display_hours_label"] != "13h"
        or shift_hours_value(derived_route_shift) != 13.0
        or derived_route_shift["timing_math"]["race_day"].get("start_label") != "05:00"
    ):
        raise AssertionError(f"Learned 300-minute route changed the primary Deputy roster window: {derived_route_shift!r}")
    original_fetch = main_module.fetch_shifts_between
    main_module.fetch_shifts_between = lambda *_args, **_kwargs: [{
        "date": "2026-08-14",
        "title": "[Travel] Travel then Overnighter",
        "description": travel_note,
        "location": "Travel",
        "start_at": "2026-08-14T12:00:00+12:00",
        "end_at": "2026-08-14T17:00:00+12:00",
    }]
    try:
        overnight_shift = {
            **roster_shift,
            "owner_user_id": 1,
            "date": "2026-08-15",
            "track_label": "Ruakaka",
            "source_code": "T-Ruakaka",
            "start_at": "2026-08-15T09:00:00+12:00",
            "end_at": "2026-08-15T18:00:00+12:00",
            "start_label": "09:00",
            "end_label": "18:00",
            "time_range": "09:00-18:00",
            "raw_hours": 9.0,
            "raw_label": "9h",
            "paid_hours": 9.0,
            "paid_label": "9h",
            "description_lines": ["On track 09:30", "8 races 12:00 | 16:30"],
            "roster_summary": parse_roster_summary(["On track 09:30", "8 races 12:00 | 16:30"]),
        }
        apply_timing_math(overnight_shift)
    finally:
        main_module.fetch_shifts_between = original_fetch
    if overnight_shift["display_start_label"] == "04:30" or overnight_shift["display_hours"] != 9.0:
        raise AssertionError(f"Previous-day overnight travel still invented a five-hour office outbound leg: {overnight_shift!r}")
    race_day = overnight_shift["timing_math"]["race_day"]
    if race_day.get("available"):
        raise AssertionError(f"Unknown hotel departure should remain TBC instead of becoming a calculated office start: {race_day!r}")
    if get_travel_route("Ruakaka", "Office / Clow Place") is None:
        raise AssertionError("Suppressing the overnight outbound leg removed the valid return route.")

    print("note interpretation smoke ok")


if __name__ == "__main__":
    main()
