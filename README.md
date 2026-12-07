# check-register-pipeline

A pipeline that turns the check registers (lists of payments) published by US local governments into one table of payments in BigQuery. It crawls the PDFs, extracts the rows three ways (text layer, OCR, an LLM), checks them against the totals printed on the registers, scores the methods against a hand-typed gold set, groups vendor name variants, and loads the result. This is a learning project, built to understand the problem and to explain each decision in `docs/decisions.md`.

## Pipeline

1. Crawl: `uv run crp crawl` saves new files from `sources.csv` under `data/raw/` and records them in `data/state.duckdb`.
2. Extract from the text layer: `uv run crp extract --method text`.
3. Extract scanned pages and compare methods:
   - `uv run crp extract --method ocr`
   - `uv run crp extract --method llm`
   - `uv run crp validate` flags rows and files that fail checks, including the printed total.
4. Evaluate: `uv run crp eval` scores each method against `data/gold/gold_rows.csv` and writes a table and a mismatch list to `data/eval/`.
5. Finalize and match:
   - `uv run crp finalize` picks the rows for each page (text first, then OCR, then the LLM), checks the file against its printed total and writes `rows_final`.
   - `uv run crp match` groups vendor name variants into vendors.
   - `uv run crp agencies check` checks `agencies.csv` against the sources and the rows.
6. Export and load:
   - `uv run crp export` writes one row per payment to `data/export/*.parquet`, and prints the match scope (`agency` or `global`) that built the vendor tables. It is also a column on every payment, `vendor_scope`.
   - `uv run crp load` replaces the BigQuery tables with load jobs.
   - `uv run crp load --dry-run` prints what would be loaded and touches nothing.

Each command only reads what the earlier ones wrote, so a stage can be re-run on its own.

## What is loaded

`payments` has one row per payment: `row_id`, `agency_id`, `agency_name`, `payment_date`, `check_number`, `vendor_id`, `vendor_scope`, `vendor_name_raw`, `vendor_canonical`, `amount`, `description`, `chosen_method`, `final_status`, `validation_flags`, `is_void`, `source_sha256`, `n_source_files`, `loaded_at`. `validation_flags` lists the row checks a payment failed (`amount_nonzero`, `date_plausible`, `check_number_pattern`, `vendor_present`), comma-separated, and is empty when it passed all of them. `is_void` is true when the amount is negative or the vendor name ended in VOID. Flagged and void rows are loaded, not dropped. `vendors` and `vendor_aliases` hold the vendor groups.

## Setup

You need Python 3.12 or newer, [uv](https://docs.astral.sh/uv/), and two system programs for OCR: tesseract and poppler.

```
# Debian/Ubuntu
sudo apt install tesseract-ocr poppler-utils
# macOS
brew install tesseract poppler

uv sync
cp .env.example .env
```

Fill in `.env` (it is gitignored):

| Key | Used by | Notes |
| --- | --- | --- |
| `CONTACT_EMAIL` | crawl | Goes into the User-Agent so a site owner can reach a person. Crawl refuses to start without it. |
| `ANTHROPIC_API_KEY` | `extract --method llm` | |
| `LLM_MODEL` | `extract --method llm` | The model id as written in the provider's model list. |
| `LLM_PRICE_IN_PER_MTOK`, `LLM_PRICE_OUT_PER_MTOK` | eval | Dollars per million tokens, from the provider's pricing page. Blank means no cost figures. |
| `MERGE_AT`, `REVIEW_AT` | match | Optional. Vendor name similarity, 0-100. Defaults 92 and 80. |
| `GCP_PROJECT` | load | Your Google Cloud project id. |
| `BQ_DATASET`, `BQ_LOCATION` | load | Optional. Defaults `check_registers` and `US`. |
| `BQ_PARTITIONING` | load | Optional. `none` (default) or `month`. Use `month` only with billing on, see below. |

### BigQuery sandbox and login

The load is written for the BigQuery sandbox: a Google Cloud project with no billing account. The sandbox has no DML (no INSERT, UPDATE, MERGE or DELETE) and no streaming, so `crp load` only uses load jobs, and tables expire after 60 days.

Partitioning is off by default for that reason. In the sandbox a partition expires 60 days after its own date, not after the load, so a table partitioned on `payment_date` would lose every payment older than 60 days as it loads. `payments` is clustered by `agency_id` and `vendor_id` instead. Set `BQ_PARTITIONING=month` only once billing is enabled and the table is big enough for pruning to matter. To switch modes, drop the payments table first (`bq rm -t project.dataset.payments`), and `crp load` refuses to run until you do. After each load it compares BigQuery's row counts with the export and exits with an error if any table has fewer rows. Details in decision 48.

1. Create a project in the Google Cloud console and open BigQuery in it. Do not add billing.
2. Install the [gcloud CLI](https://cloud.google.com/sdk/docs/install) and run `gcloud auth application-default login`. The client library finds those credentials on its own. No key file is used or needed, and none should ever go in this repo.
3. Set `GCP_PROJECT` in `.env`.
4. Run `uv run crp load --dry-run`, then `uv run crp load`. The dataset is created if it is missing.

Example queries are in `sql/`. Run each with `bq query --dry_run` first to see the bytes scanned.

## The gold set

Extraction accuracy is only known against rows typed by hand from the real PDFs. Label about 50 rows, including hard cases on purpose (a scan, a wrapped vendor, a page break, a void). The steps are in [data/gold/README.md](data/gold/README.md). Run `crp eval` after labelling, and read the mismatch file against the PDF before changing any code.

## Run it end to end

```
uv run crp crawl
uv run crp extract --method text
uv run crp extract --method ocr
uv run crp extract --method llm
uv run crp validate
uv run crp eval
uv run crp finalize
uv run crp match
uv run crp agencies check
uv run crp export
uv run crp load --dry-run
uv run crp load
```

Before trusting `MERGE_AT` and `REVIEW_AT`, read 20 rows of `vendor_review_pairs` and 20 vendors with more than one alias in `vendor_aliases`.

Tests use synthetic data and no network: `uv run pytest` and `uv run ruff check .`

## Results

No results yet. Numbers here will come from real runs, each with the command that produced it.

## What breaks and what's next

- Nothing has run on real data yet. The match thresholds and the validation rules are defaults, not findings.
- Rows are read with line rules (a date at the start, an amount at the end). A layout with the amount in the middle or the check number before the date becomes rejects, not rows.
- A vendor name can wrap onto 2 more lines after its first, so one printed on up to 3 lines is kept whole. A 4th line is rejected as unattached text. Real names that run longer are cut, and a heading right after a row can be glued on.
- Two real payments with the same agency, check number, date and amount can collide on `row_id`, most likely with empty check numbers (ACH, wires).
- The printed-total check can pass when two errors cancel out, and files with no passing method are still loaded, marked `unverified`.
- About 50 gold rows cannot give an accuracy figure worth quoting, and the hard cases in it make the scores lower than the whole dataset would.
- Vendor blocking misses typos in the first letters of a name, and chained matches can merge names that are clearly different.
- Matching stays inside one agency, so the same company in two agencies is two vendors. `vendor_id` changes if the most frequent spelling of a vendor changes.
- The load keeps the copy from the newest file by download time, not by publication date.
- The load replaces the whole table every time. With billing on, `MERGE` or partition replacement would be the next step. Not built.

Every design choice, with the options that were rejected, is in [docs/decisions.md](docs/decisions.md).
