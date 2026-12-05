-- Question: which vendors are paid the most across all agencies?
--
-- Groups on vendor_canonical, the name text. Matching is done inside each agency by default
-- (decision 42), so the same company in two agencies has two vendor_id values but usually the same
-- canonical name. Two different companies with the same name are grouped together here, so read
-- the top rows before quoting them.
-- Dry-run first to see the bytes scanned (there is no date filter, so every partition is read):
--   bq query --use_legacy_sql=false --dry_run < sql/top_vendors_across_agencies.sql
SELECT
  vendor_canonical,
  COUNT(DISTINCT agency_id) AS agencies,
  COUNT(*) AS payments,
  SUM(amount) AS total_paid
FROM `check_registers.payments`
GROUP BY vendor_canonical
ORDER BY total_paid DESC
LIMIT 25;
