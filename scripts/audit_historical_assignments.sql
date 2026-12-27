-- Run on a closed read-only copy. Bind :start_date and :end_date (YYYY-MM-DD).
-- Local row IDs only. A review flag is not authority for a repair.
SELECT e.date, e.id AS evidence_id, s.id AS local_shift_id,
       e.missing_capture_count,
       CASE
         WHEN s.id IS NULL THEN 'orphan'
         WHEN s.deleted_from_source = 1 OR s.capture_status = 'cancelled'
           OR s.source_status = 'cancelled' THEN 'inactive_backing_shift'
         WHEN e.missing_capture_count >= 2 THEN 'check_omission_history'
         WHEN a.employee_id > 0 AND a.employee_id != e.deputy_employee_id
           THEN 'check_shared_reassignment'
         WHEN e.missing_capture_count = 1 THEN 'single_omission_only'
       END AS review_reason
FROM deputy_personal_assignment_evidence e
LEFT JOIN shifts s ON s.owner_user_id = e.owner_user_id AND s.source_uid = e.source_shift_uid
LEFT JOIN deputy_schedule_shifts a ON a.source_shift_id = e.source_shift_id
    AND a.date = e.date AND a.area_location_id = e.area_location_id
    AND a.is_published = 1 AND a.is_open = 0
WHERE e.date BETWEEN :start_date AND :end_date
  AND e.status = 'historical_locked'
  AND (s.id IS NULL OR s.deleted_from_source = 1 OR s.capture_status = 'cancelled'
       OR s.source_status = 'cancelled' OR e.missing_capture_count > 0
       OR (a.employee_id > 0 AND a.employee_id != e.deputy_employee_id))
ORDER BY e.date, e.id;
