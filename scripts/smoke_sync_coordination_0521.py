from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    sys.path.insert(0, str(ROOT))
    temp_dir = Path(tempfile.mkdtemp(prefix="deputy-sync-coordination-"))
    os.environ.update(
        DATA_DIR=str(temp_dir),
        DB_PATH=str(temp_dir / "sync.sqlite3"),
        APP_SECRET_KEY="sync-coordination-smoke",
        TZ="Pacific/Auckland",
        DEPUTY_WEB_URL="https://example.test",
        DEPUTY_LOGIN_EMAIL="fixture@example.test",
        DEPUTY_LOGIN_PASSWORD="fixture-password",
    )

    from app.auth import _add_sync_notice
    from app.config import get_settings
    from app.database import (
        create_sync_generation,
        fetch_personal_assignment_evidence_for_date,
        get_due_user_syncs,
        get_connection,
        get_user_sync_state,
        init_db,
        list_syncable_app_users,
        mark_sync_generation_member,
        recover_incomplete_sync_generations,
        save_deputy_web_capture_diagnostic,
        save_deputy_web_schedule,
    )
    from app.deputy_web import (
        _login_page_state,
        _is_successful_personal_shift_response,
        _personal_endpoint_forbidden,
        _personal_expansion_start,
        shared_capture_qualification,
    )
    import app.scheduler as scheduler

    init_db()
    settings = get_settings()
    now = datetime.now(settings.timezone).replace(microsecond=0)
    future = (now + timedelta(days=14)).date().isoformat()
    with get_connection() as conn:
        for user_id, name in ((1, "Ordinary"), (2, "Proven manager")):
            conn.execute(
                """INSERT INTO app_users
                   (id,deputy_email,display_name,pin_hash,deputy_web_url,is_admin,is_active,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,1,?,?)""",
                (
                    user_id,
                    f"user{user_id}@example.test",
                    name,
                    "x",
                    "https://example.test",
                    1 if user_id == 2 else 0,
                    now.isoformat(),
                    now.isoformat(),
                ),
            )

    # A forbidden response is terminal for equivalent weekly personal queries.
    attempts = 0
    for status in [403] + ([200] * 13):
        attempts += 1
        if _personal_endpoint_forbidden(status):
            break
    assert attempts == 1
    assert _personal_endpoint_forbidden(401)
    assert not _personal_endpoint_forbidden(500)
    assert _is_successful_personal_shift_response(200, {"success": True, "data": []})
    assert _is_successful_personal_shift_response(200, {"success": True, "data": [{"id": 1}]})
    assert not _is_successful_personal_shift_response(403, {"success": False, "data": []})
    page_start = now.replace(hour=0, minute=0, second=0)
    page_end = page_start + timedelta(days=6, hours=23, minutes=59, seconds=59)
    expansion_start = _personal_expansion_start(
        now - timedelta(days=7), [(page_start, page_end)]
    )
    assert expansion_start == (page_end + timedelta(seconds=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    assert expansion_start > page_end
    assert _login_page_state("https://sso.example.test/authorize", "", email_visible=False, password_visible=False) == "redirecting"
    assert _login_page_state("https://example.test/login", "Verification code", email_visible=False, password_visible=False) == "mfa_or_sso"
    assert _login_page_state("https://example.test/app", "", email_visible=False, password_visible=False) == "unknown"

    personal_row = {
        "id": 91001,
        "area": 101,
        "areaName": "Director",
        "areaLocationId": 64,
        "location": 64,
        "employee": 17,
        "employeeName": "Personal One",
        "start": f"{future}T09:00:00+12:00",
        "end": f"{future}T17:00:00+12:00",
        "duration": 28800,
        "isPublished": True,
    }
    positive = {
        "captured_at": now.isoformat(),
        "authenticated_employee_id": 17,
        "areas": [{"id": 101, "name": "Director", "locationId": 64}],
        "locations": [{"id": 64, "name": "T-Cambridge"}],
        "extracted_shifts": [personal_row],
        "own_roster_coverage": [{
            "start_date": future,
            "end_date": future,
            "status": "complete",
            "records_returned": 1,
            "pagination_complete": True,
            "known_shift_ids_checked": True,
        }],
        "extracted_schedule_shifts": [],
        "schedule_coverage": [],
    }
    save_deputy_web_schedule(positive, owner_user_id=1)
    partial = {
        **positive,
        "captured_at": (now + timedelta(minutes=1)).isoformat(),
        "extracted_shifts": [],
        "own_roster_coverage": [{
            "start_date": future,
            "end_date": future,
            "status": "failed",
            "records_returned": 0,
            "pagination_complete": False,
            "known_shift_ids_checked": False,
            "note": "HTTP 403",
        }],
    }
    save_deputy_web_schedule(partial, owner_user_id=1)
    evidence = fetch_personal_assignment_evidence_for_date(future)
    user_one = [row for row in evidence if int(row["owner_user_id"]) == 1]
    user_two = [row for row in evidence if int(row["owner_user_id"]) == 2]
    assert len(user_one) == 1 and user_one[0]["status"] == "confirmed"
    assert user_two == []

    healthy_shared_payload = {
        "capture_scope": "shared_and_personal",
        "shared_capture_success": True,
        "native_schedule_shift_ids": [1],
        "shared_capture_expected_windows": [
            {"start_date": "2026-09-01", "end_date": "2026-09-07"},
        ],
        "native_capture_expected_windows": [
            {"start_date": "2026-09-01", "end_date": "2026-09-07"},
        ],
        "management_schedule_coverage": [{"start_date": "2026-09-01", "end_date": "2026-09-07", "status": "complete", "row_count": 1}],
        "direct_schedule_coverage": [{"start_date": "2026-09-01", "end_date": "2026-09-07", "status": "complete"}],
        "travel_schedule_coverage": [{"start_date": "2026-09-01", "end_date": "2026-09-07", "status": "complete"}],
        "own_roster_coverage": [{"status": "partial", "records_returned": 1}],
        "personal_capture_success": True,
    }
    assert scheduler._combined_sync_status({}, {
        "status": "ok", "payload": healthy_shared_payload,
    }) == "ok"
    shared_reuse_message = scheduler.sync_summary_message({
        "status": "ok", "calendar": {}, "web": {
            "status": "ok", "shared_capture_reused": True,
            "saved_own_shift_rows": 0, "saved_schedule_rows": 0,
        },
    })
    assert "Personal roster: refreshed." in shared_reuse_message
    assert "Shared crew schedule: reused from a fresh shared capture." in shared_reuse_message
    assert "0 schedule rows" not in shared_reuse_message
    assert scheduler._combined_sync_status({}, {
        "status": "ok",
        "shared_capture_reused": True,
        "payload": {
            "capture_scope": "personal_only",
            "own_roster_coverage": [{"status": "partial", "records_returned": 2}],
            "personal_capture_success": True,
        },
    }) == "ok"
    assert scheduler._combined_sync_status({}, {
        "status": "ok",
        "shared_capture_reused": True,
        "payload": {
            "capture_scope": "personal_only",
            "own_roster_coverage": [{"status": "complete", "records_returned": 0}],
            "personal_capture_success": True,
        },
    }) == "ok"
    useful_partial = {
        "status": "ok",
        "shared_capture_reused": True,
        "payload": {
            "capture_scope": "personal_only",
            "own_roster_coverage": [{"status": "failed", "note": "HTTP 403"}],
            "personal_capture_success": False,
        },
    }
    assert scheduler._combined_sync_status({}, useful_partial) == "partial"
    partial_message = scheduler.sync_summary_message({
        "status": "partial", "calendar": {}, "web": useful_partial,
    })
    assert "Roster sync incomplete; some Deputy data could not be refreshed." in partial_message
    assert "personal Deputy checks" not in partial_message
    assert "Shared crew schedule: reused from a fresh shared capture." in partial_message
    assert "Personal roster: refreshed." not in partial_message
    assert scheduler._combined_sync_status({}, {
        "status": "ok",
        "payload": {
            **healthy_shared_payload,
            "shared_capture_success": False,
            "management_schedule_coverage": [{"status": "partial", "row_count": 1}],
        },
    }) == "partial"

    direct_after_native_403 = {
        "capture_scope": "shared_and_personal",
        "native_schedule_shift_ids": [],
        "management_schedule_coverage": [{"start_date": "2026-09-01", "end_date": "2026-09-07", "status": "partial", "row_count": 0}],
        "native_endpoint_status": "forbidden",
        "direct_schedule_shift_ids": [42],
        "shared_capture_expected_windows": [
            {"start_date": "2026-09-01", "end_date": "2026-09-07"},
        ],
        "direct_schedule_coverage": [{"start_date": "2026-09-01", "end_date": "2026-09-07", "status": "complete", "row_count": 1}],
        "travel_schedule_coverage": [{"start_date": "2026-09-01", "end_date": "2026-09-07", "status": "complete", "row_count": 0}],
    }
    assert shared_capture_qualification(direct_after_native_403) == "direct"
    assert scheduler._payload_has_successful_shared_capture(direct_after_native_403)
    assert scheduler._combined_sync_status({}, {"status": "ok", "payload": direct_after_native_403}) == "ok"
    native_complete_direct_partial = {
        "native_schedule_shift_ids": [1],
        "management_schedule_coverage": [{"start_date": "2026-09-01", "end_date": "2026-09-07", "status": "complete", "row_count": 1}],
        "direct_schedule_coverage": [{"start_date": "2026-09-01", "end_date": "2026-09-07", "status": "partial"}],
        "travel_schedule_coverage": [{"start_date": "2026-09-01", "end_date": "2026-09-07", "status": "complete"}],
    }
    assert not shared_capture_qualification(native_complete_direct_partial)
    unavailable_travel = {**direct_after_native_403, "travel_schedule_coverage": [{"start_date": "2026-09-01", "end_date": "2026-09-07", "status": "unavailable"}]}
    assert not shared_capture_qualification(unavailable_travel)
    missing_week = {**direct_after_native_403, "travel_schedule_coverage": [{"start_date": "2026-09-08", "end_date": "2026-09-14", "status": "complete"}]}
    assert not shared_capture_qualification(missing_week)
    scope_start = datetime(2026, 9, 1).date()
    nine_week_scope = [
        {
            "start_date": (scope_start + timedelta(days=week * 7)).isoformat(),
            "end_date": (scope_start + timedelta(days=week * 7 + 6)).isoformat(),
        }
        for week in range(9)
    ]
    # A single successful direct/Travel week cannot stand in for the requested scope.
    one_of_nine = {
        **direct_after_native_403,
        "shared_capture_expected_windows": nine_week_scope,
    }
    assert not shared_capture_qualification(one_of_nine)
    all_nine = {
        **one_of_nine,
        "direct_schedule_coverage": [
            {**window, "status": "complete"} for window in nine_week_scope
        ],
        "travel_schedule_coverage": [
            {**window, "status": "complete"} for window in nine_week_scope
        ],
    }
    assert shared_capture_qualification(all_nine) == "direct"
    assert not shared_capture_qualification({
        **all_nine,
        "travel_schedule_coverage": all_nine["travel_schedule_coverage"][:-1],
    })
    assert not shared_capture_qualification({
        **all_nine,
        "direct_schedule_coverage": [
            *all_nine["direct_schedule_coverage"],
            all_nine["direct_schedule_coverage"][-1],
        ],
    })
    assert scheduler._combined_sync_status({}, {"status": "login_failed", "payload": {}}) == "error"
    assert scheduler._combined_sync_status({}, {
        "status": "ok",
        "shared_capture_reused": False,
        "payload": {"capture_scope": "personal_only", "own_roster_coverage": []},
    }) == "error"

    partial_shared = {
        "capture_scope": "shared_and_personal",
        "shared_capture_success": True,
        "native_schedule_shift_ids": [1, 2],
        "management_schedule_coverage": [
            {"start_date": "2026-09-01", "end_date": "2026-09-07", "status": "complete", "row_count": 100},
            {"start_date": "2026-09-08", "end_date": "2026-09-14", "status": "partial", "row_count": 0},
        ],
        "direct_schedule_coverage": [{"start_date": "2026-09-01", "end_date": "2026-09-07", "status": "complete"}],
        "travel_schedule_coverage": [{"start_date": "2026-09-01", "end_date": "2026-09-07", "status": "partial"}],
    }
    assert not scheduler._payload_has_successful_shared_capture(partial_shared), (
        "One successful native week must not hide incomplete required shared coverage, "
        "when Travel coverage is incomplete."
    )

    notice_user = {
        "has_deputy_credentials": True,
        "last_sync_status": "partial",
        "last_sync_at": now.isoformat(),
        "sync_in_progress": 0,
    }
    _add_sync_notice(notice_user)
    assert notice_user["sync_notice_text"] == "Roster sync incomplete · some Deputy data could not be refreshed"

    proof_payload = {
        "capture_scope": "shared_and_personal",
        "shared_capture_success": True,
        "native_schedule_shift_ids": list(range(100)),
        "native_capture_expected_windows": [
            {"start_date": "2026-09-01", "end_date": "2026-09-07"},
        ],
        "management_schedule_coverage": [{"start_date": "2026-09-01", "end_date": "2026-09-07", "status": "complete", "row_count": 100}],
    }
    save_deputy_web_capture_diagnostic(
        owner_user_id=2,
        captured_at=now.isoformat(),
        status="ok",
        message="fixture",
        payload=json.dumps(proof_payload),
    )
    users = [{"id": 1}, {"id": 2}]
    assert [int(user["id"]) for user in scheduler._ordered_syncable_users(users)] == [2, 1]
    assert scheduler._shared_capture_after(users, (now - timedelta(minutes=1)).isoformat())
    for offset, status, payload in (
        (10, "ok", {"capture_scope": "personal_only", "shared_capture_success": False}),
        (20, "login_failed", {"capture_scope": "personal_only", "shared_capture_success": False}),
    ):
        save_deputy_web_capture_diagnostic(
            owner_user_id=2,
            captured_at=(now + timedelta(minutes=offset)).isoformat(),
            status=status,
            message="newer unrelated personal diagnostic",
            payload=json.dumps(payload),
        )
        assert scheduler._shared_capture_after(users, (now - timedelta(minutes=1)).isoformat()), (
            "A newer personal-only/error diagnostic hid the earlier valid shared proof."
        )
        assert [int(user["id"]) for user in scheduler._ordered_syncable_users(users)] == [2, 1]
    assert not scheduler._shared_capture_after(users, (now + timedelta(minutes=1)).isoformat())

    # A qualifying capture before the configured daily target does not satisfy
    # that day. Partial shared and personal-only captures after it do not either.
    target_settings = SimpleNamespace(
        timezone=ZoneInfo("Pacific/Auckland"), sync_at_hour=5,
        user_sync_stagger_minutes=5, user_sync_jitter_minutes=0,
    )
    target_day = now.date() + timedelta(days=1)
    target_at = datetime.combine(target_day, datetime.min.time(), tzinfo=target_settings.timezone).replace(hour=5)
    for captured_at, status, payload in (
        (target_at - timedelta(minutes=10), "ok", proof_payload),
        (target_at + timedelta(minutes=2), "ok", partial_shared),
        (target_at + timedelta(minutes=3), "ok", {
            "capture_scope": "personal_only", "personal_capture_success": True,
        }),
    ):
        save_deputy_web_capture_diagnostic(
            owner_user_id=1, captured_at=captured_at.isoformat(), status=status,
            message="daily target fixture", payload=json.dumps(payload),
        )
    assert not scheduler._daily_shared_target_satisfied(
        target_settings, users, target_at + timedelta(hours=1)
    )
    save_deputy_web_capture_diagnostic(
        owner_user_id=1, captured_at=(target_at + timedelta(minutes=5)).isoformat(),
        status="ok", message="post-target shared fixture", payload=json.dumps(proof_payload),
    )
    assert scheduler._daily_shared_target_satisfied(
        target_settings, users, target_at + timedelta(hours=1)
    )

    # The watchdog waits for an overlapping generation, plans one idempotent
    # catch-up after it finishes without post-target proof, and does nothing
    # after either the overlap or a restart-time pass finds qualifying proof.
    original_daily = {
        name: getattr(scheduler, name)
        for name in (
            "_daily_shared_target_satisfied",
            "active_scheduled_sync_generation",
            "plan_staggered_user_syncs",
            "list_syncable_app_users",
            "daily_shared_retry_state",
        )
    }
    daily_plans: list[tuple[str, datetime]] = []
    try:
        scheduler.list_syncable_app_users = lambda: users
        scheduler._daily_shared_target_satisfied = lambda *_args, **_kwargs: False
        scheduler.active_scheduled_sync_generation = lambda: {"id": 77}
        scheduler.plan_staggered_user_syncs = lambda _settings, *, reason, start_at=None: (
            daily_plans.append((reason, start_at)) or {"planned": 2, "reason": reason}
        )
        retry_attempts = 0
        retry_finished_at = target_at.isoformat()
        scheduler.daily_shared_retry_state = lambda _since: {
            "attempts": retry_attempts,
            "last_finished_at": retry_finished_at,
        }
        overlap = scheduler.ensure_daily_sync(target_settings, target_at)
        assert overlap["coalesced"] is True and daily_plans == []

        scheduler._daily_shared_target_satisfied = lambda *_args, **_kwargs: True
        satisfied = scheduler.ensure_daily_sync(target_settings, target_at + timedelta(minutes=5))
        assert satisfied["satisfied"] is True and daily_plans == []

        scheduler._daily_shared_target_satisfied = lambda *_args, **_kwargs: False
        scheduler.active_scheduled_sync_generation = lambda: None
        normal_daily = scheduler.ensure_daily_sync(target_settings, target_at)
        assert normal_daily["planned"] == 2
        assert daily_plans == [("daily-catchup", target_at)]

        daily_plans.clear()
        retry_attempts = 1
        catchup = scheduler.ensure_daily_sync(target_settings, target_at + timedelta(minutes=10))
        assert catchup["reason"] == "daily shared recovery pending"
        assert daily_plans == []

        restart = scheduler.ensure_daily_sync(target_settings, target_at + timedelta(minutes=15))
        assert restart["planned"] == 2
        assert daily_plans == [("daily-catchup", target_at + timedelta(minutes=15))]

        daily_plans.clear()
        retry_attempts = 3
        assert scheduler.ensure_daily_sync(target_settings, target_at + timedelta(hours=1))["reason"] == "daily shared recovery limit reached"
        assert daily_plans == []

        daily_plans.clear()
        scheduler._daily_shared_target_satisfied = lambda *_args, **_kwargs: True
        scheduler.ensure_daily_sync(target_settings, target_at + timedelta(hours=2))
        scheduler.ensure_daily_sync(target_settings, target_at + timedelta(hours=3))
        assert daily_plans == []
    finally:
        for name, value in original_daily.items():
            setattr(scheduler, name, value)

    # One generation performs one shared pass, but every member gets its own
    # authenticated personal refresh.
    original = {
        name: getattr(scheduler, name)
        for name in (
            "_now",
            "get_due_user_syncs",
            "active_sync_generation_for_user",
            "claim_sync_generation_member",
            "mark_user_sync_started",
            "sync_roster_sources",
            "mark_user_sync_finished",
            "mark_sync_generation_member",
            "list_syncable_app_users",
            "_shared_capture_after",
            "generation_shared_refresh_attempted",
        )
    }
    calls: list[tuple[int, bool, bool, bool]] = []
    shared_done = False
    shared_attempted = False
    fake_users = [{"id": 2}, {"id": 1}]
    try:
        # Stay before this fixture's 23:00 target. Otherwise the daily
        # watchdog persists a second generation for the simulated members.
        scheduler._now = lambda _settings: now.replace(hour=12, minute=0, second=0)
        scheduler.get_due_user_syncs = lambda _now, limit=1: fake_users[:limit]
        scheduler.active_sync_generation_for_user = lambda user_id: {
            "generation_id": 88,
            "created_at": now.isoformat(),
            "status": "pending",
        }
        scheduler.claim_sync_generation_member = lambda *_args: True
        scheduler.mark_user_sync_started = lambda *_args: True
        scheduler.mark_user_sync_finished = lambda *_args, **_kwargs: None
        scheduler.mark_sync_generation_member = lambda *_args, **_kwargs: True
        scheduler.list_syncable_app_users = lambda: fake_users

        def shared_after(_users: list[object], _since: str) -> bool:
            return shared_done

        def fake_sync(_settings: object, user_id: int | None = None, *, include_shared: bool | None = None, shared_reused: bool = False, shared_deferred: bool = False, shared_attempted_hook: object | None = None) -> dict[str, object]:
            nonlocal shared_done, shared_attempted
            calls.append((int(user_id or 0), bool(include_shared), shared_reused, shared_deferred))
            if include_shared:
                if callable(shared_attempted_hook): shared_attempted_hook()
                shared_attempted = True
                shared_done = True
            return {"status": "partial", "calendar": {}, "web": {}}

        scheduler._shared_capture_after = shared_after
        scheduler.generation_shared_refresh_attempted = lambda *_args: shared_attempted
        scheduler.sync_roster_sources = fake_sync
        fake_settings = SimpleNamespace(
            timezone=ZoneInfo("Pacific/Auckland"),
            user_sync_batch_size=2,
            user_sync_stagger_minutes=7,
            user_sync_jitter_minutes=0,
            sync_at_hour=23,
        )
        result = scheduler.run_due_user_syncs(fake_settings)
        assert result["count"] == 2
        assert calls == [(2, True, False, False), (1, False, True, False)]
        assert {user_id for user_id, _shared, _reused, _deferred in calls} == {1, 2}

        # When the first account cannot prove shared acquisition, the next
        # member retains its personal refresh while the next persisted recovery
        # generation (not another account in this generation) owns shared retry.
        calls.clear()
        shared_done = False
        shared_attempted = False
        def failed_shared_sync(_settings: object, user_id: int | None = None, *, include_shared: bool | None = None, shared_reused: bool = False, shared_deferred: bool = False, shared_attempted_hook: object | None = None) -> dict[str, object]:
            nonlocal shared_attempted
            calls.append((int(user_id or 0), bool(include_shared), shared_reused, shared_deferred))
            if include_shared:
                if callable(shared_attempted_hook): shared_attempted_hook()
                shared_attempted = True
            return {"status": "partial", "calendar": {}, "web": {}}
        scheduler.sync_roster_sources = failed_shared_sync
        scheduler._shared_capture_after = lambda _users, _since: False
        scheduler.run_due_user_syncs(fake_settings)
        assert calls == [(2, True, False, False), (1, False, False, True)]
    finally:
        for name, value in original.items():
            setattr(scheduler, name, value)

    # A manual user refresh reuses fresh shared evidence and stays personal-only.
    original_settings_for_user = scheduler.settings_for_user
    original_web = scheduler.sync_deputy_web_schedule
    original_log = scheduler.write_sync_log
    original_users = scheduler.list_syncable_app_users
    manual_calls: list[tuple[int | None, bool, bool]] = []
    try:
        scheduler.list_syncable_app_users = lambda: users
        scheduler.settings_for_user = lambda _user_id, base: base
        scheduler.write_sync_log = lambda _entry: None

        def fake_web(_settings: object, owner_user_id: int | None = None, *, include_shared: bool = True, include_personal: bool = True) -> dict[str, object]:
            manual_calls.append((owner_user_id, include_shared, include_personal))
            return {
                "status": "ok",
                "message": "fixture",
                "saved_own_shift_rows": 1,
                "saved_schedule_rows": 0,
                "payload": {
                    "capture_scope": "personal_only",
                    "own_roster_coverage": [{"status": "partial"}],
                    "personal_capture_success": True,
                },
            }

        scheduler.sync_deputy_web_schedule = fake_web
        fake_settings = SimpleNamespace(
            timezone=ZoneInfo("Pacific/Auckland"),
            deputy_ical_url="",
        )
        manual = scheduler.sync_roster_sources(fake_settings, user_id=1)
        assert manual["status"] == "ok"
        assert manual_calls == [(1, False, True)]
        assert scheduler._deputy_capture_lock.acquire(blocking=False)
        try:
            overlapping = scheduler.sync_roster_sources(fake_settings, user_id=1, include_shared=False)
        finally:
            scheduler._deputy_capture_lock.release()
        assert overlapping["web"]["status"] == "skipped"
        assert overlapping["status"] == "partial", "A skipped Deputy capture cannot be reported as successful via iCal."
        assert manual_calls == [(1, False, True)], "A second browser capture must not overlap the first."
    finally:
        scheduler.list_syncable_app_users = original_users
        scheduler.settings_for_user = original_settings_for_user
        scheduler.sync_deputy_web_schedule = original_web
        scheduler.write_sync_log = original_log

    generation_id = create_sync_generation("partial-fixture", [(1, now.isoformat())], now.isoformat())
    with sqlite3.connect(settings.db_path) as conn:
        conn.execute(
            "UPDATE sync_generation_members SET status='running' WHERE generation_id=? AND user_id=1",
            (generation_id,),
        )
    assert mark_sync_generation_member(generation_id, 1, "partial", now.isoformat(), "limited")
    with get_connection() as conn:
        member = conn.execute(
            "SELECT status FROM sync_generation_members WHERE generation_id=? AND user_id=1",
            (generation_id,),
        ).fetchone()
        generation = conn.execute("SELECT status FROM sync_generations WHERE id=?", (generation_id,)).fetchone()
    assert member["status"] == "partial" and generation["status"] == "complete"

    # The five-minute runner is also the daily-target watchdog.
    original_ensure = scheduler.ensure_daily_sync
    original_due = scheduler.get_due_user_syncs
    watchdog_calls: list[object] = []
    try:
        scheduler.ensure_daily_sync = lambda current: watchdog_calls.append(current) or {"satisfied": True}
        scheduler.get_due_user_syncs = lambda *_args, **_kwargs: []
        runner_settings = SimpleNamespace(
            timezone=ZoneInfo("Pacific/Auckland"), user_sync_batch_size=1,
        )
        assert scheduler.run_due_user_syncs(runner_settings)["ran"] is False
        assert watchdog_calls == [runner_settings]
    finally:
        scheduler.ensure_daily_sync = original_ensure
        scheduler.get_due_user_syncs = original_due

    # Production-scale lifecycle: six credentialled accounts are one persisted
    # batch-one generation. A seventh account without saved credentials is not
    # a generation member or a failed sync.
    with get_connection() as conn:
        for user_id in range(10, 17):
            conn.execute(
                """INSERT INTO app_users(id,deputy_email,display_name,pin_hash,deputy_web_url,is_active,created_at,updated_at)
                   VALUES(?,?,?,?,?,1,?,?)""",
                (user_id, f"scale{user_id}@example.test", f"Scale {user_id}", "x", "https://example.test", now.isoformat(), now.isoformat()),
            )
            if user_id != 16:
                conn.execute(
                    """INSERT INTO deputy_user_secrets(user_id,encrypted_email,encrypted_password,encrypted_ical_url,encrypted_session_json,updated_at)
                       VALUES(?,?,?,'','',?)""",
                    (user_id, "fixture", "fixture", now.isoformat()),
                )
    scale_users = [row for row in list_syncable_app_users() if 10 <= int(row["id"]) <= 16]
    assert [int(row["id"]) for row in scale_users] == [10, 11, 12, 13, 14, 15]
    scale_settings = SimpleNamespace(timezone=ZoneInfo("Pacific/Auckland"), user_sync_batch_size=1, user_sync_stagger_minutes=10, user_sync_jitter_minutes=0, sync_at_hour=23)
    original_scale = {name: getattr(scheduler, name) for name in ("ensure_daily_sync", "sync_roster_sources", "_shared_capture_after", "_now")}
    try:
        run_at = now + timedelta(days=30)
        clock = run_at
        scheduler._now = lambda _settings: clock
        scheduler.ensure_daily_sync = lambda _settings: {"planned": 0, "reason": "fixture"}
        calls: list[tuple[int, bool, bool]] = []
        shared_ready = False
        def scale_shared_after(_users: list[object], _since: str) -> bool:
            return shared_ready
        def scale_sync(_settings: object, user_id: int | None = None, *, include_shared: bool | None = None, shared_reused: bool = False, shared_deferred: bool = False, shared_attempted_hook: object | None = None) -> dict[str, object]:
            nonlocal shared_ready
            calls.append((int(user_id or 0), bool(include_shared), shared_reused))
            if include_shared:
                shared_ready = True
            return {"status": "ok", "calendar": {}, "web": {"status": "ok", "shared_capture_reused": shared_reused}}
        scheduler._shared_capture_after = scale_shared_after
        scheduler.sync_roster_sources = scale_sync
        plan = scheduler.plan_staggered_user_syncs(scale_settings, reason="six-user-fixture", start_at=run_at)
        assert plan["planned"] == 6 and plan["stagger_minutes"] == 10
        clock = run_at + timedelta(hours=1)
        for _ in range(6):
            assert scheduler.run_due_user_syncs(scale_settings)["count"] == 1
        assert calls == [(10, True, False), *((user_id, False, True) for user_id in range(11, 16))]
        with get_connection() as conn:
            members = conn.execute("SELECT user_id,status FROM sync_generation_members WHERE generation_id=? ORDER BY user_id", (plan["generation_id"],)).fetchall()
        assert [(int(row["user_id"]), row["status"]) for row in members] == [(user_id, "success") for user_id in range(10, 16)]
        for user_id in range(10, 16):
            state = get_user_sync_state(user_id)
            assert state and state["last_sync_at"] and int(state["sync_in_progress"] or 0) == 0 and not state["next_sync_after"]
        calls.clear(); shared_ready = False
        restart_at = clock + timedelta(days=1)
        clock = restart_at
        restart_plan = scheduler.plan_staggered_user_syncs(scale_settings, reason="six-user-restart", start_at=restart_at)
        clock = restart_at + timedelta(hours=1)
        for _ in range(2):
            assert scheduler.run_due_user_syncs(scale_settings)["count"] == 1
        assert recover_incomplete_sync_generations((restart_at + timedelta(minutes=1)).isoformat()) == 0
        assert len(get_due_user_syncs(clock.isoformat(), limit=10)) == 4
        for _ in range(4):
            assert scheduler.run_due_user_syncs(scale_settings)["count"] == 1
        with get_connection() as conn:
            pending = conn.execute("SELECT COUNT(*) FROM sync_generation_members WHERE generation_id=? AND status='pending'", (restart_plan["generation_id"],)).fetchone()[0]
        assert pending == 0
    finally:
        for name, value in original_scale.items():
            setattr(scheduler, name, value)

    print("0.5.23 daily sync and personal health smoke passed")


if __name__ == "__main__":
    main()
