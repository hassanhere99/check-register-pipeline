-- Question: which payments were printed in more than one source file, and in which files?
--
-- Year-to-date registers repeat old payments in every new file. `payments` already has one row per
-- distinct payment (decision 65), and n_sources says how many files printed it. payment_sources
-- has one row per (payment, file) with the page and the URL the PDF came from.
--
-- Runs as it is in DuckDB (`crp query`) and in BigQuery:
--   bq query --use_legacy_sql=false --dataset_id=PROJECT:DATASET --dry_run < sql/<this file>
SELECT
  p.agency_id,
  p.payment_date,
  p.check_number,
  p.vendor_name_raw,
  p.amount,
  p.n_sources,
  STRING_AGG(s.url, ' | ' ORDER BY s.url) AS urls
FROM payments AS p
JOIN payment_sources AS s
  ON s.row_id = p.row_id AND s.extract_method = p.extract_method
WHERE p.n_sources > 1
GROUP BY p.agency_id, p.payment_date, p.check_number, p.vendor_name_raw, p.amount, p.n_sources,
         p.row_id
ORDER BY p.n_sources DESC, p.agency_id, p.payment_date, p.row_id;
