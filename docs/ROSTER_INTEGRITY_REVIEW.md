# Roster integrity and shared vehicles

Local review of `50fa5b7` against `8534300` and the candidate on
`fix/roster-integrity-and-global-vehicles`. Tests use synthetic or sanitised
data. The follow-up uses the supplied 29 December Month, Day and diagnostic
text. No closed production backup was supplied. The pre-lock capture sequence
remains unknown.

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
| 10 Dec | Director 12:00 start, 9h30 |
| 11 Dec | CCU2 11:30 start, 10h |
| 12 Dec | Director 08:15–18:30, 10h15, 684 retained |
| 15 Dec | Travel 12:00–17:00, 5h, owner Rav91 |
| 16 Dec | SVT changed to Sound 11:00–23:00, 12h. Timing text supplies no vehicle |
| 17 Dec | 12h45 becomes 6h45 after verified retirement. 684 14:45–15:15 and SVT 15:15–21:30 combine |
| 18 Dec | 684 and DIR 11:00–21:00, 10h |
| 24 Dec | Separate CCU1 initially 15:00–21:00. Later Rav91 11:15–11:45 and CCU1 11:45–21:00 give 9h45 |

The two additional entries account for the outstanding 19h30. The first
week totals 29h45. With the obsolete assignment still counted, the second
week totals 39h45 and the fortnight 69h30. With two qualifying omissions
before lock, the simulated timesheet instead totals 33h45 for the second
week and **63h30 for 7–20 December**. The pasted Month provides weekly
values. The fortnight is calculated from those values.

For 23 November–6 December, synthetic daily values and the fortnight
both summed to 78h30. A 30-minute personal finish adjustment reduced both
to 78h. The reported mismatch was not reproduced. Timesheets sum the daily
values. Personal times, roster duration, paid fallback and minute formatting
can be checked against the original rows. No arithmetic was changed.

## What the 29 December diagnostics establish

- The 10:23 personal GET covered 28 December through 3 January. The six
  published rows, request parameters and terminal cursor passed the local
  window validator. There is no personal window here covering 17 December.
  The limited-coverage banner is triggered by any active shared supplement
  for the account. It does not identify which day was supplemented.
- Both shared schedules at 10:17 and 16:53 agree on the relevant 15–17
  and 24 December duties. In Cambridge the published CCU1 belongs to a
  different employee under a different shift ID. The obsolete personal
  source is absent. This corroborates the recorded change of position and
  the six-hour error. These are shared observations after completion.
  Neither qualifies as a pre-lock personal omission. The Day page still
  shows three published blocks, so hiding a cancelled crew label alone
  cannot correct the displayed hours.
- Sanitised replay of each shared schedule produced ten Travel participants,
  four with Rav91, four with 685, one with OB and one with Tender. All ten
  employee IDs also match the next day's ten Ruakaka positions. This
  supports a common trip. The records do not specify whether the return
  allocation stayed the same. Retain the conservative carryover rule.
- The 10:23 personal response has CCU2 14:00–23:00 on 31 December. The
  16:53 shared response has 684 11:30–13:00 and the same production source
  revised to VT 13:00–22:00. The pasted page pairs the later vehicle with
  the earlier duty. The original regression reproduced the split. The
  candidate now shows the paired shared revision provisionally, followed
  by the same combined 10h30 when the simulated personal refresh agrees.
  No later personal confirmation for this account was supplied.
  The 1 January shared shift also moves from 07:45–20:00 to 09:00–20:45.
  Using the afternoon shared durations gives 53h30 for the week across New
  Year, compared with the Month's 54h. Treat that as a comparison pending
  personal confirmation. The Month's Open indicator refers to availability
  on that day and does not classify the user's own assignments.
- A separate synthetic reproduction showed that an identical display name
  could hide a conflict between different employee IDs. Reconciliation now
  reuses the employee or canonical identity match. No name comparison can
  override conflicting IDs in this decision.
- The two Day extracts also include extensive repeated crew history. Of
  1,280 individual crew lines on 17 December, 1,278 mention TBC. On 31
  December, 984 of 991 mention TBC. The history view compares changes by
  timestamp as well as position and assignees. Repeated transitions at
  different times remain visible. These counts do not establish that any
  corresponding alerts were delivered. No history was discarded or rewritten.

## Preventing mixed captures

Shared reconciliation fills a missing vehicle immediately and preserves the
authenticated row when the same production ID is already stored. This could
leave a one-hour gap and an obsolete CCU2 assignment on the personal calendar.
The local correction changes the effective read of that pair. It adds no
Deputy requests and does not update the stored personal shift or its history.

For an unlocked current or future duty, require the same positive employee,
source duty, date and venue, an overlapping production revision, and a
shared-derived vehicle ending exactly when the revised duty starts. Both
published, assigned rows must have matching observation fingerprints from
one observer at the same newer capture time. Reject conflicting identity,
competing pairs, mismatched observation provenance and open or inactive rows.
Keep personal marks, overrides and change flags. Crew reconciliation excludes
the superseded role while the shared pair is effective.

Month, List, Day and Next Up label the provisional revision. For the 31st,
the fixture shows 684 11:30–13:00 plus VT 13:00–22:00, one 10h30 workday.
The reminder input uses the updated duty. A newer personal refresh takes
precedence and the label clears. A separate 1 January time change without
a paired vehicle is outside this rule. No provisional value is promoted to
authenticated history. If the personal capture never catches up, the locked
record may still need review. No change was made to the hours formula.

## Historical detection and local repair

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
The additional `check_position_change` flag detects a missing shared source
when a different person holds that position under another ID and the owner
has a second locked production role confirmed by the shared schedule at
the same venue and overlapping time. A vehicle alone does not qualify.
Legitimate multi-role or multi-seat work can also match. Inspect the original
history before deciding. If the replacement never reached the stored shared
schedule, compare the scoped rows to the separately supplied evidence.
A single omission is insufficient. An active stale row with zero omissions
and no shared discrepancy can escape this query. Separately compare the
scoped personal roster at lock with independent capture history. A later
response alone cannot establish what was known before completion.

### Rehearsal for 17 December

The [offline repair tool](../scripts/repair_historical_assignment.py) was
tested on disposable synthetic SQLite files only. The supplied extracts
establish the reported assignment pattern. They cannot establish which
locked rows and change records exist in a particular installation.

The rehearsal models a documented pre-lock move and subsequent authenticated
confirmation of the new production duty. These are explicit fixture assumptions.
The tool additionally requires matching account links, locked personal records,
an event lock, retained shared vehicle and production records, and a different
employee holding the old position. The former source must be absent from the
published assigned schedule in scope. A conflicting or incomplete snapshot,
ambiguous move or absent confirmation stops the operation. This is an
operator-reviewed exception for one move. Normal sync still requires its
existing cancellation or omission evidence.

| Rostered time | Original fixture | Corrected copy |
| --- | --- | --- |
| 17 December | 12h45 | 6h45 |
| 14–20 December | 39h45 | 33h45 |
| 7–20 December | 69h30 | 63h30 |
| 24 December | 9h45 | 9h45 |

Only the obsolete shift's deletion flag, capture status and linked evidence
status change. The cancelled row remains in history. The rehearsal compares
marks including private notes and timing adjustments, assignment history,
event locks, schedule observations, shift changes and notification events.
It also checks the original hash, SQLite integrity, foreign keys and replay.

### Offline operator procedure

Use an explicitly authorised closed disposable copy with no outstanding
SQLite sidecars. Keep the copy, output directory and receipt outside the
repository in private local storage. Never run this tool on an active database
or original backup. No application startup, migration, scheduler or service
is involved. Supply the verified local owner ID, Deputy IDs, event date
and location from the reviewed case. Do not infer the local account ID from
the employee number.

```powershell
$scope = @(
    $closedCopy, '--day', $eventDate, '--owner', $localOwnerId,
    '--employee', $employeeId, '--location', $locationId,
    '--obsolete', $obsoleteShiftId, '--replacement', $replacementShiftId,
    '--production', $retainedProductionId, '--vehicle', $retainedVehicleId
)
.\.venv\Scripts\python.exe scripts\repair_historical_assignment.py @scope
```

The default operation is read-only. Review the local shift, evidence and
move identifiers, the removed and retained windows, status changes and
selected raw minutes. Those minutes exclude unrelated work, manual entries
and personal overrides. The reviewed preview hash binds the complete input
file and scope. A changed file needs another preview. For a separately
approved local candidate, use the reviewed hash and a new directory.

```powershell
.\.venv\Scripts\python.exe scripts\repair_historical_assignment.py @scope --output $newDirectory --actor $operatorReference --approval $reviewedPreviewHash
```

Only use a completed pair of `candidate.sqlite3` and `receipt.json`. Verify
the receipt's source and candidate SHA-256 hashes before comparison. The
input is never edited. A corrected input returns `already corrected`.
An existing output directory cannot be overwritten. For local rollback,
verify the source hash and resume testing from that original offline image.
Quarantine any incomplete output or unexpected hash. No production restore,
installation or in-place update is part of this workflow.

### Requirements for any later production proposal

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

For Cambridge, obtain the pre-lock personal windows, timestamps, counts,
pagination, owner continuity, lock order and stored assignment states.
For return Travel, confirm the vehicle allocation rule or obtain explicit
itinerary evidence. For the New Year week, compare a subsequent personal
response with the afternoon schedule. For the earlier November fortnight,
obtain original daily durations, breaks, paid values, manual entries and
personal overrides.

The existing virtual environment passed `scripts/release_gate.py --responsive`
with locally installed Chromium, including 38 offline Python smoke scripts,
two browser suites, JavaScript checks, fresh and upgrade rehearsals twice,
and the collision audit. The lifecycle and vehicle suites now contain 28 tests.
Fixture clocks are fixed where completion or future-only display matters.
The simulated two-member sync now runs before its 23:00 daily target.
Otherwise a late-night test can persist a catch-up batch and interfere with
the six-member test. The separate daily watchdog checks remain in place.
The gate now supplies temporary fallback data paths. The original combined
vehicle smoke could open the default local catalogue during baseline testing.
The local SQLite file's modification time stayed unchanged. The updated
smoke uses an in-memory path. No live integration was exercised.
