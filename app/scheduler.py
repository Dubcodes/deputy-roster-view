from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

from .config import Settings, get_settings
from .database import (
    active_sync_generation_for_user,
    active_scheduled_sync_generation,
    claim_sync_generation_member,
    create_sync_generation,
    daily_shared_retry_state,
    generation_shared_refresh_attempted,
    mark_generation_shared_refresh_attempted,
    get_calendar_url,
    get_due_user_syncs,
    get_recent_deputy_web_captures_for_user,
    get_next_upcoming_shift,
    has_deputy_schedule_changes_for_date,
    list_syncable_app_users,
    mark_user_sync_finished,
    mark_user_sync_started,
    mark_sync_generation_member,
    set_user_next_sync,
    write_sync_log,
)
from .deputy_web import shared_capture_qualification, sync_deputy_web_schedule
from .planning_calendar import (
    queue_love_racing_after_roster_sync,
    refresh_planning_calendar,
    refresh_upcoming_race_times,
)
from .sync_ics import sync_deputy_calendar
from .track_maps import refresh_track_maps_if_due
from .notifications import run_notification_pass
from .user_credentials import settings_for_user
from .backup_service import create_backup
from .version import APP_BUILD, APP_VERSION


_scheduler: BackgroundScheduler | None = None
_last_pre_shift_keys: set[str] = set()
_user_sync_runner_lock = threading.Lock()
_sync_generation_plan_lock = threading.Lock()
_deputy_capture_lock = threading.Lock()
SHARED_CAPTURE_FRESH_MINUTES = 90
DAILY_SHARED_MAX_ATTEMPTS = 3


def _now(settings: Settings) -> datetime:
    return datetime.now(settings.timezone).replace(microsecond=0)


def _capture_payload(row: object) -> dict[str, object]:
    if row is None:
        return {}
    try:
        value = row["payload"]  # type: ignore[index]
    except (KeyError, TypeError):
        return {}
    try:
        payload = json.loads(str(value or ""))
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _payload_has_successful_shared_capture(payload: dict[str, object]) -> bool:
    return bool(shared_capture_qualification(payload))


def _latest_successful_shared_capture_for_user(user_id: int) -> object | None:
    for row in get_recent_deputy_web_captures_for_user(user_id):
        if str(row["status"] or "") != "ok":
            continue
        payload = _capture_payload(row)
        if str(payload.get("capture_scope") or "") == "personal_only":
            continue
        if _payload_has_successful_shared_capture(payload):
            return row
    return None


def _shared_capture_after(users: list[object], since: str) -> bool:
    for user in users:
        row = _latest_successful_shared_capture_for_user(int(user["id"]))  # type: ignore[index]
        if row is None or str(row["captured_at"] or "") < since:
            continue
        return True
    return False


def _shared_proof_score(user: object) -> int:
    row = _latest_successful_shared_capture_for_user(int(user["id"]))  # type: ignore[index]
    payload = _capture_payload(row)
    source = shared_capture_qualification(payload)
    ids = payload.get(f"{source}_schedule_shift_ids") if source else []
    score = len(ids) if isinstance(ids, list) else 0
    if not _payload_has_successful_shared_capture(payload):
        score = 0
    return score


def _ordered_syncable_users(users: list[object]) -> list[object]:
    return sorted(
        users,
        key=lambda user: (
            -_shared_proof_score(user),
            int(user["id"]),  # type: ignore[index]
        ),
    )


def _shared_capture_is_fresh(settings: Settings, users: list[object] | None = None) -> bool:
    cutoff = (_now(settings) - timedelta(minutes=SHARED_CAPTURE_FRESH_MINUTES)).isoformat()
    return _shared_capture_after(list(users or list_syncable_app_users()), cutoff)


def _daily_sync_target(settings: Settings, now: datetime | None = None) -> datetime:
    current = (now or _now(settings)).astimezone(settings.timezone)
    return current.replace(hour=settings.sync_at_hour, minute=0, second=0, microsecond=0)


def _daily_shared_target_satisfied(
    settings: Settings,
    users: list[object] | None = None,
    now: datetime | None = None,
) -> bool:
    target = _daily_sync_target(settings, now)
    return _shared_capture_after(list(users or list_syncable_app_users()), target.isoformat())


def ensure_daily_sync(settings: Settings | None = None, now: datetime | None = None) -> dict[str, object]:
    settings = settings or get_settings()
    current = (now or _now(settings)).astimezone(settings.timezone).replace(microsecond=0)
    target = _daily_sync_target(settings, current)
    if current < target:
        return {"planned": 0, "reason": "daily target not due", "target": target.isoformat()}
    users = list(list_syncable_app_users())
    if not users:
        return {"planned": 0, "reason": "no users with saved Deputy credentials", "target": target.isoformat()}
    if _daily_shared_target_satisfied(settings, users, current):
        return {"planned": 0, "reason": "daily target satisfied", "target": target.isoformat(), "satisfied": True}
    retry_state = daily_shared_retry_state(target.isoformat())
    attempts = int(retry_state["attempts"] or 0)
    if attempts >= DAILY_SHARED_MAX_ATTEMPTS:
        return {"planned": 0, "reason": "daily shared recovery limit reached", "target": target.isoformat(), "attempts": attempts}
    if attempts:
        try:
            last_finished = datetime.fromisoformat(str(retry_state["last_finished_at"])).astimezone(settings.timezone)
        except (TypeError, ValueError):
            last_finished = current
        retry_at = last_finished + timedelta(minutes=15 * (2 ** (attempts - 1)))
        if current < retry_at:
            return {"planned": 0, "reason": "daily shared recovery pending", "target": target.isoformat(), "attempts": attempts, "retry_at": retry_at.isoformat()}
    existing = active_scheduled_sync_generation()
    if existing:
        return {
            "planned": 0,
            "reason": "daily target awaiting active generation",
            "target": target.isoformat(),
            "generation_id": int(existing["id"]),
            "coalesced": True,
        }
    result = plan_staggered_user_syncs(
        settings, reason="daily-catchup", start_at=current
    )
    return {**result, "target": target.isoformat(), "satisfied": False}


def start_scheduler(settings: Settings | None = None) -> BackgroundScheduler:
    global _scheduler
    settings = settings or get_settings()

    if _scheduler and _scheduler.running:
        return _scheduler

    scheduler = BackgroundScheduler(timezone=settings.timezone)
    scheduler.add_job(
        daily_sync_dispatch,
        trigger=CronTrigger(hour=settings.sync_at_hour, minute=0, timezone=settings.timezone),
        id="daily_sync",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    if settings.backup_enabled:
        scheduler.add_job(
            run_scheduled_backup,
            trigger=CronTrigger(hour=settings.backup_hour, minute=settings.backup_minute, timezone=settings.timezone),
            id="daily_database_backup",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
    scheduler.add_job(
        check_pre_shift_sync,
        trigger=IntervalTrigger(minutes=10, timezone=settings.timezone),
        id="pre_shift_sync_check",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        run_due_user_syncs,
        trigger=IntervalTrigger(minutes=5, timezone=settings.timezone),
        id="staggered_user_sync_runner",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        run_notification_pass,
        trigger=IntervalTrigger(minutes=5, timezone=settings.timezone),
        id="notification_runner",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        refresh_planning_calendar,
        trigger=CronTrigger(day_of_week="mon", hour=4, minute=30, timezone=settings.timezone),
        id="weekly_planning_calendar",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        refresh_upcoming_race_times,
        trigger=IntervalTrigger(minutes=15, timezone=settings.timezone),
        id="love_racing_detail_runner",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        refresh_track_maps_if_due,
        trigger=CronTrigger(day=1, hour=4, minute=45, timezone=settings.timezone),
        id="monthly_track_maps",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        refresh_track_maps_if_due,
        trigger=DateTrigger(run_date=_now(settings) + timedelta(minutes=2), timezone=settings.timezone),
        id="startup_track_maps",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    plan_staggered_user_syncs(settings, reason="startup", start_at=_now(settings) + timedelta(minutes=1))
    _scheduler = scheduler
    return scheduler


def run_scheduled_backup(settings: Settings | None = None) -> dict[str, object]:
    settings = settings or get_settings()
    if not settings.backup_enabled:
        return {"status": "disabled"}
    # create_backup absorbs failures into durable sanitized history so a
    # scheduler exception cannot take down the web application.
    return create_backup(reason="scheduled", settings=settings, app_version=APP_VERSION, app_build=APP_BUILD)


def shutdown_scheduler() -> None:
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
    _scheduler = None


def check_pre_shift_sync(settings: Settings | None = None) -> dict[str, object]:
    settings = settings or get_settings()
    status = get_pre_shift_status(settings)
    due_windows = [
        window
        for window in status["sync_windows"]
        if window["should_sync"] and window["sync_key"] not in _last_pre_shift_keys
    ]
    if not due_windows:
        return {"ran": False, "reason": status["reason"]}

    if list_syncable_app_users():
        planned = plan_staggered_user_syncs(settings, reason=status["reason"], start_at=_now(settings))
        for window in due_windows:
            _last_pre_shift_keys.add(str(window["sync_key"]))
        return {"ran": True, "planned": planned, "windows": due_windows}

    result = sync_roster_sources(settings)
    calendar_result = result.get("calendar") if isinstance(result.get("calendar"), dict) else {}
    if calendar_result.get("status") == "ok":
        for window in due_windows:
            _last_pre_shift_keys.add(str(window["sync_key"]))
    return {"ran": True, "windows": due_windows, "result": result}


def daily_sync_dispatch(settings: Settings | None = None) -> dict[str, object]:
    settings = settings or get_settings()
    if list_syncable_app_users():
        return ensure_daily_sync(settings)
    return sync_roster_sources(settings)


def plan_staggered_user_syncs(
    settings: Settings | None = None,
    *,
    reason: str,
    start_at: datetime | None = None,
) -> dict[str, object]:
    settings = settings or get_settings()
    users = _ordered_syncable_users(list(list_syncable_app_users()))
    if not users:
        return {"planned": 0, "reason": "no users with saved Deputy credentials"}

    start_at = (start_at or _now(settings)).replace(microsecond=0)
    with _sync_generation_plan_lock:
        existing = active_scheduled_sync_generation()
        if existing:
            return {"planned": 0, "reason": reason, "generation_id": int(existing["id"]), "coalesced": True}
        stagger_minutes = max(1, settings.user_sync_stagger_minutes)
        jitter_minutes = max(0, settings.user_sync_jitter_minutes)
        planned_times: list[str] = []
        members: list[tuple[int, str]] = []

        for index, user in enumerate(users):
            jitter = _stable_jitter_minutes(int(user["id"]), start_at.date().isoformat(), reason, jitter_minutes)
            next_sync = start_at + timedelta(minutes=(index * stagger_minutes) + jitter)
            next_sync_text = next_sync.isoformat()
            set_user_next_sync(int(user["id"]), next_sync_text, reason)
            planned_times.append(next_sync_text)
            members.append((int(user["id"]), next_sync_text))

        generation_id = create_sync_generation(reason, members, start_at.isoformat())

    return {
        "planned": len(users),
        "reason": reason,
        "first_at": planned_times[0],
        "last_at": planned_times[-1],
        "stagger_minutes": stagger_minutes,
        "jitter_minutes": jitter_minutes,
        "generation_id": generation_id,
    }


def run_due_user_syncs(settings: Settings | None = None) -> dict[str, object]:
    settings = settings or get_settings()
    if not _user_sync_runner_lock.acquire(blocking=False):
        return {"ran": False, "reason": "user sync runner already active"}

    try:
        daily_target = ensure_daily_sync(settings)
        now = _now(settings).isoformat()
        due_users = get_due_user_syncs(now, limit=max(1, settings.user_sync_batch_size))
        results = []
        for user in due_users:
            user_id = int(user["id"])
            started_at = _now(settings).isoformat()
            generation = active_sync_generation_for_user(user_id)
            if not generation or not claim_sync_generation_member(int(generation["generation_id"]), user_id, started_at):
                continue
            if not mark_user_sync_started(user_id, started_at):
                mark_sync_generation_member(int(generation["generation_id"]), user_id, "error", started_at, "Sync claim lost to an existing user sync.")
                continue
            try:
                generation_users = list(list_syncable_app_users())
                shared_ready = _shared_capture_after(
                    generation_users,
                    str(generation["created_at"] or started_at),
                )
                generation_id = int(generation["generation_id"])
                shared_attempted = generation_shared_refresh_attempted(generation_id)
                include_shared = not shared_ready and not shared_attempted
                summary = sync_roster_sources(
                    settings,
                    user_id=user_id,
                    include_shared=include_shared,
                    shared_reused=shared_ready,
                    shared_deferred=not shared_ready and shared_attempted,
                    shared_attempted_hook=(
                        (lambda: mark_generation_shared_refresh_attempted(generation_id, _now(settings).isoformat()))
                        if include_shared else None
                    ),
                )
                summary_status = str(summary.get("status") or "error")
                status = summary_status if summary_status in {"ok", "partial"} else "error"
                message = sync_summary_message(summary)
            except Exception as exc:
                status = "error"
                message = f"User sync failed: {exc.__class__.__name__}."
            finished_at = _now(settings).isoformat()
            mark_user_sync_finished(
                user_id,
                finished_at=finished_at,
                status=status,
                message=message,
            )
            if generation:
                member_status = "success" if status == "ok" else status
                mark_sync_generation_member(int(generation["generation_id"]), user_id, member_status, finished_at, message)
            results.append({"user_id": user_id, "status": status, "message": message})
        return {
            "ran": bool(results), "count": len(results), "results": results,
            "daily_target": daily_target,
        }
    finally:
        _user_sync_runner_lock.release()


def sync_roster_sources(
    settings: Settings | None = None,
    user_id: int | None = None,
    *,
    include_shared: bool | None = None,
    shared_reused: bool = False,
    shared_deferred: bool = False,
    shared_attempted_hook: object | None = None,
) -> dict[str, object]:
    settings = settings or get_settings()
    runtime_settings = settings
    credential_error = ""
    if user_id is not None:
        try:
            user_settings = settings_for_user(user_id, settings)
            if user_settings is None:
                credential_error = "Saved Deputy login is missing for this user."
            else:
                runtime_settings = user_settings
        except Exception as exc:
            credential_error = f"Saved Deputy login could not be decrypted: {exc.__class__.__name__}."

    if include_shared is None:
        include_shared = not (user_id is not None and _shared_capture_is_fresh(settings))
        shared_reused = not include_shared

    started_at = _now(settings).isoformat()
    if credential_error:
        web_result = {
            "status": "error",
            "message": credential_error,
            "saved_own_shift_rows": 0,
            "saved_schedule_rows": 0,
            "payload": {},
        }
    elif not _deputy_capture_lock.acquire(blocking=False):
        web_result = {
            "status": "skipped",
            "message": "Another Deputy capture is already running; retained roster evidence was not changed.",
            "saved_own_shift_rows": 0,
            "saved_schedule_rows": 0,
            "payload": {},
        }
    else:
        try:
            if include_shared and callable(shared_attempted_hook):
                shared_attempted_hook()
            web_result = sync_deputy_web_schedule(
                runtime_settings,
                owner_user_id=user_id,
                include_shared=bool(include_shared),
                include_personal=True,
            )
        finally:
            _deputy_capture_lock.release()
    web_result["shared_capture_reused"] = bool(shared_reused)
    web_result["shared_capture_deferred"] = bool(shared_deferred)

    calendar_result = _skipped_calendar_result("iCal backup feed is not configured.")
    calendar_settings = runtime_settings if user_id is not None else settings
    calendar_url = calendar_settings.deputy_ical_url.strip() if user_id is not None else get_calendar_url(settings)
    if calendar_url:
        calendar_result = sync_deputy_calendar(
            calendar_settings,
            owner_user_id=user_id,
            calendar_url=calendar_url,
        )

    status = _combined_sync_status(calendar_result, web_result)
    love_racing_result: dict[str, object] = {"eligible": 0, "queued": 0}
    if status == "ok":
        try:
            love_racing_result = queue_love_racing_after_roster_sync(settings)
        except Exception as exc:
            love_racing_result = {
                "eligible": 0,
                "queued": 0,
                "error": f"{type(exc).__name__}: {str(exc)[:240]}",
            }
    finished_at = _now(settings).isoformat()
    if calendar_result.get("status") == "skipped":
        write_sync_log(
            {
                "started_at": started_at,
                "finished_at": finished_at,
                "status": status,
                "message": sync_summary_message({"status": status, "calendar": calendar_result, "web": web_result}),
                "events_seen": 0,
                "events_created": 0,
                "events_updated": 0,
                "events_marked_deleted": 0,
            }
        )

    return {
        "status": status,
        "calendar": calendar_result,
        "web": web_result,
        "love_racing": love_racing_result,
        "user_id": user_id,
    }


def sync_summary_message(summary: dict[str, object]) -> str:
    calendar_result = summary.get("calendar") if isinstance(summary.get("calendar"), dict) else {}
    web_result = summary.get("web") if isinstance(summary.get("web"), dict) else {}
    parts = []
    if calendar_result.get("status") == "ok":
        parts.append(
            "iCal roster: "
            f"{calendar_result.get('events_created', 0)} new, "
            f"{calendar_result.get('events_updated', 0)} changed, "
            f"{calendar_result.get('events_marked_deleted', 0)} cancelled."
        )
    elif calendar_result.get("status") == "skipped":
        parts.append(str(calendar_result.get("message") or "iCal skipped."))
    elif calendar_result:
        parts.append(str(calendar_result.get("message") or "iCal sync failed."))

    if web_result.get("status") == "ok":
        payload = web_result.get("payload") if isinstance(web_result.get("payload"), dict) else {}
        if web_result.get("shared_capture_reused"):
            if payload.get("personal_capture_success") is not False:
                parts.append("Personal roster: refreshed.")
            parts.append("Shared crew schedule: reused from a fresh shared capture.")
        else:
            parts.append(
                "Deputy web capture saved "
                f"{web_result.get('saved_own_shift_rows', 0)} roster rows and "
                f"{web_result.get('saved_schedule_rows', 0)} schedule rows."
            )
        if web_result.get("shared_capture_deferred"):
            parts.append("Shared crew schedule: awaiting bounded recovery; last known crew remains visible.")
        elif payload.get("shared_capture_success"):
            source = str(payload.get("shared_capture_source") or "")
            native_status = str(payload.get("native_endpoint_status") or "")
            detail = " via direct schedule coverage" if source == "direct" else ""
            if native_status == "forbidden":
                detail += " (native enrichment unavailable)"
            parts.append("Shared crew schedule: refreshed" + detail + ".")
    elif web_result.get("status") == "skipped":
        parts.append(str(web_result.get("message") or "Deputy web capture skipped."))
    elif web_result:
        parts.append(str(web_result.get("message") or "Deputy web capture failed."))

    if str(summary.get("status") or "") == "partial":
        parts.append("Roster sync incomplete; some Deputy data could not be refreshed.")
    message = " ".join(part for part in parts if part).strip()
    if message:
        return message
    return "No sync source ran. Add a Deputy login or backup iCal URL."


def _combined_sync_status(calendar_result: dict[str, object], web_result: dict[str, object]) -> str:
    web_status = str(web_result.get("status") or "")
    if web_status == "skipped":
        # iCal may still have refreshed, but it cannot make an omitted Deputy
        # browser capture successful. Leave the durable generation member retryable.
        return "partial"
    if web_status == "ok":
        payload = web_result.get("payload") if isinstance(web_result.get("payload"), dict) else {}
        if payload:
            def coverage_complete(items: object) -> bool:
                return isinstance(items, list) and bool(items) and all(
                    isinstance(item, dict) and str(item.get("status") or "complete") == "complete"
                    for item in items
                )

            personal_only = str(payload.get("capture_scope") or "") == "personal_only"
            if personal_only:
                if not web_result.get("shared_capture_reused"):
                    return "partial" if web_result.get("shared_capture_deferred") else "error"
            else:
                if not _payload_has_successful_shared_capture(payload):
                    return "partial"
            personal_health = payload.get("personal_capture_success")
            if str(payload.get("capture_scope") or "") != "shared_only":
                if personal_health is False:
                    return "partial"
            own_coverage = payload.get("own_roster_coverage")
            if personal_health is not True and own_coverage and not coverage_complete(own_coverage):
                return "partial"
            if any(
                str(item.get("status") or "") not in {"complete", "unavailable"}
                for item in payload.get("travel_schedule_coverage") or []
                if isinstance(item, dict)
            ):
                return "partial"
        return "ok"
    if web_status and web_status != "skipped":
        return "error"
    if calendar_result.get("status") == "ok":
        return "ok"
    return "error"


def _skipped_calendar_result(message: str) -> dict[str, object]:
    return {
        "status": "skipped",
        "message": message,
        "events_seen": 0,
        "events_created": 0,
        "events_updated": 0,
        "events_marked_deleted": 0,
    }


def _shift_schedule_location_ids(shift: object) -> list[int]:
    try:
        source_payload = str(shift["source_payload"] or "")  # type: ignore[index]
    except (KeyError, TypeError):
        return []
    if not source_payload:
        return []
    try:
        payload = json.loads(source_payload)
    except (TypeError, ValueError):
        return []
    normalised = payload.get("normalised", {}) if isinstance(payload, dict) else {}
    if not isinstance(normalised, dict):
        return []
    location_id = normalised.get("area_location_id")
    try:
        return [int(location_id)] if location_id not in (None, "") else []
    except (TypeError, ValueError):
        return []


def _stable_jitter_minutes(user_id: int, date_seed: str, reason: str, jitter_minutes: int) -> int:
    if jitter_minutes <= 0:
        return 0
    digest = hashlib.sha256(f"{date_seed}:{reason}:{user_id}".encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % (jitter_minutes + 1)


def get_pre_shift_status(settings: Settings | None = None) -> dict[str, object]:
    settings = settings or get_settings()
    now = _now(settings)
    shift = get_next_upcoming_shift(now.isoformat())
    if shift is None:
        return {
            "shift": None,
            "target_at": None,
            "followup_target_at": None,
            "should_sync": False,
            "sync_key": None,
            "sync_windows": [],
            "reason": "no upcoming shift",
        }

    start_at = datetime.fromisoformat(shift["start_at"])
    early_target_at = start_at - timedelta(hours=settings.early_pre_shift_sync_hours)
    target_at = start_at - timedelta(minutes=settings.pre_shift_sync_minutes)
    followup_target_at = start_at - timedelta(minutes=settings.changed_followup_sync_minutes)
    early_should_sync = early_target_at <= now <= start_at
    primary_should_sync = target_at <= now <= start_at
    crew_schedule_changed = has_deputy_schedule_changes_for_date(
        str(shift["date"]),
        location_ids=_shift_schedule_location_ids(shift),
    )
    followup_should_sync = (
        (bool(int(shift["changed_since_viewed"] or 0)) or crew_schedule_changed)
        and followup_target_at <= now <= start_at
    )
    early_key = f"{shift['id']}:{shift['start_at']}:early:{early_target_at.isoformat()}"
    primary_key = f"{shift['id']}:{shift['start_at']}:primary:{target_at.isoformat()}"
    followup_key = f"{shift['id']}:{shift['start_at']}:changed-followup:{followup_target_at.isoformat()}"
    sync_windows = [
        {
            "name": "12-hour pre-shift",
            "target_at": early_target_at.isoformat(),
            "should_sync": early_should_sync,
            "sync_key": early_key,
        },
        {
            "name": "pre-shift",
            "target_at": target_at.isoformat(),
            "should_sync": primary_should_sync,
            "sync_key": primary_key,
        },
        {
            "name": "changed follow-up",
            "target_at": followup_target_at.isoformat(),
            "should_sync": followup_should_sync,
            "sync_key": followup_key,
        },
    ]
    if followup_should_sync:
        reason = "inside changed follow-up sync window"
    elif primary_should_sync:
        reason = "inside pre-shift sync window"
    elif early_should_sync:
        reason = "inside 12-hour pre-shift sync window"
    else:
        reason = "waiting for pre-shift window"

    return {
        "shift": dict(shift),
        "early_target_at": early_target_at.isoformat(),
        "target_at": target_at.isoformat(),
        "followup_target_at": followup_target_at.isoformat(),
        "crew_schedule_changed": crew_schedule_changed,
        "should_sync": early_should_sync or primary_should_sync or followup_should_sync,
        "sync_key": early_key,
        "sync_windows": sync_windows,
        "reason": reason,
    }
