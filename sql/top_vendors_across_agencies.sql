-- Question: which payees are paid the most across all agencies?
--
-- Groups on vendor_canonical, the name text. Matching is done inside each agency by default
-- (decision 60), so the same company in two agencies has two vendor_id values but usually the
-- same canonical name. Two different companies with the same name are grouped together here, so
-- read the top rows before quoting them. All payee kinds are included, so a payroll account can
-- head the list: add `WHERE payee_kind = 'vendor'` or see spend_by_vendor.sql.
--
-- Runs as it is in DuckDB (`crp query`) and in BigQuery:
--   bq query --use_legacy_sql=false --dataset_id=PROJECT:DATASET --dry_run < sql/<this file>
SELECT
  vendor_canonical,
  COUNT(DISTINCT agency_id) AS agencies,
  COUNT(*) AS payments,
  SUM(amount) AS total_paid
FROM payments
GROUP BY vendor_canonical
ORDER BY total_paid DESC, vendor_canonical
LIMIT 25;
