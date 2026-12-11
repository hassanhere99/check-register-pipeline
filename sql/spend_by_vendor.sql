-- Question: which vendors did each agency pay the most, leaving out payroll, taxes and benefits,
-- and other governments?
--
-- payee_kind comes from payee_kinds.csv (decision 63): vendor, payroll, tax_benefit or
-- government. Payroll lines are tagged, not removed, so this filter is how a "vendor" list is made.
-- The rules were written from two agencies and will miss other spellings in new ones.
--
-- Runs as it is in DuckDB (`crp query`) and in BigQuery:
--   bq query --use_legacy_sql=false --dataset_id=PROJECT:DATASET --dry_run < sql/<this file>
SELECT
  agency_id,
  vendor_id,
  vendor_canonical,
  COUNT(*) AS payments,
  SUM(amount) AS total_paid
FROM payments
WHERE payee_kind = 'vendor'
GROUP BY agency_id, vendor_id, vendor_canonical
ORDER BY total_paid DESC, agency_id, vendor_id
LIMIT 25;
