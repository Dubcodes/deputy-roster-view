"""Preview a documented production move or build a separate, offline SQLite candidate.

There is no in-place mode. The unchanged input is the rollback image.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from shutil import copyfileobj


@dataclass(frozen=True)
class Scope:
    day: str
    owner: int
    employee: int
    location: int
    obsolete: int
    replacement: int
    production: int
    vehicle: int


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


def closed_digest(path):
    require(path.is_file() and not any(Path(str(path) + suffix).exists()
            for suffix in ("-wal", "-shm", "-journal")), "Need a closed, checkpointed offline file")
    return digest(path)


def inspect(conn, scope):
    require(date.fromisoformat(scope.day).isoformat() == scope.day
            and all(v > 0 for k, v in asdict(scope).items() if k != "day"), "Invalid scope")
    ids = {scope.obsolete, scope.replacement, scope.production, scope.vehicle}
    require(len(ids) == 4, "Source IDs must be distinct")
    require(conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            and not conn.execute("PRAGMA foreign_key_check").fetchone(), "Database checks failed")
    require(not conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND "
                             "tbl_name IN ('shifts','deputy_personal_assignment_evidence')").fetchone(),
            "Unexpected write triggers")
    params = asdict(scope)
    identities = conn.execute("""
        SELECT deputy_employee_id FROM app_user_deputy_identity
        WHERE app_user_id=:owner AND status='confirmed'
        UNION SELECT deputy_employee_id FROM crew_people
        WHERE app_user_id=:owner AND is_active=1 AND merged_into_person_id IS NULL
          AND deputy_employee_id IS NOT NULL
    """, params).fetchall()
    require([row[0] for row in identities] == [scope.employee], "Missing or conflicting account link")
    rows = conn.execute("""
        SELECT e.*, s.id AS shift_id, s.capture_status, s.deleted_from_source, s.raw_hours,
               s.historical_locked_at, s.source_payload
        FROM deputy_personal_assignment_evidence e JOIN shifts s
          ON s.source_uid=e.source_shift_uid AND s.owner_user_id=e.owner_user_id
        WHERE e.owner_user_id=:owner AND e.date=:day AND e.area_location_id=:location
          AND e.deputy_employee_id=:employee AND s.date=e.date AND s.source_status='published'
          AND s.historical_locked_at IS NOT NULL AND s.changed_since_viewed=0
          AND s.start_at=e.start_at AND s.end_at=e.end_at
          AND e.source_shift_id IN (:obsolete,:vehicle,:production)
    """, params).fetchall()
    require(len(rows) == 3, "Missing or inconsistent locked personal rows")
    by_id = {int(row["source_shift_id"]): row for row in rows}
    for row in rows:
        norm = json.loads(row["source_payload"])["normalised"]
        require(row["source_shift_uid"] == f"deputy-web:{scope.owner}:{row['source_shift_id']}"
                and norm["employee_id"] == scope.employee and norm["area_location_id"] == scope.location
                and norm["source"] == "deputy_web", "Owner or assignment mismatch")
    old, duty, lead = (by_id[i] for i in (scope.obsolete, scope.production, scope.vehicle))
    require(old["production_position"] and duty["production_position"] and lead["evidence_type"] == "vehicle_context"
            and lead["end_at"] == duty["start_at"] and duty["position_key"] != old["position_key"],
            "Unexpected duty composition")
    for row in (duty, lead):
        require(row["status"] == "historical_locked" and not row["deleted_from_source"]
                and row["capture_status"] != "cancelled", "Retained duty is inactive")
    shared = conn.execute("""
        SELECT * FROM deputy_schedule_shifts WHERE date=:day AND area_location_id=:location
          AND is_published=1 AND is_open=0
          AND (employee_id=:employee OR source_shift_id IN (:obsolete,:replacement)
               OR area_name=:role COLLATE NOCASE)
    """, {**params, "role": old["raw_role_label"]}).fetchall()
    active = {row["source_shift_id"]: row for row in shared}
    require(set(active) == ids - {scope.obsolete}, "Shared snapshot missing, conflicting or ambiguous")
    for row in (lead, duty):
        match = active[int(row["source_shift_id"])]
        require(match["employee_id"] == scope.employee and match["area_name"] == row["raw_role_label"]
                and match["start_at"] == row["start_at"] and match["end_at"] == row["end_at"],
                "Retained shared duty does not match")
    other = active[scope.replacement]
    require(other["employee_id"] and other["employee_id"] > 0 and other["employee_id"] != scope.employee
            and other["area_name"] == old["raw_role_label"]
            and other["start_at"] < old["end_at"] and other["end_at"] > old["start_at"],
            "Replacement not corroborated")
    require(conn.execute("""
        SELECT 1 FROM deputy_event_locks WHERE date=:day AND area_location_id=:location
          AND event_start_at<=:start AND event_end_at>=:finish
    """, {**params, "start": lead["start_at"], "finish": duty["end_at"]}).fetchone(),
            "Missing event lock")
    moves = conn.execute("""
        SELECT id, old_positions, new_positions,
               julianday(:confirmed_duty) BETWEEN julianday(changed_at) AND julianday(:duty_lock) AS confirmed_after
        FROM deputy_schedule_event_changes
        WHERE date=:day AND area_location_id=:location AND change_type='move'
          AND old_employee_id=:employee AND new_employee_id=:employee
          AND julianday(changed_at) BETWEEN julianday(:confirmed) AND julianday(:locked)
          AND event_start_at < :finish AND event_end_at > :start
    """, {**params, "confirmed": old["last_confirmed_at"], "locked": old["historical_locked_at"],
          "confirmed_duty": duty["last_confirmed_at"], "duty_lock": duty["historical_locked_at"],
          "start": old["start_at"], "finish": old["end_at"]}).fetchall()
    require(len(moves) == 1 and moves[0]["confirmed_after"]
            and json.loads(moves[0]["old_positions"]) == [old["position_label"]]
            and json.loads(moves[0]["new_positions"]) == [duty["position_label"]],
            "Need a matching pre-lock move and subsequent personal confirmation")
    state = (old["deleted_from_source"], old["capture_status"], old["status"])
    require(state in ((0, "confirmed", "historical_locked"), (0, "possibly_missing", "historical_locked"),
                      (1, "cancelled", "cancelled")), "Unexpected prior state")
    kept = round((lead["raw_hours"] + duty["raw_hours"]) * 60)
    return {"shift_id": old["shift_id"], "evidence_id": old["id"], "move_id": moves[0]["id"],
            "fields": ["shifts.deleted_from_source", "shifts.capture_status", "evidence.status"],
            "excluded_window": [old["start_at"], old["end_at"]],
            "retained_window": [lead["start_at"], duty["end_at"]],
            "before": list(state), "after": [1, "cancelled", "cancelled"],
            "selected_minutes_before": kept + (0 if state[0] else round(old["raw_hours"] * 60)),
            "selected_minutes_after": kept}


def repair(source: Path, scope: Scope, *, output: Path | None = None, approval="", actor=""):
    source = source.resolve(strict=True)
    fingerprint = closed_digest(source)
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        preview = inspect(conn, scope)
    record = {"source_sha256": fingerprint, "scope": asdict(scope), "review": preview,
              "reason": "Locked former production position after documented roster move"}
    token = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
    record["preview_sha256"] = token
    if preview["before"] == preview["after"]:
        return {**record, "result": "already corrected"}
    if output is None:
        return {**record, "result": "preview"}
    require(approval == token and actor.strip(), "Missing actor or preview has changed")
    # Exclusive directory. A failed run without a final receipt is unusable.
    output.mkdir(mode=0o700)
    target = output / "candidate.sqlite3"
    with source.open("rb") as src, target.open("xb") as dst:
        copyfileobj(src, dst)
    require(closed_digest(target) == fingerprint == closed_digest(source), "Input drift during copy")
    with closing(sqlite3.connect(target)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA trusted_schema=OFF")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            require(inspect(conn, scope) == preview, "Preview drift")
            conn.execute("""UPDATE shifts SET deleted_from_source=1, capture_status='cancelled'
                            WHERE id=:shift_id AND deleted_from_source=0""", preview)
            conn.execute("""UPDATE deputy_personal_assignment_evidence SET status='cancelled'
                            WHERE id=:evidence_id AND status='historical_locked'""", preview)
            require(conn.total_changes == 2 and inspect(conn, scope)["before"] == preview["after"],
                    "Unexpected changes")
    record.update(result="corrected copy", actor=actor, at=datetime.now(timezone.utc).isoformat(),
                  candidate_sha256=closed_digest(target))
    with (output / "receipt.json").open("x", encoding="utf-8") as receipt:
        json.dump(record, receipt, indent=2)
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    for field in Scope.__annotations__:
        parser.add_argument("--" + field, type=str if field == "day" else int, required=True)
    parser.add_argument("--output", type=Path, help="New private directory for the corrected copy")
    parser.add_argument("--approval", default="", help="Reviewed preview_sha256")
    parser.add_argument("--actor", default="", help="Local operator reference")
    args = parser.parse_args()
    scope = Scope(**{key: getattr(args, key) for key in Scope.__annotations__})
    try:
        result = repair(args.source, scope, output=args.output, approval=args.approval, actor=args.actor)
    except (sqlite3.Error, ValueError, OSError, KeyError, TypeError) as exc:
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        parser.error(f"Repair stopped ({reason}). Check scope, source state and preview.")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
