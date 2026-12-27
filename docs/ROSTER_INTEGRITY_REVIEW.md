# Roster integrity and shared vehicles

Local review of `50fa5b7` against `8534300` and the candidate on
`fix/roster-integrity-and-global-vehicles`. All examples below use synthetic
data. No closed production backup was supplied. The reports about December
describe the expected assignments. The exact capture sequence remains unknown.

## Comparison

Identical inputs were passed to the three versions of the application code.

| Observation | 8534300 | 50fa5b7 | Candidate |
| --- | --- | --- | --- |
| Active Cambridge work with partial evidence only | 12h45 | 12h45 | 12h45 |
| Two independent qualified omissions before completion | 6h45 | 6h45 | 6h45 |
| Cancelled position reappeared in crew after locking | Yes | Yes | No |
| Owner standalone Travel vehicle | Blank | Rav91 | Rav91 |
| Shared standalone vehicle for its assignee | Blank | Blank | OB |
| Structured 684 and weaker standalone Rav91 | 684 | Blank, conflict | 684, conflict |

The earlier patch changed interpretation, owner identity inputs and presentation,
including reminder transport. It left capture, retirement, locking and hours
arithmetic unchanged. A cancelled position could reappear in crew while its
shift remained deleted. That alone cannot explain six additional payable or
rostered hours. An active stale shift can explain them.

## Assignment lifecycle

- The initial authenticated page used to give positive evidence only.
  Expansion starts after the latest observed window even when it was partial.
  The new validator considers each observed request separately. It adds no
  requests and never fills intervening gaps. An ambiguous initial page can
  still leave the week without authoritative absence coverage.
- A qualifying request is a successful HTTP 200 personal shifts GET with
  only the matching employee, published flag and timezone-aware whole-day
  bounds spanning at most seven days. Require a successful body, nonempty
  unique published shifts for that employee in scope, valid intervals, a
  finished cursor chain, no truncation indicators and consistent totals.
  Explicit weekly fetches apply the same checks. Previously the generic
  paginator could finish on an empty list, allowing an empty complete record
  to reach reconciliation. A successful request alone does not prove absence.
- Persistence checks owner identity, scope and the count of matching saved
  positives. Returned locked days can contribute to the count without being
  updated. `known_shift_ids_checked` starts false and is set when the database
  checks eligible saved assignments. Empty, failed, partial, wrong-employee
  and incomplete windows cannot advance a missing count. This can leave a
  genuinely empty week unresolved until stronger evidence arrives.
- One qualifying omission warns. Two independent newer omissions retire
  the active row. Replay, older captures and overlapping windows in a
  single capture do not advance it twice. Reappearance resets the state
  before locking. An explicit cancellation can retire immediately.
  Overlap and replacement roles alone have no retirement authority.
- A shared row matching only the shift ID could replace authenticated
  assignment data. Only missing labels may now be enriched when employee,
  area and location agree. Identity is rechecked. Another employee's shared
  assignment alone cannot cancel an authenticated one. Shared observations
  retain their own authority rules and older captures cannot overwrite newer
  notes. Shared-only effective assignments remain distinct from direct ones.
- Completion preserves effective active evidence with matching locked
  backing shifts. It leaves cancelled evidence cancelled. Readers exclude
  inactive web evidence from crew, identity and integrity summaries. Late
  disagreements can be recorded without rewriting the locked assignment.
  Deleted rows and change history remain available. No schema change.

## Vehicle and view behaviour

The shared capture and normalisation paths already retained the note.
Schedule storage and retrieval carried it through. An older replay could
replace it, and the crew builder primarily used vehicle Areas. Global Day
returned before personal Day's interpretation. Personal Day previously
selected the first workday for the date and could retain an old label when
interpretation found a conflict.

Both Day paths now use the common interpreter, scoped to eligible crew,
employee, source assignment, venue or compatible Travel context and duty
window. Global interpretation uses authorised shared rows. A login is
unnecessary for a published shared assignment. Owner-only standalone notes
remain private. Two synthetic viewers saw A Rav91, B 684, C OB, D blank
and E Tender. A separate event retained F 685.

1. Preserve intentional unambiguous current named allocations.
2. Retain reliable current structured vehicles, including component Areas.
3. Use a single unambiguous standalone assignment token, including known
   catalogue aliases. Ambiguous aliases and four-digit times supply no vehicle.
4. Use previous-day evidence only with a compatible participant and itinerary.
   The existing named overnight exception requires the matching Travel group.
   Generic Travel with a standalone vehicle cannot establish a destination.
   A linked same-venue trip can carry forward. Current assignments win.
5. Keep disagreements visible. Withhold an unresolved choice and clear stale
   labels. Apply self-travel last for the relevant user and event.

Personal Day headers, crew rows and travel summaries use the applicable
duty. Month, List, Next Up and timesheet totals draw on effective personal
shifts. The shared calendar retains event bounds. History retains cancelled
records. Admin integrity counts use eligible personal evidence. Reminders
use interpreted transport and skip cancelled shifts. Owner-side operational
changes can still alert. Shared change flags, unchanged refreshes and
reinterpretation alone should not generate duplicate change alerts.
Notification tests inspect the local queue without delivering messages.

## December 2026 qualification

| Date | Result with the supplied work |
| --- | --- |
| 12 Dec | Director 08:15–18:30, 10h15, 684 retained |
| 15 Dec | Travel 12:00–17:00, 5h, owner Rav91 |
| 16 Dec | SVT changed to Sound 11:00–23:00, 12h. Timing text supplies no vehicle |
| 17 Dec | 12h45 becomes 6h45 after verified retirement. 684 14:45–15:15 and SVT 15:15–21:30 combine |
| 18 Dec | 684 and DIR 11:00–21:00, 10h |
| 24 Dec | Separate CCU1 15:00–21:00, 6h preserved |

14–20 December falls from 39h45 to 33h45. The itemised 7–20 December
work falls from 50h to 44h. Another 19h30 of entries is needed to verify
63h30. For 23 November–6 December, synthetic daily values and the fortnight
both summed to 78h30. A 30-minute personal finish adjustment reduced both
to 78h. The reported mismatch was not reproduced. Timesheets sum the daily
values. Personal times, roster duration, paid fallback and minute formatting
can be checked against the original rows. No arithmetic was changed.

## Historical detection and proposed repair

Use [the diagnostic SELECT](../scripts/audit_historical_assignments.sql)
only on an explicitly authorised, consistent, closed offline copy. For a
fully checkpointed SQLite file with no outstanding WAL, open a SQLite URI
with `mode=ro&immutable=1`, set `PRAGMA query_only=ON` and bind
`:start_date` and `:end_date` as inclusive ISO dates. Never start the
application or run migrations against an original backup. Keep results
private. The query emits local row IDs, date, missing count and reason.
The synthetic regression executes it twice with zero changes.

Review flags include missing or inactive backing rows, omission counts
and a different published assignee for the same source, date and location.
A single omission is insufficient. An active stale row with zero omissions
and no shared discrepancy can escape this query. Separately compare the
scoped personal roster at lock with independent capture history. A later
response alone cannot establish what was known before completion.

No repair was applied. For a separately authorised correction:

1. On a disposable copy, verify exact owner, employee, source ID, date,
   location and local row IDs against the lock time, change trail, explicit
   cancellation or two independent qualified pre-lock omissions. Quarantine
   ambiguous cases. Require independent review of any later correction.
2. Allowlist each approved row and expected state hash. Preview crew, daily,
   weekly and fortnight totals, plus unchanged marks, notes and overrides.
   Save a protected preimage, evidence references and proposed field changes.
3. Rehearse a conditional transaction. Skip an already applied state and
   abort on drift. For a wrongly promoted cancellation with an inactive
   backing shift, correct only the evidence status. For a separately proven
   stale active pair, preview logical cancellation of the exact shift and
   evidence together. Keep IDs, locks, observations and change history.
   Avoid syncs and notification generation.
4. Record actor, time, reason, evidence digest and before/after state in a
   protected audit log. Check SQLite integrity, foreign keys and affected
   views. Replay must change zero rows. Rehearse rollback using the preimage
   only when the current state matches the recorded postimage. Otherwise
   stop for review. Require separate approval before any production action.

## Remaining evidence and checks

Obtain sanitised request shapes, pagination and counts, independent capture
times, owner and assignment continuity, and lock order for Cambridge. For
Travel, obtain a fresh authorised shared snapshot from the relevant period
and a destination or itinerary link. The later personal refresh reused
shared data. The final shared allocations cannot be inferred. For totals,
obtain the missing dates and original daily durations, breaks, paid values,
manual entries and personal overrides.

The existing virtual environment passed `scripts/release_gate.py --responsive`
with locally installed Chromium, including 38 offline Python smoke scripts,
two browser suites, JavaScript checks, fresh and upgrade rehearsals twice,
and the collision audit. The new lifecycle and vehicle suites contain 19 tests.
Fixture clocks are fixed where completion or future-only display matters.
The gate now supplies temporary fallback data paths. The original combined
vehicle smoke could open the default local catalogue during baseline testing.
The local SQLite file's modification time stayed unchanged. The updated
smoke uses an in-memory path. No live integration was exercised.
