-- Question: how much did each vendor get paid by each agency in a date range?
--
-- With BQ_PARTITIONING=month (billing on) the payment_date filter is on the partition column, so
-- BigQuery reads only the monthly partitions in the range. In the default mode (no partitioning,
-- decision 48) the filter still works but the whole table is scanned, so the dry run shows the
-- same bytes for any range. Change the dates and the dataset name before running.
-- Dry-run first to see the bytes scanned, then run:
--   bq query --use_legacy_sql=false --dry_run < sql/spend_by_vendor_per_agency.sql
SELECT
  agency_id,
  vendor_canonical,
  COUNT(*) AS payments,
  SUM(amount) AS total_paid
FROM `check_registers.payments`
WHERE payment_date BETWEEN DATE '2024-01-01' AND DATE '2024-06-30'
GROUP BY agency_id, vendor_canonical
ORDER BY agency_id, total_paid DESC;
