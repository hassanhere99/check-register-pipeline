-- Question: which vendor names did `crp match` leave apart for a person to decide?
--
-- Pairs scored from REVIEW_AT up to MERGE_AT, and cut names that are a prefix of another name
-- (decision 64), are listed and never merged. n_rows says how much each side matters. Read these
-- before moving MERGE_AT or REVIEW_AT.
--
-- Runs as it is in DuckDB (`crp query`) and in BigQuery:
--   bq query --use_legacy_sql=false --dataset_id=PROJECT:DATASET --dry_run < sql/<this file>
SELECT
  r.agency_id,
  r.name_a,
  r.name_b,
  r.score,
  r.reason,
  a.n_rows AS rows_a,
  b.n_rows AS rows_b
FROM vendor_review_pairs AS r
LEFT JOIN vendor_aliases AS a ON a.agency_id = r.agency_id AND a.vendor_name_norm = r.name_a
LEFT JOIN vendor_aliases AS b ON b.agency_id = r.agency_id AND b.vendor_name_norm = r.name_b
ORDER BY r.score DESC, r.agency_id, r.name_a, r.name_b;
