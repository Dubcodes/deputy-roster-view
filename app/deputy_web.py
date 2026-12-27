from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .config import Settings, get_settings
from .url_safety import normalize_deputy_web_url
from .interpreted_workdays import deputy_shift_is_available
from .travel_cohorts import is_travel_participant_cohort
from .database import (
    DEPUTY_LOCATION_CODES,
    get_current_or_next_shift,
    get_upcoming_shifts,
    save_deputy_web_capture_diagnostic,
    save_deputy_web_schedule,
    update_app_settings,
)


SECRET_KEY_RE = re.compile(
    r"(password|token|secret|session|cookie|auth|bearer|csrf|xsrf|email|mobile|phone|pin|photo|pronoun|referral)",
    re.IGNORECASE,
)
URL_SECRET_RE = re.compile(r"([?&][A-Za-z0-9_%-]*(?:token|key|secret|session|ap|auth)[A-Za-z0-9_%-]*=)[^&\s\"']+", re.IGNORECASE)
INTERESTING_URL_RE = re.compile(r"/api/", re.IGNORECASE)
LOGIN_DIAGNOSTIC_URL_RE = re.compile(
    r"(/login|/signin|/sign-in|/oauth|/sso|/auth|/session|/identity|/account)",
    re.IGNORECASE,
)
EMAIL_VALUE_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
PHONE_VALUE_RE = re.compile(r"(?<!\w)(?:\+?\d[\d\s().-]{6,}\d)(?!\w)")
SUMMARY_CODE_RE = re.compile(r"^\[([^\]]+)\]")
MAX_CAPTURED_RESPONSES = 80
MAX_SAMPLE_DEPTH = 4
MAX_SAMPLE_LIST_ITEMS = 6
MAX_SAMPLE_TEXT = 500
SCHEDULE_SAMPLE_DEPTH = 8
SCHEDULE_SAMPLE_LIST_ITEMS = 80
SCHEDULE_SAMPLE_TEXT = 4000
MAX_VISIBLE_TEXT = 16000
ALL_LOCATIONS_SCHEDULE_TARGETS = ("All Locations", "All locations", "All locations schedule")
DIRECT_SCHEDULE_LOOKBACK_DAYS = 14
DIRECT_SCHEDULE_LOOKAHEAD_DAYS = 42
DIRECT_SCHEDULE_LOCATION_BATCH_SIZE = 50
SCHEDULE_COUNT_PATTERNS = {
    "empty_count": re.compile(r"\b(\d+)\s+empty\b", re.IGNORECASE),
    "unpublished_count": re.compile(r"\b(\d+)\s+unpublished\b", re.IGNORECASE),
    "published_count": re.compile(r"\b(\d+)\s+published\b", re.IGNORECASE),
    "require_confirmation_count": re.compile(r"\b(\d+)\s+require\s+confirmation\b", re.IGNORECASE),
    "open_shift_count": re.compile(r"\b(\d+)\s+open\s+shifts?\b", re.IGNORECASE),
    "warning_count": re.compile(r"\b(\d+)\s+warnings?\b", re.IGNORECASE),
    "unavailable_count": re.compile(r"\b(\d+)\s+unavailable\b", re.IGNORECASE),
}
FULL_COPY_PATH_RE = re.compile(
    r"/api/(?:schedule/|management/v2/(?:shifts|locations|custom-fields)|v1/my/roster)",
    re.IGNORECASE,
)
LOGIN_ERROR_RE = re.compile(
    r"(incorrect|invalid|wrong|not\s+recognised|not\s+recognized|failed|unable\s+to\s+(?:log|sign)|"
    r"try\s+again|password\s+is\s+required|email\s+is\s+required)",
    re.IGNORECASE,
)
MFA_OR_SSO_RE = re.compile(
    r"(multi[-\s]?factor|two[-\s]?factor|verification\s+code|authenticator|single\s+sign[-\s]?on|"
    r"\bsso\b|check\s+your\s+email)",
    re.IGNORECASE,
)
CAPTURE_PATH_RE = re.compile(
    r"/api/(?:schedule/|management/v2/(?:shifts|areas|locations|custom-fields)|v1/my/roster)",
    re.IGNORECASE,
)
TRACK_NAMES = {
    "CAM": "Cambridge",
    "CAMBRIDGE": "Cambridge",
    "CAMS": "Cambridge Synthetic",
    "ELLE": "Ellerslie",
    "MATA": "Matamata",
    "PUKE": "Pukekohe",
    "R": "Rotorua",
    "ROTORUA": "Rotorua",
    "TARO": "Te Aroha",
    "TAUR": "Tauranga",
    "TRAP": "Te Rapa",
}
DEFAULT_RACE_TYPE_BY_CODE = {
    "CAM": "H",
}


@dataclass(frozen=True)
class DeputyWebCaptureResult:
    status: str
    message: str
    payload: dict[str, Any]


def redacted_text(value: str) -> str:
    return URL_SECRET_RE.sub(r"\1[redacted]", value)


def _safe_visible_text(value: str) -> str:
    cleaned = redacted_text(value)
    cleaned = EMAIL_VALUE_RE.sub("[redacted email]", cleaned)
    cleaned = PHONE_VALUE_RE.sub("[redacted phone]", cleaned)
    lines = [re.sub(r"\s+", " ", line).strip() for line in cleaned.splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    if len(cleaned) > MAX_VISIBLE_TEXT:
        return cleaned[:MAX_VISIBLE_TEXT].rstrip() + "\n..."
    return cleaned


def _login_problem_message(page_text: str) -> str:
    safe_text = _safe_visible_text(page_text)
    if LOGIN_ERROR_RE.search(safe_text):
        return "Deputy login was not accepted. Check the Deputy email/password saved for this user, then run sync again."
    if MFA_OR_SSO_RE.search(safe_text):
        return "Deputy is still asking for MFA/SSO verification. This app cannot complete that extra login step yet."
    return "Deputy is still showing the login form after submitting credentials. Check the saved Deputy email/password, or whether this account needs MFA/SSO."


def _login_page_state(url: str, page_text: str, *, email_visible: bool, password_visible: bool) -> str:
    """Classify the visible login state without assuming a submitted locator survives."""
    safe_text = _safe_visible_text(page_text)
    if MFA_OR_SSO_RE.search(safe_text):
        return "mfa_or_sso"
    if LOGIN_ERROR_RE.search(safe_text):
        return "rejected"
    if password_visible:
        return "password"
    if email_visible:
        return "email"
    if LOGIN_DIAGNOSTIC_URL_RE.search(url):
        return "redirecting"
    return "unknown"


def shared_capture_qualification(payload: dict[str, object]) -> str:
    """Return the authoritative shared source, or an empty string when incomplete.

    Native getRosters enriches positive evidence, but a complete direct schedule
    plus its Travel scope remains independently authoritative for shared coverage.
    """
    def coverage_windows(rows: object) -> list[tuple[str, str]] | None:
        if not isinstance(rows, list) or not rows:
            return None
        windows: list[tuple[str, str]] = []
        for item in rows:
            if not isinstance(item, dict) or str(item.get("status") or "") != "complete":
                return None
            start = str(item.get("start_date") or "")[:10]
            end = str(item.get("end_date") or "")[:10]
            if not start or not end:
                return None
            windows.append((start, end))
        return windows or None

    def expected_windows(value: object) -> list[tuple[str, str]] | None:
        if not isinstance(value, list) or not value:
            return None
        windows: list[tuple[str, str]] = []
        for item in value:
            if not isinstance(item, dict):
                return None
            start = str(item.get("start_date") or "")[:10]
            end = str(item.get("end_date") or "")[:10]
            try:
                start_date = datetime.fromisoformat(start).date()
                end_date = datetime.fromisoformat(end).date()
            except ValueError:
                return None
            if start_date > end_date:
                return None
            windows.append((start, end))
        if len(set(windows)) != len(windows):
            return None
        ordered = sorted(windows)
        for previous, current in zip(ordered, ordered[1:]):
            if datetime.fromisoformat(previous[1]).date() + timedelta(days=1) != datetime.fromisoformat(current[0]).date():
                return None
        return ordered

    def complete_expected_windows(rows: object, expected: object) -> bool:
        observed = coverage_windows(rows)
        required = expected_windows(expected)
        if not observed or not required:
            return False
        return len(observed) == len(set(observed)) and sorted(observed) == required

    native_ids = payload.get("native_schedule_shift_ids")
    native_coverage = payload.get("management_schedule_coverage")
    direct_coverage = payload.get("direct_schedule_coverage")
    travel_coverage = payload.get("travel_schedule_coverage")
    direct_required = isinstance(direct_coverage, list) and bool(direct_coverage)
    direct_complete = (
        complete_expected_windows(direct_coverage, payload.get("shared_capture_expected_windows"))
        and complete_expected_windows(travel_coverage, payload.get("shared_capture_expected_windows"))
    )
    native_complete = complete_expected_windows(
        native_coverage, payload.get("native_capture_expected_windows")
    )
    if (
        isinstance(native_ids, list)
        and native_ids
        and native_complete
        and isinstance(native_coverage, list)
        and any(isinstance(item, dict) and int(item.get("row_count") or 0) > 0 for item in native_coverage)
        and (not direct_required or direct_complete)
    ):
        return "native"
    direct_ids = payload.get("direct_schedule_shift_ids")
    if (
        isinstance(direct_ids, list)
        and direct_ids
        and direct_complete
    ):
        return "direct"
    return ""


def _clean_url(value: str) -> str:
    parsed = urlsplit(value)
    query_items = []
    for key, item in parse_qsl(parsed.query, keep_blank_values=True):
        if SECRET_KEY_RE.search(key):
            query_items.append((key, "[redacted]"))
        else:
            query_items.append((key, item[:80]))
    return redacted_text(urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query_items), "")))


def _is_deputy_api_url(value: str, settings: Settings) -> bool:
    parsed = urlsplit(value)
    origin = urlsplit(_origin_url(settings))
    return parsed.netloc == origin.netloc and bool(INTERESTING_URL_RE.search(parsed.path))


def _is_relevant_deputy_api_url(value: str) -> bool:
    return bool(CAPTURE_PATH_RE.search(urlsplit(value).path))


def _is_login_diagnostic_url(value: str, settings: Settings) -> bool:
    parsed = urlsplit(value)
    origin = urlsplit(_origin_url(settings))
    if parsed.netloc != origin.netloc:
        return False
    return bool(LOGIN_DIAGNOSTIC_URL_RE.search(parsed.path))


def _is_schedule_api_url(value: str) -> bool:
    return "/api/schedule/" in urlsplit(value).path


def _is_successful_personal_shift_response(status: object, data: Any) -> bool:
    try:
        status_code = int(status)
    except (TypeError, ValueError):
        return False
    return (
        200 <= status_code < 300
        and isinstance(data, dict)
        and data.get("success") is True
        and isinstance(data.get("data"), list)
    )


def _include_full_response_in_copy(response: dict[str, Any]) -> bool:
    url = str(response.get("url") or "")
    try:
        status = int(response.get("status") or 0)
    except (TypeError, ValueError):
        status = 0
    return status >= 400 or bool(FULL_COPY_PATH_RE.search(urlsplit(url).path))


def _origin_url(settings: Settings) -> str:
    try:
        parsed = urlsplit(normalize_deputy_web_url(settings.deputy_web_url))
    except ValueError:
        return ""
    return urlunsplit((parsed.scheme, parsed.netloc, "/", "", ""))


def _api_url(settings: Settings, path: str) -> str:
    origin = _origin_url(settings).rstrip("/")
    if not origin:
        return path
    return f"{origin}{path if path.startswith('/') else '/' + path}"


def _login_url(settings: Settings) -> str:
    try:
        parsed = urlsplit(normalize_deputy_web_url(settings.deputy_web_url))
    except ValueError:
        return ""
    return urlunsplit((parsed.scheme, parsed.netloc, "/login", "noredirectonce=1", ""))


def _roster_url(settings: Settings) -> str:
    origin_url = _origin_url(settings)
    return f"{origin_url}#/roster" if origin_url else ""


def _shift_track_candidates(shift: object) -> list[str]:
    names: list[str] = []
    title = str(shift["title"] or "")
    match = SUMMARY_CODE_RE.match(title)
    source_code = match.group(1).strip().upper() if match else ""
    if source_code and source_code != "VEH":
        race_type = ""
        track_code = source_code
        if len(source_code) > 2 and source_code[1] == "-" and source_code[0] in {"T", "H", "G"}:
            race_type = source_code[0]
            track_code = source_code[2:]
        elif len(source_code) > 2 and source_code[-2] == "-" and source_code[-1] in {"T", "H", "G"}:
            race_type = source_code[-1]
            track_code = source_code[:-2]
        if not race_type:
            race_type = DEFAULT_RACE_TYPE_BY_CODE.get(track_code, "")

        track_name = TRACK_NAMES.get(track_code, track_code.replace("-", " ").title())
        if race_type:
            names.append(f"{race_type}-{track_name}")
        names.extend([track_name, source_code])

    location = str(shift["location"] or "").strip()
    if location:
        names.append(location)

    unique_names = []
    seen = set()
    for name in names:
        key = name.lower()
        if key and key not in seen:
            seen.add(key)
            unique_names.append(name)
    return unique_names


def _target_schedule_track_groups(settings: Settings) -> list[list[str]]:
    now = datetime.now(settings.timezone).replace(microsecond=0).isoformat()
    rows = []
    current = get_current_or_next_shift(now)
    if current is not None:
        rows.append(current)
    rows.extend(get_upcoming_shifts(now, limit=16))

    groups = []
    seen = set()
    for shift in rows:
        candidates = _shift_track_candidates(shift)
        if not candidates:
            continue
        date_key = str(shift["date"] or "")
        first_key = candidates[0].lower()
        group_key = f"{date_key}:{first_key}"
        if group_key in seen:
            continue
        seen.add(group_key)
        groups.append(candidates)
    return groups


def _target_schedule_tracks(settings: Settings) -> list[str]:
    groups = _target_schedule_track_groups(settings)
    return groups[0] if groups else []


def _safe_json_sample(
    value: Any,
    depth: int = 0,
    max_depth: int = MAX_SAMPLE_DEPTH,
    max_list_items: int = MAX_SAMPLE_LIST_ITEMS,
    max_text: int = MAX_SAMPLE_TEXT,
) -> Any:
    if depth >= max_depth:
        return "[nested]"
    if isinstance(value, dict):
        sample: dict[str, Any] = {}
        for key, item in list(value.items())[:18]:
            key_text = str(key)
            if SECRET_KEY_RE.search(key_text):
                sample[key_text] = "[redacted]"
            else:
                sample[key_text] = _safe_json_sample(item, depth + 1, max_depth, max_list_items, max_text)
        return sample
    if isinstance(value, list):
        return [_safe_json_sample(item, depth + 1, max_depth, max_list_items, max_text) for item in value[:max_list_items]]
    if isinstance(value, str):
        cleaned = redacted_text(value)
        if len(cleaned) > max_text:
            return cleaned[:max_text].rstrip() + "..."
        return cleaned
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)


def _top_level_shape(value: Any) -> dict[str, Any]:
    if isinstance(value, list):
        return {"kind": "list", "count": len(value)}
    if isinstance(value, dict):
        shape: dict[str, Any] = {"kind": "object", "keys": list(value.keys())[:24]}
        for key in ("data", "records", "rows", "items", "Roster", "Employee", "OperationalUnit"):
            item = value.get(key)
            if isinstance(item, list):
                shape[f"{key}_count"] = len(item)
        return shape
    return {"kind": type(value).__name__}


def _schedule_state_fields(item: dict[str, Any]) -> dict[str, Any]:
    """Retain operational schedule evidence used for safe later interpretation."""
    keys = (
        "canEdit", "timesheet", "approvalRequired", "approvalStatus",
        "confirmationStatus", "confirmationNote", "mealbreakDuration",
        "mealbreakSlots", "warning", "warningOverrideComment", "isOpen",
        "isPublished", "isUnpublished", "publicationStatus", "openStatus",
        "isDeleted", "deleted", "isCancelled", "cancelled", "status", "Status",
    )
    return {
        key: _safe_json_sample(
            item.get(key), max_depth=SCHEDULE_SAMPLE_DEPTH,
            max_list_items=SCHEDULE_SAMPLE_LIST_ITEMS, max_text=SCHEDULE_SAMPLE_TEXT,
        )
        for key in keys if key in item
    }


def _extract_management_shifts(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        return []
    shifts = []
    for item in data["data"]:
        if not isinstance(item, dict):
            continue
        shifts.append(
            {
                "id": item.get("id"),
                "employee": item.get("employee"),
                "area": item.get("area"),
                "areaName": _first_value(
                    item,
                    (
                        "areaName",
                        "AreaName",
                        "operationalUnitName",
                        "OperationalUnitName",
                        "label",
                    ),
                ),
                "areaLocationId": _first_value(item, ("areaLocationId", "locationId", "location_id")),
                "location": item.get("location"),
                "locationName": _first_value(item, ("locationName", "LocationName")),
                "roleName": _first_value(item, ("role", "roleName", "RoleName", "title", "Title")),
                "start": item.get("start"),
                "end": item.get("end"),
                "duration": item.get("duration"),
                "isOpen": item.get("isOpen"),
                "isPublished": item.get("isPublished"),
                "mealbreakDuration": item.get("mealbreakDuration"),
                "confirmationStatus": item.get("confirmationStatus"),
                "note": _safe_json_sample(item.get("note") or ""),
                **_schedule_state_fields(item),
            }
        )
    return shifts


def _extract_area_refs(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        return []

    areas_by_id: dict[str, dict[str, Any]] = {}
    root = data.get("data", data)
    for item in _iter_dicts(root):
        area_id = _first_value(item, ("id", "Id"))
        if area_id is None:
            continue
        location_id = _first_value(
            item,
            (
                "locationId",
                "location_id",
                "parentLocationId",
                "parent_location_id",
                "ParentOperationalUnit",
                "parentOperationalUnit",
            ),
        )
        location_obj = item.get("location") or item.get("primaryLocation")
        if location_id is None and isinstance(location_obj, dict):
            location_id = _first_value(location_obj, ("id", "Id"))
        if location_id is None:
            continue

        name = _first_value(
            item,
            (
                "name",
                "Name",
                "displayName",
                "areaName",
                "AreaName",
                "OperationalUnitName",
                "label",
                "title",
            ),
        )
        if name in (None, ""):
            continue

        area_key = str(area_id)
        areas_by_id[area_key] = {
            "id": area_id,
            "name": name or str(area_id),
            "locationId": location_id,
            "rosterSortOrder": _first_value(
                item,
                (
                    "rosterSortOrder",
                    "roster_sort_order",
                    "RosterSortOrder",
                    "sortOrder",
                    "sort_order",
                ),
            ),
        }
    return list(areas_by_id.values())


def _iter_dicts(value: Any) -> Any:
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _iter_dicts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_dicts(item)


def _first_value(item: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in item and item[key] not in (None, ""):
            return item[key]
    return None


def _is_direct_schedule_location_code(value: str) -> bool:
    compact_value = re.sub(r"\s+", "", value.strip().upper())
    return bool(re.match(r"^[TH]-", compact_value) or re.search(r"-[TH]$", compact_value))


def _direct_schedule_location_ids(location_refs_by_id: dict[str, dict[str, Any]]) -> list[int]:
    ids = {
        int(location_id)
        for location_id, source_code in DEPUTY_LOCATION_CODES.items()
        if _is_direct_schedule_location_code(str(source_code or ""))
    }
    for location in location_refs_by_id.values():
        location_id = location.get("id")
        name = str(location.get("name") or "").strip()
        if not _is_direct_schedule_location_code(name):
            continue
        try:
            ids.add(int(location_id))
        except (TypeError, ValueError):
            continue
    return sorted(ids)


def _travel_family_location_ids(
    area_refs_by_id: dict[str, dict[str, Any]],
    *shift_collections: Any,
) -> list[int]:
    """Derive dedicated shared Travel locations from all captured Travel evidence."""
    ids = set()
    for area in area_refs_by_id.values():
        if not is_travel_participant_cohort(area.get("name")):
            continue
        try:
            ids.add(int(area.get("locationId")))
        except (TypeError, ValueError):
            continue
    for shifts in shift_collections:
        values = shifts.values() if isinstance(shifts, dict) else shifts
        if not isinstance(values, (list, tuple, type({}.values()))):
            continue
        for shift in values:
            if not isinstance(shift, dict) or not is_travel_participant_cohort(
                shift.get("areaName") or shift.get("roleName")
            ):
                continue
            location_id = _first_value(
                shift, ("location", "locationId", "areaLocationId", "location_id")
            )
            try:
                ids.add(int(location_id))
            except (TypeError, ValueError):
                continue
    return sorted(ids)


def _chunks(items: list[int], size: int) -> Any:
    for index in range(0, len(items), size):
        yield items[index : index + size]


def _safe_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _extract_location_refs(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        return []
    payload = data.get("data")
    if isinstance(payload, list):
        source_locations = payload
    elif isinstance(payload, dict) and isinstance(payload.get("primaryLocations"), list):
        source_locations = payload["primaryLocations"]
    else:
        return []

    locations = []
    for item in source_locations:
        if not isinstance(item, dict) or item.get("id") is None:
            continue
        address = item.get("address") or {}
        if isinstance(address, dict):
            address_text = address.get("print") or address.get("street") or ""
        else:
            address_text = address or ""
        locations.append(
            {
                "id": item.get("id"),
                "name": item.get("name") or str(item.get("id")),
                "address": address_text or item.get("streetAddress") or "",
            }
        )
    return locations


def _extract_schedule_shifts(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        return []
    payload = data.get("data")
    if not isinstance(payload, dict) or not isinstance(payload.get("shifts"), list):
        return []

    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    employees = {}
    if isinstance(metadata.get("employee"), list):
        for employee in metadata["employee"]:
            if not isinstance(employee, dict):
                continue
            employee_id = employee.get("id")
            if employee_id is not None:
                employees[str(employee_id)] = employee.get("displayName") or employee.get("name") or str(employee_id)

    shifts = []
    for item in payload["shifts"]:
        if not isinstance(item, dict):
            continue
        employee_id = item.get("employee")
        shifts.append(
            {
                "id": item.get("id"),
                "employee": employee_id,
                "employeeName": employees.get(str(employee_id), ""),
                "area": item.get("area"),
                "areaName": _first_value(
                    item,
                    (
                        "areaName",
                        "AreaName",
                        "operationalUnitName",
                        "OperationalUnitName",
                        "label",
                    ),
                ),
                "roleName": _first_value(item, ("role", "roleName", "RoleName", "title", "Title")),
                "areaLocationId": _first_value(item, ("areaLocationId", "locationId", "location_id")),
                "location": item.get("location"),
                "locationName": _first_value(item, ("locationName", "LocationName")),
                "start": item.get("start"),
                "end": item.get("end"),
                "duration": item.get("duration"),
                "isOpen": item.get("isOpen"),
                "isPublished": item.get("isPublished"),
                "note": _safe_json_sample(
                    item.get("note") or "",
                    max_depth=SCHEDULE_SAMPLE_DEPTH,
                    max_list_items=SCHEDULE_SAMPLE_LIST_ITEMS,
                    max_text=SCHEDULE_SAMPLE_TEXT,
                ),
                **_schedule_state_fields(item),
            }
        )
    return shifts


def _meaningful_management_schedule_shift(shift: dict[str, Any]) -> bool:
    """Keep assigned rows and real open work; ignore empty Deputy placeholders."""
    return bool(shift.get("employee")) or bool(shift.get("isOpen"))


async def _paginate_schedule_search(
    fetch_page: Any,
    body_data: dict[str, Any],
    *,
    max_pages: int = 100,
) -> dict[str, Any]:
    """Follow Deputy v2 cursors without treating an early page as authoritative.

    Successfully returned pages are always retained. A failed/repeated/ludicrous
    later cursor makes the window partial, which deliberately prevents pruning.
    """
    pages: list[Any] = []
    cursor = ""
    seen_cursors: set[str] = set()
    status = 0
    error = ""
    for _ in range(max_pages):
        request_body = dict(body_data)
        if cursor:
            request_body["cursor"] = cursor
        try:
            result = await fetch_page(request_body)
        except Exception as exc:
            error = redacted_text(str(exc))[:180] or "request failed"
            break
        status = int(result.get("status") or 0) if isinstance(result, dict) else 0
        if not isinstance(result, dict) or not result.get("ok"):
            error = f"HTTP {status or 'unknown'}"
            break
        body = result.get("body")
        pages.append(body)
        next_cursor = str(body.get("nextCursor") or "").strip() if isinstance(body, dict) else ""
        if not next_cursor:
            return {"pages": pages, "complete": True, "status": status, "error": ""}
        if next_cursor == cursor or next_cursor in seen_cursors:
            error = "Deputy repeated a pagination cursor"
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    else:
        error = f"pagination exceeded {max_pages} pages"
    return {"pages": pages, "complete": False, "status": status, "error": error}


def _personal_endpoint_forbidden(status: object) -> bool:
    try:
        return int(status or 0) in {401, 403}
    except (TypeError, ValueError):
        return False


def _verified_personal_window(
    query: dict[str, str], pages: list[Any], employee: str, timezone: Any,
) -> bool:
    """Only an exact, unfiltered weekly published list can prove an omission."""
    if (set(query) != {"employee", "published", "start", "end"}
            or not employee.isdigit() or int(employee) <= 0 or query["employee"] != employee
            or query["published"].upper() != "TRUE" or not pages):
        return False
    try:
        start, end = (datetime.fromisoformat(query[key]) for key in ("start", "end"))
        if not start.tzinfo or not end.tzinfo:
            return False
        start, end = start.astimezone(timezone), end.astimezone(timezone)
        if (start.time() != datetime.min.time() or end.strftime("%H:%M:%S") != "23:59:59"
                or not 0 <= (end.date() - start.date()).days < 7):
            return False
        ids = set()
        totals = []
        for index, page in enumerate(pages):
            if not _is_successful_personal_shift_response(200, page) or not page["data"]:
                return False
            if bool(page.get("nextCursor")) != (index + 1 < len(pages)):
                return False
            for info in (page, page.get("metadata"), page.get("pagination")):
                if not isinstance(info, dict):
                    continue
                if any(info.get(key) for key in ("truncated", "partial", "hasMore", "nextPage")):
                    return False
                if info is not page and info.get("nextCursor"):
                    return False
                for key in ("total", "totalCount"):
                    if key in info:
                        totals.append(int(info[key]))
            for row in page["data"]:
                if (not isinstance(row, dict) or str(row.get("employee")) != employee
                        or not str(row.get("id")).isdigit() or int(row["id"]) <= 0
                        or str(row["id"]) in ids or row.get("isPublished") is not True):
                    return False
                begin, finish = (datetime.fromisoformat(str(row.get(key))) for key in ("start", "end"))
                if not start <= begin <= end or finish <= begin:
                    return False
                ids.add(str(row["id"]))
        return all(total == len(ids) for total in totals)
    except (TypeError, ValueError, OverflowError):
        return False


def _personal_expansion_start(
    requested_start: datetime,
    observed_windows: list[tuple[datetime, datetime]],
) -> datetime:
    """Start after authenticated page coverage so only future weekly windows are added."""
    if not observed_windows:
        return requested_start
    observed_end = max(item[1] for item in observed_windows)
    return (observed_end + timedelta(seconds=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )


async def run_deputy_web_capture(
    settings: Settings,
    *,
    include_shared: bool = True,
    include_personal: bool = True,
) -> DeputyWebCaptureResult:
    if not settings.deputy_login_configured:
        return DeputyWebCaptureResult(
            status="missing",
            message="Deputy login env is incomplete. Set DEPUTY_WEB_URL, DEPUTY_LOGIN_EMAIL, and DEPUTY_LOGIN_PASSWORD.",
            payload={},
        )

    login_url = _login_url(settings)
    if not login_url:
        return DeputyWebCaptureResult(
            status="error",
            message="DEPUTY_WEB_URL is not a valid Deputy install URL.",
            payload={},
        )

    try:
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError
        from playwright.async_api import async_playwright
    except ImportError:
        return DeputyWebCaptureResult(
            status="error",
            message="Playwright is not installed in this image yet. Redeploy after pulling the latest repository changes.",
            payload={},
        )

    captured: list[dict[str, Any]] = []
    extracted_shifts_by_id: dict[str, dict[str, Any]] = {}
    extracted_schedule_shifts_by_id: dict[str, dict[str, Any]] = {}
    schedule_coverage: list[dict[str, Any]] = []
    direct_schedule_coverage: list[dict[str, Any]] = []
    management_schedule_coverage: list[dict[str, Any]] = []
    travel_schedule_coverage: list[dict[str, Any]] = []
    own_roster_coverage: list[dict[str, Any]] = []
    observed_personal_windows: list[tuple[datetime, datetime]] = []
    observing_initial_page = True
    personal_expansion = {
        "attempted_windows": 0,
        "successful_windows": 0,
        "stopped_after_permission_failure": False,
    }
    event_retry_coverage: list[dict[str, Any]] = []
    area_refs_by_id: dict[str, dict[str, Any]] = {}
    location_refs_by_id: dict[str, dict[str, Any]] = {}
    captured_employee_id = ""
    events: list[str] = []
    page_texts: list[dict[str, Any]] = []
    native_schedule_response_count = 0
    native_schedule_rows_seen = 0
    native_schedule_ids: set[str] = set()
    native_endpoint_status = "not_attempted"
    direct_schedule_ids: set[str] = set()
    personal_capture_success = False
    login_problem_message = ""
    login_response_events: list[str] = []
    target_track_groups = _target_schedule_track_groups(settings)
    if include_shared:
        events.append("Target schedule view: All Locations.")
    else:
        events.append("Shared schedule capture reused; refreshing authenticated personal evidence only.")
    if include_shared and target_track_groups:
        target_labels = ", ".join(group[0] for group in target_track_groups[:8])
        extra_count = max(0, len(target_track_groups) - 8)
        suffix = f", +{extra_count} more" if extra_count else ""
        events.append(f"Fallback schedule tracks: {target_labels}{suffix}.")
    elif include_shared:
        events.append("No upcoming shift track found for fallback schedule selection.")

    try:
        async with async_playwright() as playwright:
            browser = None
            context = None
            try:
                browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
                context = await browser.new_context(
                    viewport={"width": 1360, "height": 900},
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
                    ),
                )
                page = await context.new_page()

                async def capture_page_text(label: str) -> None:
                    try:
                        text = await page.locator("body").inner_text(timeout=8_000)
                    except Exception:
                        return
                    cleaned = _safe_visible_text(text)
                    if cleaned:
                        page_texts.append({"label": label, "length": len(text), "text": cleaned})

                async def wait_for_page_to_settle(label: str, timeout: int = 25_000) -> None:
                    try:
                        await page.wait_for_load_state("networkidle", timeout=timeout)
                    except PlaywrightTimeoutError:
                        events.append(f"{label} kept loading; using captured responses so far.")

                async def current_body_text() -> str:
                    try:
                        return await page.locator("body").inner_text(timeout=8_000)
                    except Exception:
                        return ""

                def browser_scopes() -> list[Any]:
                    scopes: list[Any] = [page]
                    for frame in page.frames:
                        if frame == page.main_frame:
                            continue
                        scopes.append(frame)
                    return scopes

                async def first_visible_locator(selectors: tuple[str, ...]) -> Any | None:
                    for scope in browser_scopes():
                        for selector in selectors:
                            try:
                                locator = scope.locator(selector)
                                count = await locator.count()
                            except Exception:
                                continue
                            for index in range(min(count, 8)):
                                candidate = locator.nth(index)
                                try:
                                    if await candidate.is_visible():
                                        return candidate
                                except Exception:
                                    continue
                    return None

                async def login_form_diagnostics() -> str:
                    snapshots: list[dict[str, Any]] = []
                    for scope_index, scope in enumerate(browser_scopes(), start=1):
                        try:
                            url = getattr(scope, "url", page.url)
                        except Exception:
                            url = page.url
                        try:
                            rows = await scope.evaluate(
                                """
                                () => Array.from(document.querySelectorAll('input, button')).slice(0, 24).map((el) => {
                                  const style = window.getComputedStyle(el);
                                  const rect = el.getBoundingClientRect();
                                  const visible = style.visibility !== 'hidden' &&
                                    style.display !== 'none' &&
                                    rect.width > 0 &&
                                    rect.height > 0;
                                  return {
                                    tag: el.tagName.toLowerCase(),
                                    type: el.getAttribute('type') || '',
                                    name: el.getAttribute('name') || '',
                                    id: el.getAttribute('id') || '',
                                    placeholder: el.getAttribute('placeholder') || '',
                                    autocomplete: el.getAttribute('autocomplete') || '',
                                    ariaLabel: el.getAttribute('aria-label') || '',
                                    text: el.tagName.toLowerCase() === 'button'
                                      ? (el.innerText || '').trim().slice(0, 80)
                                      : '',
                                    visible,
                                    disabled: Boolean(el.disabled)
                                  };
                                })
                                """
                            )
                        except Exception:
                            rows = []
                        snapshots.append(
                            {
                                "scope": scope_index,
                                "url": _clean_url(str(url)),
                                "fields": _safe_json_sample(rows, max_depth=3, max_list_items=24, max_text=120),
                            }
                        )
                    return json.dumps(snapshots, ensure_ascii=True, indent=2)

                async def login_page_state() -> str:
                    email = await find_email_field()
                    password = await find_password_field()
                    return _login_page_state(
                        page.url,
                        await current_body_text(),
                        email_visible=email is not None,
                        password_visible=password is not None,
                    )

                async def click_login_submit(fallback_field: Any, label: str) -> str:
                    clicked = False
                    button_selectors = (
                        "button[type='submit']",
                        "input[type='submit']",
                        "button:has-text('Log in')",
                        "button:has-text('Login')",
                        "button:has-text('Sign in')",
                        "[role='button']:has-text('Log in')",
                        "[role='button']:has-text('Login')",
                        "[role='button']:has-text('Sign in')",
                    )
                    button = await first_visible_locator(button_selectors)
                    if button is not None:
                        try:
                            await button.click(timeout=10_000)
                            clicked = True
                            events.append(f"Clicked Deputy login button for {label}.")
                        except Exception as exc:
                            events.append(f"Could not click Deputy login button for {label}: {redacted_text(str(exc))[:120]}.")
                    if not clicked:
                        state = await login_page_state()
                        expected_state = "email" if label == "email step" else "password"
                        if state != expected_state:
                            events.append(
                                f"Did not press Enter for {label}; login state changed to {state}."
                            )
                            return state
                        try:
                            await fallback_field.press("Enter")
                            events.append(f"Submitted Deputy login {label} with Enter.")
                        except Exception as exc:
                            events.append(f"Could not submit Deputy login {label} with Enter: {redacted_text(str(exc))[:120]}.")
                            return await login_page_state()

                    await wait_for_page_to_settle(f"Login {label}", timeout=25_000)
                    return await login_page_state()

                async def login_response_events_since(start: int) -> list[str]:
                    return login_response_events[start:]

                async def find_email_field() -> Any | None:
                    return await first_visible_locator(
                        (
                            "input[type='email']",
                            "input[name*='email' i]",
                            "input[id*='email' i]",
                            "input[name*='username' i]",
                            "input[id*='username' i]",
                            "input[autocomplete='username']",
                            "input[placeholder*='email' i]",
                            "input[placeholder*='username' i]",
                            "input[placeholder*='Username' i]",
                            "input[placeholder*='Email' i]",
                            "input[type='text']",
                        )
                    )

                async def find_password_field() -> Any | None:
                    return await first_visible_locator(("input[type='password']",))

                async def fill_login_form() -> None:
                    await capture_page_text("Deputy login page before submit")
                    email_field = await find_email_field()
                    password_field = await find_password_field()
                    email_state = "password" if password_field is not None else "email"
                    if email_field is None and password_field is None:
                        diagnostics = await login_form_diagnostics()
                        page_texts.append({"label": "Deputy login form diagnostics", "length": len(diagnostics), "text": diagnostics})
                        raise RuntimeError("Could not find visible Deputy login email/password fields.")

                    if email_field is not None:
                        await email_field.fill(settings.deputy_login_email, timeout=20_000)
                        events.append("Filled Deputy login email/username field.")

                    if password_field is None:
                        if email_field is None:
                            diagnostics = await login_form_diagnostics()
                            page_texts.append({"label": "Deputy login form diagnostics", "length": len(diagnostics), "text": diagnostics})
                            raise RuntimeError("Deputy login showed no visible password field.")
                        response_start = len(login_response_events)
                        email_state = await click_login_submit(email_field, "email step")
                        await log_page_context("After email submit")
                        events.extend(await login_response_events_since(response_start))
                        password_field = await find_password_field()

                    if password_field is None:
                        visible_text = await current_body_text()
                        if email_state == "authenticated":
                            events.append("Deputy authenticated after the email transition.")
                            return
                        if email_state == "redirecting":
                            await wait_for_page_to_settle("email transition", timeout=25_000)
                            password_field = await find_password_field()
                            if password_field is None and await login_page_state() == "authenticated":
                                events.append("Deputy authenticated after the email redirect.")
                                return
                        if password_field is not None:
                            pass
                        else:
                            login_problem_message_text = _login_problem_message(visible_text)
                            diagnostics = await login_form_diagnostics()
                            page_texts.append({"label": "Deputy login page after email submit", "length": len(visible_text), "text": _safe_visible_text(visible_text)})
                            page_texts.append({"label": "Deputy login form diagnostics", "length": len(diagnostics), "text": diagnostics})
                            raise RuntimeError(login_problem_message_text)

                    await password_field.fill(settings.deputy_login_password, timeout=20_000)
                    events.append("Filled Deputy login password field.")
                    response_start = len(login_response_events)
                    await click_login_submit(password_field, "password step")
                    await log_page_context("After password submit")
                    events.extend(await login_response_events_since(response_start))

                async def password_field_visible() -> bool:
                    try:
                        return await find_password_field() is not None
                    except Exception:
                        return False

                async def log_page_context(label: str) -> None:
                    try:
                        title = await page.title()
                    except Exception:
                        title = ""
                    bits = [f"{label}: {_clean_url(page.url)}"]
                    if title:
                        bits.append(f"title={redacted_text(title)[:120]}")
                    events.append(" · ".join(bits))

                async def open_schedule_page() -> None:
                    locators = [
                        page.get_by_role("link", name=re.compile(r"^Schedule$", re.IGNORECASE)).first,
                        page.get_by_role("button", name=re.compile(r"^Schedule$", re.IGNORECASE)).first,
                        page.get_by_text("Schedule", exact=True).first,
                    ]
                    for locator in locators:
                        try:
                            if await locator.count() == 0:
                                continue
                            await locator.click(timeout=8_000)
                            events.append("Clicked Schedule navigation.")
                            await wait_for_page_to_settle("Schedule page", timeout=30_000)
                            await page.wait_for_timeout(3_000)
                            return
                        except Exception:
                            continue
                    events.append("Could not click Schedule navigation; trying roster URL.")
                    roster_url = _roster_url(settings)
                    if roster_url:
                        await page.goto(roster_url, wait_until="domcontentloaded", timeout=45_000)
                        events.append("Opened Deputy roster page URL.")
                        await wait_for_page_to_settle("Deputy roster page", timeout=35_000)
                        await page.wait_for_timeout(3_000)

                async def select_target_track(target_tracks: list[str]) -> bool:
                    if not target_tracks:
                        return False
                    body_text = await current_body_text()
                    body_lower = body_text.lower()
                    if any(track.lower() in body_lower for track in target_tracks) and "week by area" in body_lower:
                        events.append(f"Target track already appears selected: {target_tracks[0]}.")
                        return True

                    for target in target_tracks:
                        locators = [
                            page.get_by_role("button", name=re.compile(re.escape(target), re.IGNORECASE)).first,
                            page.get_by_text(target, exact=True).first,
                            page.get_by_text(target, exact=False).first,
                        ]
                        for locator in locators:
                            try:
                                if await locator.count() == 0:
                                    continue
                                await locator.click(timeout=8_000)
                                events.append(f"Clicked schedule track option: {target}.")
                                await wait_for_page_to_settle("Schedule track selection", timeout=30_000)
                                await page.wait_for_timeout(4_000)
                                body_text = await current_body_text()
                                if "week by area" in body_text.lower() or target.lower() in body_text.lower():
                                    return True
                            except Exception:
                                continue

                    try:
                        search_input = page.locator(
                            "input[type='search'], input[placeholder*='Search' i], input[aria-label*='Search' i]"
                        ).first
                        if await search_input.count() > 0:
                            await search_input.fill(target_tracks[0], timeout=8_000)
                            events.append(f"Searched schedule page for track: {target_tracks[0]}.")
                            await page.wait_for_timeout(2_000)
                            option = page.get_by_text(target_tracks[0], exact=False).first
                            if await option.count() > 0:
                                await option.click(timeout=8_000)
                                events.append(f"Selected schedule search result: {target_tracks[0]}.")
                                await wait_for_page_to_settle("Schedule search selection", timeout=30_000)
                                await page.wait_for_timeout(4_000)
                                return True
                    except Exception:
                        pass
                    events.append(f"Could not select schedule target automatically: {target_tracks[0]}.")
                    return False

                def remember_employee_id(value: Any) -> None:
                    nonlocal captured_employee_id
                    if captured_employee_id or value in (None, ""):
                        return
                    value_text = str(value).strip()
                    if value_text.isdigit() and int(value_text) > 0:
                        captured_employee_id = value_text

                async def capture_extended_own_roster() -> None:
                    nonlocal observing_initial_page
                    observing_initial_page = False
                    now = datetime.now(settings.timezone)
                    lookback_days = max(0, settings.own_roster_lookback_days)
                    lookahead_days = max(1, settings.own_roster_lookahead_days)
                    start_at = (now - timedelta(days=lookback_days)).replace(hour=0, minute=0, second=0, microsecond=0)
                    end_at = (now + timedelta(days=lookahead_days)).replace(hour=23, minute=59, second=59, microsecond=0)
                    if observed_personal_windows:
                        # Each observed request has its own scope. Never join gaps between them.
                        window_start = _personal_expansion_start(start_at, observed_personal_windows)
                    else:
                        window_start = start_at

                    employee_id = captured_employee_id
                    if not employee_id:
                        events.append("Could not identify the Deputy employee id for extended own-roster capture.")
                        own_roster_coverage.append({
                            "start_date": start_at.date().isoformat(),
                            "end_date": end_at.date().isoformat(),
                            "status": "failed",
                            "records_returned": 0,
                            "pagination_complete": False,
                            "known_shift_ids_checked": False,
                            "note": "Authenticated personal employee identity was unavailable.",
                        })
                        return

                    async def fetch_shift_window(
                        window_start: datetime,
                        window_end: datetime,
                        page_data: dict[str, Any],
                    ) -> dict[str, Any]:
                        query_data = {
                            "start": window_start.isoformat(),
                            "end": window_end.isoformat(),
                            "employee": employee_id,
                            "published": "TRUE",
                        }
                        if page_data.get("cursor"):
                            query_data["cursor"] = str(page_data["cursor"])
                        query = urlencode(query_data)
                        path = f"/api/management/v2/shifts?{query}"
                        return await page.evaluate(
                            """
                            async (path) => {
                              const response = await fetch(path, {
                                credentials: "include",
                                headers: { "accept": "application/json" }
                              });
                              let body = null;
                              try { body = await response.json(); } catch (error) {}
                              return { ok: response.status === 200, status: response.status, body };
                            }
                            """,
                            path,
                        )

                    initial_shift_ids = set(extracted_shifts_by_id)
                    request_count = 0
                    failed_requests = 0
                    rows_seen = 0
                    paged_windows = 0
                    while window_start <= end_at:
                        personal_expansion["attempted_windows"] += 1
                        window_end = min(
                            window_start + timedelta(days=6, hours=23, minutes=59, seconds=59),
                            end_at,
                        )
                        try:
                            pagination = await _paginate_schedule_search(
                                lambda page_data: fetch_shift_window(window_start, window_end, page_data),
                                {},
                            )
                        except Exception as exc:
                            failed_requests += 1
                            own_roster_coverage.append({
                                "start_date": window_start.date().isoformat(),
                                "end_date": window_end.date().isoformat(),
                                "status": "failed",
                                "records_returned": 0,
                                "pagination_complete": False,
                                "known_shift_ids_checked": False,
                                "note": "Request failed.",
                            })
                            events.append(
                                "Extended own-roster capture failed for "
                                f"{window_start.date().isoformat()} to {window_end.date().isoformat()}: "
                                f"{redacted_text(str(exc))[:180]}."
                            )
                            window_start = (window_end + timedelta(seconds=1)).replace(
                                hour=0,
                                minute=0,
                                second=0,
                                microsecond=0,
                            )
                            continue

                        pages = pagination.get("pages") or []
                        request_count += max(1, len(pages))
                        status = int(pagination.get("status") or 0)
                        complete = bool(pagination.get("complete")) and _verified_personal_window(
                            {"employee": employee_id, "published": "TRUE",
                             "start": window_start.isoformat(), "end": window_end.isoformat()},
                            pages, employee_id, settings.timezone,
                        )
                        if not pages and not complete:
                            failed_requests += 1
                            own_roster_coverage.append({
                                "start_date": window_start.date().isoformat(),
                                "end_date": window_end.date().isoformat(),
                                "status": "failed",
                                "records_returned": 0,
                                "pagination_complete": False,
                                "known_shift_ids_checked": False,
                                "note": str(pagination.get("error") or f"HTTP {status or 'unknown'}.")[:200],
                            })
                            events.append(
                                "Extended own-roster capture returned "
                                f"HTTP {status or 'unknown'} for "
                                f"{window_start.date().isoformat()} to {window_end.date().isoformat()}."
                            )
                            if _personal_endpoint_forbidden(status):
                                personal_expansion["stopped_after_permission_failure"] = True
                                events.append(
                                    "Extended personal endpoint is unavailable for this authenticated session; "
                                    "remaining equivalent weekly requests were skipped."
                                )
                                break
                            window_start = (window_end + timedelta(seconds=1)).replace(
                                hour=0,
                                minute=0,
                                second=0,
                                microsecond=0,
                            )
                            continue

                        shifts: list[dict[str, Any]] = []
                        for body in pages:
                            if _is_successful_personal_shift_response(200, body):
                                shifts.extend(_extract_management_shifts(body))
                        rows_seen += len(shifts)
                        if len(pages) > 1:
                            paged_windows += 1
                        own_roster_coverage.append({
                            "start_date": window_start.date().isoformat(),
                            "end_date": window_end.date().isoformat(),
                            "status": "complete" if complete else "partial",
                            "records_returned": len(shifts),
                            "pagination_complete": complete,
                            "employee_id": employee_id,
                            "known_shift_ids_checked": False,
                            "note": (
                                f"Completed {len(pages)} page(s)."
                                if complete
                                else f"Retained {len(pages)} page(s); {pagination.get('error') or 'pagination incomplete'}."
                            ),
                        })
                        if complete:
                            personal_expansion["successful_windows"] += 1
                        for shift in shifts:
                            shift_id = str(shift.get("id") or "")
                            if not shift_id:
                                continue
                            if str(shift.get("employee")) == employee_id:
                                extracted_shifts_by_id[shift_id] = shift
                        if _personal_endpoint_forbidden(status):
                            personal_expansion["stopped_after_permission_failure"] = True
                            break
                        window_start = (window_end + timedelta(seconds=1)).replace(
                            hour=0,
                            minute=0,
                            second=0,
                            microsecond=0,
                        )

                    added = len(set(extracted_shifts_by_id) - initial_shift_ids)
                    events.append(
                        "Extended own-roster capture covered "
                        f"future windows through {end_at.date().isoformat()} "
                        f"in {request_count} weekly requests, saw {rows_seen} shift rows, "
                        f"and added {added} shift rows."
                    )
                    if failed_requests:
                        events.append(f"Extended own-roster capture had {failed_requests} failed weekly requests.")
                    if paged_windows:
                        events.append(
                            "Deputy returned pagination cursors inside "
                            f"{paged_windows} weekly own-roster windows."
                        )

                def schedule_capture_bounds() -> tuple[datetime, datetime]:
                    now = datetime.now(settings.timezone)
                    lookback_days = min(max(0, settings.own_roster_lookback_days), DIRECT_SCHEDULE_LOOKBACK_DAYS)
                    lookahead_days = min(max(1, settings.own_roster_lookahead_days), DIRECT_SCHEDULE_LOOKAHEAD_DAYS)
                    start_at = (now - timedelta(days=lookback_days)).replace(
                        hour=0,
                        minute=0,
                        second=0,
                        microsecond=0,
                    )
                    start_at = start_at - timedelta(days=start_at.weekday())
                    end_at = (now + timedelta(days=lookahead_days)).replace(
                        hour=23,
                        minute=59,
                        second=59,
                        microsecond=0,
                    )
                    return start_at, end_at

                def schedule_capture_windows(
                    start_at: datetime,
                    end_at: datetime,
                    *,
                    native: bool = False,
                ) -> list[dict[str, str]]:
                    """Describe every weekly request before any shared request is made."""
                    windows: list[dict[str, str]] = []
                    window_start = start_at
                    while window_start <= end_at:
                        weekly_end = window_start + timedelta(days=6, hours=23, minutes=59, seconds=59)
                        window_end = weekly_end if native else min(weekly_end, end_at)
                        windows.append({
                            "start_date": window_start.date().isoformat(),
                            "end_date": window_end.date().isoformat(),
                        })
                        window_start = (weekly_end + timedelta(seconds=1)).replace(
                            hour=0, minute=0, second=0, microsecond=0
                        )
                    return windows

                shared_capture_start_at, shared_capture_end_at = schedule_capture_bounds()
                shared_capture_expected_windows = schedule_capture_windows(
                    shared_capture_start_at, shared_capture_end_at
                )
                native_capture_expected_windows = schedule_capture_windows(
                    shared_capture_start_at, shared_capture_end_at, native=True
                )

                async def fetch_schedule_search(body_data: dict[str, Any]) -> dict[str, Any]:
                    return await page.evaluate(
                        """
                        async ({ path, body }) => {
                          const response = await fetch(path, {
                            method: "POST",
                            credentials: "include",
                            headers: {
                              "accept": "application/json",
                              "content-type": "application/json"
                            },
                            body: JSON.stringify({ data: body })
                          });
                          let payload = null;
                          try { payload = await response.json(); } catch (error) {}
                          return { ok: response.ok, status: response.status, body: payload };
                        }
                        """,
                        {"path": "/api/schedule/v2/me/shifts:search", "body": body_data},
                    )

                async def fetch_management_rosters(body_data: dict[str, Any]) -> dict[str, Any]:
                    return await page.evaluate(
                        """
                        async ({ path, body }) => {
                          const response = await fetch(path, {
                            method: "POST",
                            credentials: "include",
                            headers: {
                              "accept": "application/json",
                              "content-type": "application/json"
                            },
                            body: JSON.stringify(body)
                          });
                          let payload = null;
                          try { payload = await response.json(); } catch (error) {}
                          return { ok: response.ok, status: response.status, body: payload };
                        }
                        """,
                        {"path": "/api/management/v2/shifts:getRosters", "body": body_data},
                    )

                def store_schedule_search_body(body: Any) -> int:
                    for area in _extract_area_refs(body):
                        area_id = str(area.get("id") or "")
                        if area_id:
                            area_refs_by_id[area_id] = area
                    shifts = _extract_schedule_shifts(body)
                    for shift in shifts:
                        shift_id = str(shift.get("id") or "")
                        if shift_id:
                            extracted_schedule_shifts_by_id.setdefault(shift_id, shift)
                            direct_schedule_ids.add(shift_id)
                    return len(shifts)

                async def capture_expanded_area_refs() -> None:
                    paths = [
                        "/api/management/v2/areas?limit=50000&excludeSoft=0",
                        "/api/management/v2/areas?limit=50000",
                        "/api/management/v2/locations?limit=50000&excludeSoft=0",
                        "/api/management/v2/locations?limit=50000",
                    ]
                    initial_area_ids = set(area_refs_by_id)
                    initial_location_ids = set(location_refs_by_id)
                    request_count = 0
                    failed_requests = 0
                    for path in paths:
                        try:
                            result = await page.evaluate(
                                """
                                async (path) => {
                                  const response = await fetch(path, {
                                    credentials: "include",
                                    headers: { "accept": "application/json" }
                                  });
                                  let payload = null;
                                  try { payload = await response.json(); } catch (error) {}
                                  return { ok: response.ok, status: response.status, body: payload };
                                }
                                """,
                                path,
                            )
                        except Exception as exc:
                            failed_requests += 1
                            events.append(
                                "Expanded area reference capture failed: "
                                f"{redacted_text(str(exc))[:180]}."
                            )
                            continue

                        request_count += 1
                        body = result.get("body") if isinstance(result, dict) else None
                        status = int(result.get("status") or 0) if isinstance(result, dict) else 0
                        if not isinstance(result, dict) or not result.get("ok"):
                            failed_requests += 1
                            events.append(
                                f"Expanded area reference capture returned HTTP {status or 'unknown'}."
                            )
                            continue
                        for area in _extract_area_refs(body):
                            area_id = str(area.get("id") or "")
                            if area_id:
                                area_refs_by_id[area_id] = area
                        for location in _extract_location_refs(body):
                            location_id = str(location.get("id") or "")
                            if location_id:
                                location_refs_by_id[location_id] = location

                    added = len(set(area_refs_by_id) - initial_area_ids)
                    locations_added = len(set(location_refs_by_id) - initial_location_ids)
                    events.append(
                        "Expanded area reference capture checked "
                        f"{request_count} reference endpoints and added {added} area refs "
                        f"and {locations_added} location refs."
                    )
                    if failed_requests:
                        events.append(f"Expanded reference capture had {failed_requests} failed requests.")

                async def capture_management_schedule_rosters() -> None:
                    """Read the observed default Schedule contract, as positive-only evidence."""
                    nonlocal native_schedule_response_count, native_schedule_rows_seen, native_endpoint_status
                    start_at, end_at = shared_capture_start_at, shared_capture_end_at
                    window_start = start_at
                    rows_seen = 0
                    while window_start <= end_at:
                        next_week_start = window_start + timedelta(days=7)
                        body_data = {
                            "start": window_start.isoformat(),
                            "end": next_week_start.isoformat(),
                            "includeEmployeePhoto": True,
                            "expandMetadata": True,
                        }
                        try:
                            result = await fetch_management_rosters(body_data)
                        except Exception as exc:
                            result = {"ok": False, "status": 0, "body": None, "error": redacted_text(str(exc))[:180]}
                        body = result.get("body") if isinstance(result, dict) else None
                        status = int(result.get("status") or 0) if isinstance(result, dict) else 0
                        valid = (
                            isinstance(result, dict)
                            and bool(result.get("ok"))
                            and isinstance(body, dict)
                            and bool(body.get("success"))
                            and isinstance((body.get("data") or {}).get("shifts"), list)
                        )
                        shifts = _extract_schedule_shifts(body) if valid else []
                        meaningful = [shift for shift in shifts if _meaningful_management_schedule_shift(shift)]
                        if valid:
                            native_endpoint_status = "available"
                            native_schedule_response_count += 1
                            native_schedule_rows_seen += len(meaningful)
                            for shift in meaningful:
                                shift_id = str(shift.get("id") or "")
                                if not shift_id:
                                    continue
                                extracted_schedule_shifts_by_id[shift_id] = shift
                                native_schedule_ids.add(shift_id)
                            rows_seen += len(meaningful)
                        management_schedule_coverage.append({
                            "start_date": window_start.date().isoformat(),
                            "end_date": (next_week_start - timedelta(days=1)).date().isoformat(),
                            "status": "complete" if valid else "partial",
                            "row_count": len(meaningful),
                            "note": "Deterministic getRosters completed." if valid else (
                                f"Deterministic getRosters incomplete: {str((result or {}).get('error') or (result or {}).get('status') or 'invalid response')[:180]}."
                            ),
                        })
                        if status in {401, 403, 429}:
                            native_endpoint_status = "forbidden" if status in {401, 403} else "rate_limited"
                            events.append(
                                f"Stopped native getRosters after HTTP {status}; direct schedule coverage remains eligible."
                            )
                            break
                        if status >= 500 or status == 0:
                            native_endpoint_status = "transient_failure"
                            events.append("Stopped native getRosters after one transient failure; direct schedule coverage remains eligible.")
                            break
                        window_start = next_week_start
                    events.append(
                        "Deterministic getRosters covered "
                        f"{start_at.date().isoformat()} to {end_at.date().isoformat()} "
                        f"in {len(management_schedule_coverage)} weekly requests and saw {rows_seen} meaningful rows."
                    )

                async def capture_direct_schedule_searches() -> None:
                    location_ids = _direct_schedule_location_ids(location_refs_by_id)
                    travel_location_ids = _travel_family_location_ids(
                        area_refs_by_id,
                        extracted_shifts_by_id,
                        extracted_schedule_shifts_by_id,
                    )
                    start_at, end_at = shared_capture_start_at, shared_capture_end_at
                    initial_shift_ids = set(extracted_schedule_shifts_by_id)
                    request_count = 0
                    all_request_count = 0
                    failed_requests = 0
                    rows_seen = 0
                    window_start = start_at

                    while window_start <= end_at:
                        window_end = min(
                            window_start + timedelta(days=6, hours=23, minutes=59, seconds=59),
                            end_at,
                        )
                        body_data = {
                            "start": window_start.isoformat(),
                            "end": window_end.isoformat(),
                            "expandMetadata": True,
                            "locationMode": "ALL",
                            "locationIds": [],
                        }
                        page_result = await _paginate_schedule_search(fetch_schedule_search, body_data)
                        page_count = len(page_result["pages"])
                        request_count += max(1, page_count)
                        all_request_count += max(1, page_count)
                        status = int(page_result.get("status") or 0)
                        for body in page_result["pages"]:
                            rows_seen += store_schedule_search_body(body)
                        direct_complete = False
                        direct_note = ""
                        if page_result["pages"]:
                            if page_result["complete"]:
                                direct_complete = True
                                direct_note = "All-locations schedule capture completed."
                                schedule_coverage.append(
                                    {
                                        "start_date": window_start.date().isoformat(),
                                        "end_date": window_end.date().isoformat(),
                                        "mode": "all",
                                        "location_ids": [],
                                        "excluded_location_ids": travel_location_ids,
                                    }
                                )
                            else:
                                direct_note = f"All-locations schedule capture incomplete: {page_result.get('error') or 'later page failed'}."
                                events.append(
                                    "Direct all-locations schedule pagination was partial for "
                                    f"{window_start.date().isoformat()} to {window_end.date().isoformat()}; "
                                    f"{page_result.get('error') or 'later page failed'}; saved pages were retained without pruning."
                                )
                        elif location_ids:
                            failed_requests += 1
                            events.append(
                                "Direct all-locations schedule search returned "
                                f"HTTP {status or 'unknown'} for "
                                f"{window_start.date().isoformat()} to {window_end.date().isoformat()}; "
                                "falling back to selected racing locations."
                            )
                            fallback_complete = True
                            for batch_location_ids in _chunks(location_ids, DIRECT_SCHEDULE_LOCATION_BATCH_SIZE):
                                fallback_body = {
                                    "start": window_start.isoformat(),
                                    "end": window_end.isoformat(),
                                    "expandMetadata": True,
                                    "locationMode": "SELECTED",
                                    "locationIds": batch_location_ids,
                                }
                                fallback_result = await _paginate_schedule_search(fetch_schedule_search, fallback_body)
                                request_count += max(1, len(fallback_result["pages"]))
                                fallback_status = int(fallback_result.get("status") or 0)
                                if not fallback_result["pages"]:
                                    fallback_complete = False
                                    failed_requests += 1
                                    events.append(
                                        "Selected-location schedule search returned "
                                        f"HTTP {fallback_status or 'unknown'} for "
                                        f"{window_start.date().isoformat()} to {window_end.date().isoformat()}."
                                    )
                                    continue
                                for fallback_payload in fallback_result["pages"]:
                                    rows_seen += store_schedule_search_body(fallback_payload)
                                if fallback_result["complete"]:
                                    schedule_coverage.append(
                                        {
                                            "start_date": window_start.date().isoformat(),
                                            "end_date": window_end.date().isoformat(),
                                            "mode": "selected",
                                            "location_ids": list(batch_location_ids),
                                        }
                                    )
                                else:
                                    fallback_complete = False
                                    events.append(
                                        "Selected-location schedule pagination was partial for "
                                        f"{window_start.date().isoformat()} to {window_end.date().isoformat()}; "
                                        f"{fallback_result.get('error') or 'later page failed'}; saved pages were retained without pruning."
                                    )
                            direct_complete = fallback_complete
                            direct_note = (
                                "Selected-location fallback completed."
                                if direct_complete
                                else "Selected-location fallback was incomplete."
                            )
                        else:
                            failed_requests += 1
                            events.append(
                                "Direct schedule search returned "
                                f"HTTP {status or 'unknown'} and no fallback location list was available for "
                                f"{window_start.date().isoformat()} to {window_end.date().isoformat()}."
                            )
                            direct_note = "All-locations schedule capture failed and no fallback location list was available."

                        direct_schedule_coverage.append({
                            "start_date": window_start.date().isoformat(),
                            "end_date": window_end.date().isoformat(),
                            "status": "complete" if direct_complete else "partial",
                            "note": direct_note,
                        })

                        if not travel_location_ids:
                            travel_schedule_coverage.append({
                                "start_date": window_start.date().isoformat(),
                                "end_date": window_end.date().isoformat(),
                                "location_ids": [], "status": "unavailable",
                                "note": "No recognised Travel participant locations were available for dedicated capture.",
                            })
                        else:
                            travel_complete = True
                            travel_error = ""
                            for batch_location_ids in _chunks(travel_location_ids, DIRECT_SCHEDULE_LOCATION_BATCH_SIZE):
                                travel_body = {
                                    "start": window_start.isoformat(),
                                    "end": window_end.isoformat(),
                                    "expandMetadata": True,
                                    "locationMode": "SELECTED",
                                    "locationIds": batch_location_ids,
                                }
                                travel_result = await _paginate_schedule_search(fetch_schedule_search, travel_body)
                                request_count += max(1, len(travel_result["pages"]))
                                for travel_payload in travel_result["pages"]:
                                    rows_seen += store_schedule_search_body(travel_payload)
                                if not travel_result["complete"]:
                                    travel_complete = False
                                    travel_error = str(travel_result.get("error") or "selected Travel query failed")
                                    failed_requests += 1
                                    continue
                                schedule_coverage.append({
                                    "start_date": window_start.date().isoformat(),
                                    "end_date": window_end.date().isoformat(),
                                    "mode": "selected",
                                    "location_ids": list(batch_location_ids),
                                })
                            travel_schedule_coverage.append({
                                "start_date": window_start.date().isoformat(),
                                "end_date": window_end.date().isoformat(),
                                "location_ids": travel_location_ids,
                                "status": "complete" if travel_complete else "partial",
                                "note": "Dedicated Travel selected-location capture completed."
                                if travel_complete else f"Dedicated Travel selected-location capture incomplete: {travel_error}.",
                            })
                            if not travel_complete:
                                events.append(
                                    "Dedicated Travel schedule capture was incomplete for "
                                    f"{window_start.date().isoformat()} to {window_end.date().isoformat()}; "
                                    "prior Travel evidence was retained without pruning."
                                )

                        window_start = (window_end + timedelta(seconds=1)).replace(
                            hour=0,
                            minute=0,
                            second=0,
                            microsecond=0,
                        )

                    added = len(set(extracted_schedule_shifts_by_id) - initial_shift_ids)
                    events.append(
                        "Direct schedule search covered "
                        f"{start_at.date().isoformat()} to {end_at.date().isoformat()} "
                        f"using {all_request_count} all-location request windows"
                        f"{f' plus selected-location fallback across {len(location_ids)} racing locations' if request_count > all_request_count else ''} "
                        f"in {request_count} total requests, "
                        f"saw {rows_seen} crew rows, and added {added} crew rows."
                    )
                    if failed_requests:
                        events.append(f"Direct schedule search had {failed_requests} failed batched requests.")

                async def retry_personal_events_missing_from_schedule() -> None:
                    role_aliases = {
                        "dir": "director", "director": "director", "svt": "soundvt",
                        "soundvt": "soundvt", "sound": "sound", "vt": "vt",
                        "ccu1": "ccu1", "ccu2": "ccu2", "eng": "eng",
                        "engineer": "eng", "side1": "side1", "sideone": "side1",
                        "side2": "side2", "sidetwo": "side2", "headon": "headon",
                        "back": "back", "start": "start", "turn": "turn", "rts": "rts",
                    }

                    def role_key(value: Any) -> str:
                        raw = re.sub(r"[^a-z0-9]+", "", str(value or "").lower())
                        return role_aliases.get(raw, raw)

                    core_positions = {
                        "side1", "side2", "headon", "back", "start", "turn",
                        "rts", "director", "sound", "soundvt", "vt", "ccu1",
                        "ccu2", "eng",
                    }

                    now_date = datetime.now(settings.timezone).date()
                    candidates: dict[tuple[str, int], set[str]] = {}
                    for own_shift in extracted_shifts_by_id.values():
                        start_text = str(own_shift.get("start") or "")
                        date_text = start_text[:10]
                        try:
                            shift_date = datetime.fromisoformat(start_text).date()
                        except ValueError:
                            continue
                        if shift_date < now_date:
                            continue
                        area = area_refs_by_id.get(str(own_shift.get("area") or ""), {})
                        location_id = own_shift.get("location") or own_shift.get("locationId") or own_shift.get("areaLocationId") or area.get("locationId")
                        try:
                            location_id = int(location_id)
                        except (TypeError, ValueError):
                            continue
                        position = role_key(own_shift.get("areaName") or area.get("name") or own_shift.get("roleName") or own_shift.get("role"))
                        if position not in set(role_aliases.values()):
                            continue
                        candidates.setdefault((date_text, location_id), set()).add(position)

                    for (date_text, location_id), personal_positions in sorted(candidates.items()):
                        captured_positions = set()
                        for schedule_shift in extracted_schedule_shifts_by_id.values():
                            if str(schedule_shift.get("start") or "")[:10] != date_text:
                                continue
                            area = area_refs_by_id.get(str(schedule_shift.get("area") or ""), {})
                            schedule_location = schedule_shift.get("location") or schedule_shift.get("locationId") or schedule_shift.get("areaLocationId") or area.get("locationId")
                            if str(schedule_location or "") != str(location_id):
                                continue
                            captured_positions.add(role_key(schedule_shift.get("areaName") or area.get("name")))
                        expected_positions = {
                            role_key(area.get("name"))
                            for area in area_refs_by_id.values()
                            if str(area.get("locationId") or "") == str(location_id)
                            and role_key(area.get("name")) in core_positions
                        }
                        missing = sorted((personal_positions | expected_positions) - captured_positions)
                        if not missing:
                            continue
                        day_start = datetime.fromisoformat(f"{date_text}T00:00:00").replace(tzinfo=settings.timezone)
                        day_end = day_start.replace(hour=23, minute=59, second=59)
                        body_data = {
                            "start": day_start.isoformat(),
                            "end": day_end.isoformat(),
                            "expandMetadata": True,
                            "locationMode": "SELECTED",
                            "locationIds": [location_id],
                        }
                        result = await _paginate_schedule_search(fetch_schedule_search, body_data)
                        complete = bool(result["complete"])
                        recovered_count = sum(store_schedule_search_body(body) for body in result["pages"])
                        event_retry_coverage.append({
                            "date": date_text, "location_id": location_id,
                            "status": "complete" if complete else "partial",
                            "missing_positions": missing, "rows_returned": recovered_count,
                            "note": "Selected-location retry completed." if complete else f"Selected-location retry was incomplete: {result.get('error') or 'unknown error'}.",
                        })
                        if complete:
                            schedule_coverage.append({
                                "start_date": date_text, "end_date": date_text,
                                "mode": "selected", "location_ids": [location_id],
                            })
                        events.append(
                            f"Retried {date_text} at location {location_id} for missing personal positions: "
                            f"{', '.join(missing)}; recovered {recovered_count} rows."
                        )

                async def capture_response(response: Any) -> None:
                    nonlocal native_schedule_response_count, native_schedule_rows_seen, personal_capture_success
                    try:
                        response_url = response.url
                        if _is_login_diagnostic_url(response_url, settings) and len(login_response_events) < 16:
                            login_response_events.append(
                                f"Login response: {response.request.method} {response.status} {_clean_url(response_url)}"
                            )
                        if not _is_deputy_api_url(response_url, settings):
                            return
                        if not _is_relevant_deputy_api_url(response_url):
                            return
                        content_type = (response.headers.get("content-type") or "").lower()
                        if "json" not in content_type:
                            return
                        try:
                            data = await response.json()
                        except Exception:
                            return
                        is_native_schedule_response = "/api/management/v2/shifts:getRosters" in response_url
                        is_schedule_response = _is_schedule_api_url(response_url) or is_native_schedule_response
                        is_personal_shift_response = (
                            include_personal
                            and urlsplit(response_url).path.rstrip("/") == "/api/management/v2/shifts"
                        )
                        if observing_initial_page and is_personal_shift_response and _is_successful_personal_shift_response(
                            response.status, data
                        ):
                            query_items = parse_qsl(urlsplit(response_url).query, keep_blank_values=True)
                            query_params = dict(query_items)
                            remember_employee_id(query_params.get("employee"))
                            if not captured_employee_id or query_params.get("employee") != captured_employee_id:
                                return
                            personal_capture_success = True
                            for shift in _extract_management_shifts(data):
                                if shift.get("id") and str(shift.get("employee")) == captured_employee_id:
                                    extracted_shifts_by_id[str(shift["id"])] = shift
                            try:
                                observed_start = datetime.fromisoformat(str(query_params.get("start") or ""))
                                observed_end = datetime.fromisoformat(str(query_params.get("end") or ""))
                            except ValueError:
                                pass
                            else:
                                if observed_start.tzinfo is None:
                                    observed_start = observed_start.replace(tzinfo=settings.timezone)
                                if observed_end.tzinfo is None:
                                    observed_end = observed_end.replace(tzinfo=settings.timezone)
                                observed_start = observed_start.astimezone(settings.timezone)
                                observed_end = observed_end.astimezone(settings.timezone)
                                observed_personal_windows.append((observed_start, observed_end))
                                verified = (
                                    response.status == 200 and response.request.method.upper() == "GET"
                                    and len(query_items) == len(query_params)
                                    and _verified_personal_window(
                                        query_params, [data], captured_employee_id, settings.timezone,
                                    )
                                )
                                own_roster_coverage.append({
                                    "start_date": observed_start.date().isoformat(),
                                    "end_date": observed_end.date().isoformat(),
                                    "employee_id": captured_employee_id,
                                    "status": "complete" if verified else "partial",
                                    "records_returned": len(data["data"]),
                                    "pagination_complete": verified,
                                    "known_shift_ids_checked": False,
                                    "note": "Verified personal page." if verified else "Positive evidence only.",
                                })
                        sample_kwargs = (
                            {
                                "max_depth": SCHEDULE_SAMPLE_DEPTH,
                                "max_list_items": SCHEDULE_SAMPLE_LIST_ITEMS,
                                "max_text": SCHEDULE_SAMPLE_TEXT,
                            }
                            if is_schedule_response
                            else {}
                        )
                        captured_item = {
                            "url": _clean_url(response_url),
                            "method": response.request.method,
                            "status": response.status,
                            "shape": _top_level_shape(data),
                            "sample": _safe_json_sample(data, **sample_kwargs),
                        }
                        if is_schedule_response and response.request.method.upper() in {"POST", "PUT", "PATCH"}:
                            post_data = response.request.post_data or ""
                            try:
                                captured_item["request_sample"] = _safe_json_sample(json.loads(post_data), **sample_kwargs)
                            except ValueError:
                                captured_item["request_sample"] = redacted_text(post_data[:SCHEDULE_SAMPLE_TEXT])
                        if len(captured) < MAX_CAPTURED_RESPONSES:
                            captured.append(captured_item)
                        if is_native_schedule_response and include_shared:
                            # getRosters is positive-only evidence until its request scope is verified.
                            native_schedule_response_count += 1
                            native_shifts = _extract_schedule_shifts(data)
                            native_schedule_rows_seen += len(native_shifts)
                            for shift in native_shifts:
                                shift_id = str(shift.get("id") or "")
                                if shift_id:
                                    extracted_schedule_shifts_by_id[shift_id] = shift
                                    native_schedule_ids.add(shift_id)

                        if "/api/management/v2/areas" in response_url:
                            query_params = dict(parse_qsl(urlsplit(response_url).query))
                            for area in _extract_area_refs(data):
                                area_id = str(area.get("id") or "")
                                if area_id:
                                    area_refs_by_id[area_id] = area
                        if "/api/management/v2/locations" in response_url:
                            for location in _extract_location_refs(data):
                                location_id = str(location.get("id") or "")
                                if location_id:
                                    location_refs_by_id[location_id] = location
                        if "/api/schedule/v2/components/filters" in response_url:
                            for location in _extract_location_refs(data):
                                location_id = str(location.get("id") or "")
                                if location_id:
                                    location_refs_by_id[location_id] = location
                        if include_shared and is_schedule_response and not is_native_schedule_response:
                            for area in _extract_area_refs(data):
                                area_id = str(area.get("id") or "")
                                if area_id:
                                    area_refs_by_id[area_id] = area
                            for shift in _extract_schedule_shifts(data):
                                shift_id = str(shift.get("id") or "")
                                if shift_id:
                                    extracted_schedule_shifts_by_id[shift_id] = shift
                    except Exception as exc:
                        events.append(f"Skipped one Deputy response during capture: {redacted_text(str(exc))[:180]}.")

                page.on("response", capture_response)
                await page.goto(login_url, wait_until="domcontentloaded", timeout=45_000)
                events.append("Opened Deputy login page.")
                await log_page_context("Login page")

                await fill_login_form()

                login_still_visible = await password_field_visible()
                if login_still_visible:
                    visible_text = await current_body_text()
                    login_problem_message = _login_problem_message(visible_text)
                    page_texts.append(
                        {
                            "label": "Deputy login page after submit",
                            "length": len(visible_text),
                            "text": _safe_visible_text(visible_text),
                        }
                    )
                    events.append(login_problem_message)
                else:
                    await page.goto(normalize_deputy_web_url(settings.deputy_web_url), wait_until="domcontentloaded", timeout=45_000)
                    events.append("Opened Deputy web app.")
                    await wait_for_page_to_settle("Deputy web app", timeout=35_000)
                    await log_page_context("Deputy web app")
                    await capture_page_text("Deputy web app")

                    if include_shared:
                        await open_schedule_page()
                        await capture_page_text("Deputy selected schedule page")
                        selected_all_locations = await select_target_track(list(ALL_LOCATIONS_SCHEDULE_TARGETS))
                        if selected_all_locations:
                            await capture_page_text("Deputy all locations schedule page")
                        elif target_track_groups:
                            events.append("All Locations was not selectable; falling back to upcoming roster locations.")
                            for target_tracks in target_track_groups:
                                selected = await select_target_track(target_tracks)
                                if selected:
                                    await capture_page_text(f"Deputy selected schedule page - {target_tracks[0]}")
                        else:
                            await capture_page_text("Deputy selected schedule page")

                        await page.wait_for_timeout(4_000)
                    if include_personal:
                        await capture_extended_own_roster()
                    if include_shared:
                        await capture_expanded_area_refs()
                        await capture_management_schedule_rosters()
                        await capture_direct_schedule_searches()
                        if include_personal:
                            await retry_personal_events_missing_from_schedule()
            finally:
                if context is not None:
                    await context.close()
                if browser is not None:
                    await browser.close()
    except Exception as exc:
        events.append(f"Capture stopped: {redacted_text(str(exc))}")

    captured_at = datetime.now(settings.timezone).isoformat(timespec="seconds")
    extracted_schedule_shifts = sorted(
        extracted_schedule_shifts_by_id.values(),
        key=lambda item: (str(item.get("start") or ""), str(item.get("id") or "")),
    )
    used_area_ids = {str(shift.get("area") or "") for shift in extracted_schedule_shifts}
    used_area_ids.update(str(shift.get("area") or "") for shift in extracted_shifts_by_id.values())
    area_refs = sorted(
        (area for area_id, area in area_refs_by_id.items() if area_id in used_area_ids),
        key=lambda item: (
            int(item.get("rosterSortOrder") or 999999),
            str(item.get("name") or ""),
            str(item.get("id") or ""),
        ),
    )
    location_refs = sorted(
        location_refs_by_id.values(),
        key=lambda item: (
            str(item.get("name") or ""),
            str(item.get("id") or ""),
        ),
    )
    for shift in extracted_schedule_shifts:
        area_ref = area_refs_by_id.get(str(shift.get("area") or ""))
        if area_ref:
            shift["areaName"] = area_ref.get("name") or ""
            shift["areaLocationId"] = area_ref.get("locationId")
            shift["areaRosterSortOrder"] = area_ref.get("rosterSortOrder")

    events.append(
        "Native getRosters: "
        f"responses {native_schedule_response_count}, rows seen {native_schedule_rows_seen}, "
        f"unique rows added {len(native_schedule_ids)}. Direct schedule search: "
        f"unique rows {len(direct_schedule_ids)}. Native-only rows: "
        f"{len(native_schedule_ids - direct_schedule_ids)}. Direct-only rows: "
        f"{len(direct_schedule_ids - native_schedule_ids)}."
    )
    events.append(
        "Dedicated Travel locations: "
        + ", ".join(
            str(location_id)
            for location_id in _travel_family_location_ids(
                area_refs_by_id, extracted_shifts_by_id, extracted_schedule_shifts_by_id
            )
        )
    )

    payload = {
        "captured_at": captured_at,
        "status": "login_failed" if login_problem_message else ("ok" if captured else "empty"),
        "events": events,
        "responses": captured,
        "page_texts": page_texts,
        "areas": area_refs,
        "locations": location_refs,
        "extracted_shifts": sorted(
            extracted_shifts_by_id.values(),
            key=lambda item: (str(item.get("start") or ""), str(item.get("id") or "")),
        ),
        "extracted_schedule_shifts": extracted_schedule_shifts,
        "native_schedule_shift_ids": sorted(native_schedule_ids),
        "direct_schedule_shift_ids": sorted(direct_schedule_ids),
        "schedule_coverage": schedule_coverage,
        "direct_schedule_coverage": direct_schedule_coverage,
        "management_schedule_coverage": management_schedule_coverage,
        "travel_schedule_coverage": travel_schedule_coverage,
        "shared_capture_expected_windows": shared_capture_expected_windows if include_shared else [],
        "native_capture_expected_windows": native_capture_expected_windows if include_shared else [],
        "own_roster_coverage": own_roster_coverage,
        "authenticated_employee_id": captured_employee_id,
        "personal_expansion": personal_expansion,
        "personal_capture_success": bool(
            include_personal
            and (
                personal_capture_success
                or any(
                    isinstance(item, dict)
                    and (
                        str(item.get("status") or "") == "complete"
                        or int(item.get("records_returned") or 0) > 0
                    )
                    for item in own_roster_coverage
                )
            )
        ),
        "event_retry_coverage": event_retry_coverage,
        "capture_scope": (
            "shared_and_personal" if include_shared and include_personal
            else "shared_only" if include_shared
            else "personal_only"
        ),
        "native_endpoint_status": native_endpoint_status,
    }
    payload["shared_capture_source"] = shared_capture_qualification(payload)
    payload["shared_capture_success"] = bool(include_shared and payload["shared_capture_source"])
    if login_problem_message:
        payload["auth_status"] = "login_failed"
        return DeputyWebCaptureResult(
            status="login_failed",
            message=login_problem_message,
            payload=payload,
        )
    if captured:
        return DeputyWebCaptureResult(
            status="ok",
            message=f"Captured {len(captured)} Deputy JSON responses. Review the web diagnostics below.",
            payload=payload,
        )
    return DeputyWebCaptureResult(
        status="empty",
        message="No Deputy JSON responses were captured. The login may require MFA/SSO, or the page may not expose roster data through this path.",
        payload=payload,
    )


async def capture_and_save_deputy_web(
    settings: Settings | None = None,
    owner_user_id: int | None = None,
    *,
    include_shared: bool = True,
    include_personal: bool = True,
) -> dict[str, object]:
    settings = settings or get_settings()
    saved_own_shift_rows = 0
    own_shift_rows_created = 0
    own_shift_rows_updated = 0
    saved_schedule_rows = 0
    removed_schedule_rows = 0
    try:
        result = await run_deputy_web_capture(
            settings,
            include_shared=include_shared,
            include_personal=include_personal,
        )
    except Exception as exc:
        message = f"Deputy web capture failed: {redacted_text(str(exc))[:220]}"
        payload = {
            "captured_at": datetime.now(settings.timezone).isoformat(timespec="seconds"),
            "status": "error",
            "events": [message],
            "responses": [],
        }
        payload_text = json.dumps(payload, ensure_ascii=True)
        save_deputy_web_capture_diagnostic(
            owner_user_id=owner_user_id,
            captured_at=str(payload.get("captured_at") or ""),
            status="error",
            message=message,
            payload=payload_text,
        )
        return {
            "status": "error",
            "message": message,
            "saved_own_shift_rows": 0,
            "own_shift_rows_created": 0,
            "own_shift_rows_updated": 0,
            "saved_schedule_rows": 0,
            "removed_schedule_rows": 0,
            "payload": payload,
        }

    if result.payload:
        payload_text = json.dumps(result.payload, ensure_ascii=True)
        save_deputy_web_capture_diagnostic(
            owner_user_id=owner_user_id,
            captured_at=str(result.payload.get("captured_at") or ""),
            status=result.status,
            message=result.message,
            payload=payload_text,
        )
        save_result = save_deputy_web_schedule(result.payload, owner_user_id=owner_user_id)
        saved_own_shift_rows = int(save_result.get("own_seen", 0))
        own_shift_rows_created = int(save_result.get("own_created", 0))
        own_shift_rows_updated = int(save_result.get("own_updated", 0))
        saved_schedule_rows = int(save_result.get("schedule_saved", 0))
        removed_schedule_rows = int(save_result.get("schedule_removed", 0))
        if saved_own_shift_rows:
            result.payload.setdefault("events", []).append(
                f"Saved {saved_own_shift_rows} own roster rows locally."
            )
        if saved_schedule_rows:
            result.payload.setdefault("events", []).append(f"Saved {saved_schedule_rows} schedule rows locally.")
        if removed_schedule_rows:
            result.payload.setdefault("events", []).append(
                f"Removed {removed_schedule_rows} schedule rows absent from complete Deputy windows."
            )

    return {
        "status": result.status,
        "message": result.message,
        "saved_own_shift_rows": saved_own_shift_rows,
        "own_shift_rows_created": own_shift_rows_created,
        "own_shift_rows_updated": own_shift_rows_updated,
        "saved_schedule_rows": saved_schedule_rows,
        "removed_schedule_rows": removed_schedule_rows,
        "payload": result.payload,
    }


def sync_deputy_web_schedule(
    settings: Settings | None = None,
    owner_user_id: int | None = None,
    *,
    include_shared: bool = True,
    include_personal: bool = True,
) -> dict[str, object]:
    settings = settings or get_settings()
    if not settings.deputy_login_configured:
        return {
            "status": "skipped",
            "message": "Deputy web capture skipped because login env is incomplete.",
            "saved_own_shift_rows": 0,
            "own_shift_rows_created": 0,
            "own_shift_rows_updated": 0,
            "saved_schedule_rows": 0,
            "removed_schedule_rows": 0,
            "payload": {},
        }
    return asyncio.run(
        capture_and_save_deputy_web(
            settings,
            owner_user_id=owner_user_id,
            include_shared=include_shared,
            include_personal=include_personal,
        )
    )


def format_capture_payload(value: str) -> dict[str, Any] | None:
    if not value:
        return None
    try:
        payload = json.loads(value)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    if not isinstance(payload.get("events"), list):
        payload["events"] = []
    if not isinstance(payload.get("responses"), list):
        payload["responses"] = []
    if not isinstance(payload.get("extracted_shifts"), list):
        payload["extracted_shifts"] = []
    if not isinstance(payload.get("extracted_schedule_shifts"), list):
        payload["extracted_schedule_shifts"] = []
    if not isinstance(payload.get("areas"), list):
        payload["areas"] = []
    if not isinstance(payload.get("locations"), list):
        payload["locations"] = []
    if not isinstance(payload.get("page_texts"), list):
        payload["page_texts"] = []
    payload["captured_at"] = str(payload.get("captured_at") or "")
    payload["status"] = str(payload.get("status") or "unknown")
    for response in payload["responses"]:
        if not isinstance(response, dict):
            continue
        if not isinstance(response.get("shape"), dict):
            response["shape"] = {"kind": "unknown"}
        response["method"] = str(response.get("method") or "")
        response["status"] = str(response.get("status") or "")
        response["url"] = str(response.get("url") or "")
        sample_kwargs = (
            {
                "max_depth": SCHEDULE_SAMPLE_DEPTH,
                "max_list_items": SCHEDULE_SAMPLE_LIST_ITEMS,
                "max_text": SCHEDULE_SAMPLE_TEXT,
            }
            if _is_schedule_api_url(response["url"])
            else {}
        )
        response["sample"] = _safe_json_sample(response.get("sample"), **sample_kwargs)
        if "request_sample" in response:
            response["request_sample"] = _safe_json_sample(response.get("request_sample"), **sample_kwargs)
    payload["stats"] = _capture_stats(payload)
    payload["copy_text"] = _capture_copy_text(payload)
    return payload


def _record_dates(records: Any) -> list[str]:
    if not isinstance(records, list):
        return []
    dates = set()
    for record in records:
        if not isinstance(record, dict):
            continue
        start_text = str(record.get("start") or record.get("start_at") or "")
        match = re.match(r"^\d{4}-\d{2}-\d{2}", start_text)
        if match:
            dates.add(match.group(0))
    return sorted(dates)


def _short_date(value: str) -> str:
    try:
        date_value = datetime.fromisoformat(value)
    except ValueError:
        return value
    return f"{date_value.day} {date_value.strftime('%b')}"


def _date_coverage_label(dates: list[str]) -> str:
    if not dates:
        return "None"
    if len(dates) == 1:
        return _short_date(dates[0])
    start_label = _short_date(dates[0])
    end_label = _short_date(dates[-1])
    return f"{start_label} to {end_label}"


def _schedule_page_counts(payload: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    page_texts = payload.get("page_texts") if isinstance(payload.get("page_texts"), list) else []
    for page_text in page_texts:
        if not isinstance(page_text, dict):
            continue
        text = str(page_text.get("text") or "")
        for key, pattern in SCHEDULE_COUNT_PATTERNS.items():
            for match in pattern.finditer(text):
                counts[key] = int(match.group(1))
    return counts


def _capture_stats(payload: dict[str, Any]) -> dict[str, Any]:
    events = payload.get("events") if isinstance(payload.get("events"), list) else []
    target_track = ""
    saved_schedule_rows = None
    for event in events:
        event_text = str(event)
        if event_text.startswith("Target schedule view:"):
            target_track = event_text.split(":", 1)[1].strip().rstrip(".")
        elif event_text.startswith("Target schedule tracks:"):
            target_track = event_text.split(":", 1)[1].strip().rstrip(".")
        elif event_text.startswith("Target schedule track:"):
            target_track = event_text.split(":", 1)[1].strip().rstrip(".")
        saved_match = re.search(r"Saved\s+(\d+)\s+schedule rows locally", event_text, re.IGNORECASE)
        if saved_match:
            saved_schedule_rows = int(saved_match.group(1))

    own_shift_dates = _record_dates(payload.get("extracted_shifts"))
    schedule_dates = _record_dates(payload.get("extracted_schedule_shifts"))
    schedule_records = len(payload.get("extracted_schedule_shifts") or [])
    shift_records = len(payload.get("extracted_shifts") or [])
    response_count = len(payload.get("responses") or [])
    schedule_rows = payload.get("extracted_schedule_shifts") if isinstance(payload.get("extracted_schedule_shifts"), list) else []
    row_open_records = sum(
        1
        for row in schedule_rows
        if isinstance(row, dict) and deputy_shift_is_available(row)
    )
    row_published_records = sum(1 for row in schedule_rows if isinstance(row, dict) and row.get("isPublished"))
    page_counts = _schedule_page_counts(payload)

    stats = {
        "target_track": target_track,
        "responses": response_count,
        "shift_records": shift_records,
        "schedule_records": schedule_records,
        "saved_schedule_rows": saved_schedule_rows if saved_schedule_rows is not None else schedule_records,
        "row_open_records": row_open_records,
        "row_published_records": row_published_records,
        "own_shift_date_count": len(own_shift_dates),
        "own_shift_date_label": _date_coverage_label(own_shift_dates),
        "own_shift_dates": own_shift_dates,
        "schedule_date_count": len(schedule_dates),
        "schedule_date_label": _date_coverage_label(schedule_dates),
        "schedule_dates": schedule_dates,
        "coverage_warning": schedule_records > 0 and len(schedule_dates) <= 1,
    }
    stats.update(page_counts)
    if "open_shift_count" not in stats:
        stats["open_shift_count"] = row_open_records
    if "published_count" not in stats:
        stats["published_count"] = row_published_records
    return stats


def _capture_copy_text(payload: dict[str, Any]) -> str:
    stats = payload.get("stats") if isinstance(payload.get("stats"), dict) else _capture_stats(payload)
    lines = [
        "Deputy Web Capture",
        f"Captured: {payload.get('captured_at') or 'unknown'}",
        f"Status: {payload.get('status') or 'unknown'}",
        f"Responses: {len(payload.get('responses') or [])}",
        f"Shift records: {len(payload.get('extracted_shifts') or [])}",
        f"Schedule shift records: {len(payload.get('extracted_schedule_shifts') or [])}",
        f"Target schedule view: {stats.get('target_track') or 'unknown'}",
        (
            "Schedule counts: "
            f"{stats.get('published_count', 0)} published, "
            f"{stats.get('open_shift_count', 0)} open, "
            f"{stats.get('unavailable_count', 0)} unavailable, "
            f"{stats.get('warning_count', 0)} warnings"
        ),
        f"Own shift date coverage: {stats.get('own_shift_date_label') or 'None'} ({stats.get('own_shift_date_count') or 0} days)",
        f"Crew schedule date coverage: {stats.get('schedule_date_label') or 'None'} ({stats.get('schedule_date_count') or 0} days)",
        "",
        "Run Log:",
    ]

    events = payload.get("events") or []
    if events:
        lines.extend(f"- {event}" for event in events)
    else:
        lines.append("- No run log entries.")

    page_texts = payload.get("page_texts") or []
    if page_texts:
        lines.extend(["", "Page Text Snapshots:"])
        for index, page_text in enumerate(page_texts, start=1):
            if not isinstance(page_text, dict):
                continue
            lines.extend(
                [
                    "",
                    f"--- Page Text {index}: {page_text.get('label') or 'Snapshot'} ---",
                    str(page_text.get("text") or ""),
                ]
            )

    extracted_shifts = payload.get("extracted_shifts") or []
    if extracted_shifts:
        lines.extend(["", "Extracted Shift Records:"])
        for shift in extracted_shifts:
            lines.append(json.dumps(_safe_json_sample(shift), ensure_ascii=True, sort_keys=True))

    extracted_schedule_shifts = payload.get("extracted_schedule_shifts") or []
    if extracted_schedule_shifts:
        area_refs = {
            str(area.get("id") or ""): area
            for area in payload.get("areas") or []
            if isinstance(area, dict)
        }
        used_area_ids = {str(shift.get("area") or "") for shift in extracted_schedule_shifts if isinstance(shift, dict)}
        if area_refs:
            lines.extend(["", "Schedule Area References:"])
            for area_id in sorted(
                used_area_ids,
                key=lambda item: (
                    int(area_refs.get(item, {}).get("rosterSortOrder") or 999999),
                    str(area_refs.get(item, {}).get("name") or ""),
                    item,
                ),
            ):
                area = area_refs.get(area_id)
                if area:
                    lines.append(json.dumps(_safe_json_sample(area), ensure_ascii=True, sort_keys=True))
        lines.extend(["", "Extracted Schedule Shift Records:"])
        for shift in extracted_schedule_shifts:
            lines.append(json.dumps(_safe_json_sample(shift), ensure_ascii=True, sort_keys=True))

    responses = payload.get("responses") or []
    if responses:
        lines.extend(["", "Captured Response Summary:"])
        for index, response in enumerate(responses, start=1):
            if not isinstance(response, dict):
                continue
            shape = response.get("shape") if isinstance(response.get("shape"), dict) else {}
            shape_bits = [str(shape.get("kind") or "unknown")]
            if shape.get("count") is not None:
                shape_bits.append(f"count={shape.get('count')}")
            keys = shape.get("keys")
            if isinstance(keys, list) and keys:
                shape_bits.append("keys=" + ", ".join(str(key) for key in keys))
            lines.extend(
                [
                    "",
                    f"--- Response {index}: {response.get('method')} {response.get('status')} ---",
                    str(response.get("url") or ""),
                    "Shape: " + " | ".join(shape_bits),
                ]
            )
            if not _include_full_response_in_copy(response):
                continue
            if "request_sample" in response:
                lines.extend(
                    [
                        "Request JSON:",
                        json.dumps(response.get("request_sample"), ensure_ascii=True, indent=2, sort_keys=True),
                    ]
                )
            lines.extend(
                [
                    "Sample JSON:",
                    json.dumps(response.get("sample"), ensure_ascii=True, indent=2, sort_keys=True),
                ]
            )

    return "\n".join(lines).strip()
