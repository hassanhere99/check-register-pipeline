-- Question: how much did each vendor get paid by each agency in a date range?
--
-- Every payee_kind is included here (payroll, tax_benefit and government lines too). Add
-- `AND payee_kind = 'vendor'` to leave those out, or see spend_by_vendor.sql.
-- With BQ_PARTITIONING=month (billing on) the payment_date filter is on the partition column, so
-- BigQuery reads only the monthly partitions in the range. In the default mode (no partitioning,
-- decision 71) the filter still works but the whole table is scanned. Change the dates first.
--
-- Runs as it is in DuckDB (`crp query`) and in BigQuery:
--   bq query --use_legacy_sql=false --dataset_id=PROJECT:DATASET --dry_run < sql/<this file>
SELECT
  agency_id,
  vendor_canonical,
  COUNT(*) AS payments,
  SUM(amount) AS total_paid
FROM payments
WHERE payment_date BETWEEN DATE '2024-01-01' AND DATE '2026-12-31'
GROUP BY agency_id, vendor_canonical
ORDER BY agency_id, total_paid DESC, vendor_canonical;
