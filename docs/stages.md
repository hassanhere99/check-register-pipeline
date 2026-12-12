# Stages in detail

The README has the one-line summary of each stage. This file has the rest. Commands are written
as `crp ...`; in Docker put `docker compose run --rm` in front. Design reasons are in
[decisions.md](decisions.md).

## crawl

```
crp crawl                     # all sources in sources.csv
crp crawl --agency potter_tx
```

Files are saved under `data/raw/<agency_id>/<sha256>.<ext>` and recorded in `data/state.duckdb`
(table `files`). On a second run each known file is revalidated with its ETag / Last-Modified, so
an unchanged file comes back as a 304 or as bytes already in the manifest, and nothing new is
stored. Index pages are fetched in full every run.

The summary line ends with counters: `skipped` (robots.txt disallows it, or the file is not the
type its link said), `robots_unreadable` (robots.txt could not be read, so that host was not
crawled this run), `failed` (errors after retries) and `offhost_links`. Only `failed` makes the
command exit with code 1. `CONTACT_EMAIL` goes into the User-Agent and is required.

`sources.csv` columns: `agency_id`, `agency_name`, `state`, `url`, `expected_format`, `verified`,
`file_hosts`, `layout`. Rows with `verified=no` were found by search and have not been checked by
a human. If an index page links to files on another host, add that host to `file_hosts`
(semicolon-separated); the crawl summary shows `offhost_links` when such links were seen.

## extract

```
crp extract --method text                  # PDFs with no extract_status yet
crp extract --method text --agency potter_tx
crp extract --method text --force          # redo every file
crp extract --method text --retry-failed   # redo only files marked failed or suspect
```

Rows go to `rows_extracted` and unparsed lines to `rows_rejected` in `data/state.duckdb`. The
layout of each file is detected from its header row (Cass County Claims List, Potter County
register; anything else uses the generic line parser). The optional `layout` column in
`sources.csv` forces one. Each file ends with one status in `files.extract_status`, and
`files.extract_reason` says why when it is not `done`:

- `done`: rows found, at most 10% rejected lines, and the rows add up to the printed total.
- `suspect`: rows are staged, but the reject ratio or the total check failed. Read the reason.
- `failed`: no rows, or an error (corrupt PDF, database error). `--retry-failed` redoes it.
- `partial`: pages with no text layer were skipped, left for OCR.
- `skipped`: a recognised layout that is not extracted on purpose (Cass County Raw register).
- `duplicate`: same text as another file, nothing staged.

OCR and LLM extraction are in [llm-and-ocr.md](llm-and-ocr.md).

## validate

```
crp validate --method text
```

Flags suspicious rows (zero amount that is not a void, implausible date, odd check number, no
vendor) and files whose check numbers go down too often. It only writes `validation_results`; it
never changes a row. `--min-date` and `--max-date` set the plausible date range. The sum against
the printed total is not here: it is part of each file's status (decision 32).

## finalize

```
crp finalize
```

Picks one method per file from the statuses: the first of text, ocr, llm that is `done`, else the
best of `suspect`, `partial`; `skipped`, `duplicate` and `failed` files add nothing. It writes one
row per distinct payment to `rows_final` (decision 55). A row is `verified` when its file is
`done` and the register printed a total, otherwise `unverified`.

A file with a text page and a scanned page is `partial` for the text method. The OCR method reads
every page, so when its read is `done` the file is taken from OCR and can be `verified`.

Which files hold a payment stays in `row_sources`. `finalize` prints counts and totals by
agency, status and `payee_kind`. `payee_kind` (vendor, payroll, tax_benefit, government) comes
from `payee_kinds.csv` (decision 63): payroll lines are tagged, never removed, so totals do not
change. `finalize` rebuilds `rows_final` and empties the vendor tables, so run `match` again after
it.

## match

```
crp match                    # vendors inside each agency
crp match --scope global     # also merge the same name across agencies
crp agencies check           # agencies.csv against sources.csv and rows_final
```

Fills `vendors`, `vendor_aliases`, `vendor_review_pairs` and `rows_final.vendor_id`. Vendor ids
are kept in `vendor_ids` across runs, so they do not change when counts change (decision 61).
Names score 0 to 100: at or above `MERGE_AT` they become one vendor; from `REVIEW_AT` up to
`MERGE_AT` they are listed in `vendor_review_pairs`. Cut vendor names (`vendor_truncated`) that
are a prefix of another name are listed for review, never merged (decision 64).

Before trusting the thresholds, read 20 rows of `vendor_review_pairs` and 20 vendors with more
than one alias in `vendor_aliases`, and move `MERGE_AT` and `REVIEW_AT` only after that.

## export and query

```
crp export                       # data/export/<table>.parquet
crp export --format csv          # the same tables as CSV instead
crp query sql/spend_by_vendor.sql --limit 50
```

`export` writes five tables from the final tables in `state.duckdb` (decisions 65 to 67):

| Table | One row per | Notes |
| --- | --- | --- |
| `payments` | distinct payment | `rows_final` plus `agency_name`, `vendor_canonical` and `vendor_scope` (`agency` or `global`, the scope of the last `match`). `flags` is a comma-separated list: the extractor's (`vendor_truncated`, `fiduciary_star`, `image_page`), then the row checks the payment failed (`amount_nonzero`, `date_plausible`, `check_number_pattern`, `vendor_present`); empty if none. Flagged rows are kept. `n_sources` is the number of files that printed the payment, `final_status` is `verified` or `unverified`. `amount` is exact (DECIMAL(18,2), BigQuery NUMERIC), never a float. |
| `payment_sources` | payment and file that printed it | `row_id`, `extract_method`, `source_sha256`, `page`, `url`. The way from a payment back to its PDF. |
| `vendors` | vendor | `canonical_name`, `n_aliases`, `n_rows`, `total_amount`, `payee_kind`. |
| `vendor_aliases` | name variant | `vendor_name_norm` to `vendor_id`, with `n_rows`. |
| `vendor_review_pairs` | pair left apart | Names `match` did not merge; a person decides. |

`payments` is not deduplicated again on export: a year-to-date register repeats earlier payments
in every new file, and `finalize` has already made that one row per payment. A sum over
`payments.amount` is the total of `rows_final`; a "vendors only" figure adds
`WHERE payee_kind = 'vendor'`. The key of `payments` is `(row_id, extract_method)`.

Export stops if any row has no `vendor_id` or `match` has not recorded its scope, and prints
`vendor_scope=...`. A CSV export replaces a Parquet one and the reverse, so the two never mix.

`crp query file.sql` runs an SQL file with DuckDB over the export, with the five tables as
views, and prints a table (`--limit`, default 25). The files in `sql/` use only SQL that DuckDB
and BigQuery share, so each one runs unchanged in both.

## Known limits

- Rows are read with layout profiles or line rules (a date, an amount). A layout the parser does
  not know becomes rejects, not rows. Scanned pages need `--method ocr` or `llm`.
- Two real payments with the same agency, check number, date, amount and vendor have one `row_id`
  and appear once (decision 23).
- A file is read by one method. In a file that mixes text and scanned pages, an OCR misread on a
  text page makes the OCR read `suspect`, and the exact text rows are not used for that page.
- The printed-total check can pass when two errors cancel out. Files with no passing method are
  still exported, marked `unverified`.
- Vendor blocking misses typos in the first letters of a name, and chained matches can merge
  names that are clearly different. Matching stays inside one agency by default.
- The `payee_kind` rules miss spellings they were not written from (for example an insurer's
  claims wire is tagged `vendor`).
