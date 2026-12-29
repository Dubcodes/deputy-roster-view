-- Run on a closed read-only copy. Bind :start_date and :end_date (YYYY-MM-DD).
-- Local row IDs only. A review flag is not authority for a repair.
WITH review AS (
SELECT e.date, e.id AS evidence_id, s.id AS local_shift_id,
       e.missing_capture_count,
       CASE
         WHEN s.id IS NULL THEN 'orphan'
         WHEN s.deleted_from_source = 1 OR s.capture_status = 'cancelled'
           OR s.source_status = 'cancelled' THEN 'inactive_backing_shift'
         WHEN e.missing_capture_count >= 2 THEN 'check_omission_history'
         WHEN a.employee_id > 0 AND a.employee_id != e.deputy_employee_id
           THEN 'check_shared_reassignment'
         -- A role can change hands under a different source ID. Require
         -- both a replacement and another published role for the owner.
         WHEN a.source_shift_id IS NULL AND e.production_position = 1
           AND EXISTS (
             SELECT 1 FROM deputy_schedule_shifts replacement
             JOIN deputy_schedule_shifts current_role
               ON current_role.date = replacement.date
              AND current_role.area_location_id = replacement.area_location_id
              AND current_role.employee_id = e.deputy_employee_id
              AND current_role.is_published = 1 AND current_role.is_open = 0
              AND current_role.source_shift_id != e.source_shift_id
              AND current_role.area_name != replacement.area_name COLLATE NOCASE
              AND julianday(current_role.start_at) < julianday(replacement.end_at)
              AND julianday(current_role.end_at) > julianday(replacement.start_at)
             JOIN deputy_personal_assignment_evidence other
               ON other.owner_user_id = e.owner_user_id
              AND other.deputy_employee_id = e.deputy_employee_id
              AND other.date = e.date AND other.area_location_id = e.area_location_id
              AND other.source_shift_id = current_role.source_shift_id
              AND other.production_position = 1 AND other.status = 'historical_locked'
             JOIN shifts other_shift ON other_shift.owner_user_id = other.owner_user_id
              AND other_shift.source_uid = other.source_shift_uid
              AND other_shift.deleted_from_source = 0
              AND COALESCE(other_shift.capture_status, '') != 'cancelled'
              AND COALESCE(other_shift.source_status, '') != 'cancelled'
             WHERE replacement.date = e.date AND replacement.area_location_id = e.area_location_id
               AND replacement.is_published = 1 AND replacement.is_open = 0
               AND replacement.employee_id > 0 AND replacement.employee_id != e.deputy_employee_id
               AND replacement.area_name = e.raw_role_label COLLATE NOCASE
               AND julianday(replacement.start_at) < julianday(e.end_at)
               AND julianday(replacement.end_at) > julianday(e.start_at)
               AND julianday(current_role.start_at) < julianday(e.end_at)
               AND julianday(current_role.end_at) > julianday(e.start_at)
           ) THEN 'check_position_change'
         WHEN e.missing_capture_count = 1 THEN 'single_omission_only'
       END AS review_reason
FROM deputy_personal_assignment_evidence e
LEFT JOIN shifts s ON s.owner_user_id = e.owner_user_id AND s.source_uid = e.source_shift_uid
LEFT JOIN deputy_schedule_shifts a ON a.source_shift_id = e.source_shift_id
    AND a.date = e.date AND a.area_location_id = e.area_location_id
    AND a.is_published = 1 AND a.is_open = 0
WHERE e.date BETWEEN :start_date AND :end_date
  AND e.status = 'historical_locked'
)
SELECT * FROM review WHERE review_reason IS NOT NULL
ORDER BY date, evidence_id;
