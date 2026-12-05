-- Question: which payments were printed in more than one source file?
--
-- Year-to-date registers repeat old payments in every new file. The load keeps one row per
-- payment (the copy from the newest file) and records in n_source_files how many files had it
-- (decision 45). Use this to see how much of the data is repeats, and which agencies do it.
-- Dry-run first to see the bytes scanned:
--   bq query --use_legacy_sql=false --dry_run < sql/payments_in_several_files.sql
SELECT
  row_id,
  agency_id,
  payment_date,
  check_number,
  vendor_name_raw,
  amount,
  n_source_files
FROM `check_registers.payments`
WHERE n_source_files > 1
ORDER BY n_source_files DESC, agency_id, payment_date;
