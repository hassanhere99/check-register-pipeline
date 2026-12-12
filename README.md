# check-register-pipeline

Small end-to-end pipeline for US local government spending data. It crawls the check registers
(lists of payments) that local governments publish as PDFs, reads the rows out of them, checks
them against the totals printed on the registers, scores the extraction methods against a
hand-typed gold set, groups vendor-name variants, and writes the result as Parquet files that
DuckDB can query on your machine. Loading the same tables into BigQuery is optional. It is a
learning project: every design choice, with the options that were rejected, is in
`docs/decisions.md`.

## Run with Docker (recommended)

The image has Python, `poppler-utils` (`pdftotext`, `pdftoppm`) and `tesseract-ocr` inside, so
nothing but Docker has to be installed. State stays on your machine: the container reads and
writes `./data` (PDFs, `state.duckdb`, exports) and reads `.env`, `sources.csv`, `agencies.csv`,
`payee_kinds.csv` and `sql/` from the repository folder.

```
cp .env.example .env            # set CONTACT_EMAIL; do this first, compose mounts the file
docker compose build
docker compose run --rm crp crawl
docker compose run --rm crp extract --method text
docker compose run --rm crp validate
docker compose run --rm crp finalize
docker compose run --rm crp match
docker compose run --rm crp export
docker compose run --rm crp query sql/spend_by_vendor.sql
docker compose run --rm crp --help          # any other command: gold, eval, load, ...
docker compose run --rm test                # ruff + pytest inside the image, no network
```

- Intel Mac and Linux amd64 work as they are; the image is built for the architecture of the
  machine that builds it (nothing is hardcoded).
- **Ollama stays on the host.** Run it natively (`ollama serve`, `ollama pull llama3.2:3b`) and set
  `LLM_MODEL=llama3.2:3b` in `.env`. Inside the container `localhost` is the container itself, so
  with the ollama provider and no `LLM_BASE_URL` in `.env` the container uses
  `http://host.docker.internal:11434` (Docker Desktop provides that name; compose adds it on
  Linux). Set `LLM_BASE_URL` in `.env` for another address, or `CRP_OLLAMA_URL` (shell or `.env`)
  to move only that default. `LLM_PROVIDER` is read from `.env` as usual; `anthropic` and
  `openai` never use `CRP_OLLAMA_URL`.
- File ownership: on Docker Desktop for Mac nothing to do. On Linux the container runs as user
  1000 by default; run `export CRP_UID=$(id -u) CRP_GID=$(id -g)` first if yours differs, so
  `./data` is not written by the wrong user.
- `crp load` (BigQuery, optional) needs Application Default Credentials inside the container;
  the simplest way is to run it natively (below).
- After changing the code, `docker compose build` again.

## Run natively (uv)

System tools: `pdftotext` and `pdftoppm` from poppler, and `tesseract` for `--method ocr`.
macOS: `brew install poppler tesseract`. Debian/Ubuntu: `sudo apt install poppler-utils
tesseract-ocr`. Without `pdftotext`, `crp gold draft` stops, and `crp gold check` exits with 2
(printed totals not compared) unless you pass `--no-totals`.

## Quick start

You need Python 3.12 or newer and [uv](https://docs.astral.sh/uv/). Nothing below needs a cloud
account or an API key.

```
uv sync
cp .env.example .env            # then set CONTACT_EMAIL (it goes into the crawler User-Agent)
uv run crp crawl                # save the PDFs from sources.csv under data/raw/
uv run crp extract --method text
uv run crp finalize             # one row per distinct payment -> rows_final
uv run crp match                # group vendor-name variants -> vendors
uv run crp export               # data/export/*.parquet
uv run crp query sql/spend_by_vendor.sql
```

Each command reads only what the earlier ones wrote, so a stage can be re-run on its own. Run
`finalize` and then `match` again after any extraction change: `finalize` empties the vendor
tables, and `export` stops with a message if `match` has not run since. The stages are described
below; `uv run crp --help` lists every command. Loading into BigQuery (optional) is stage 6.

## Stage 1: crawl

```
uv run crp crawl         # all sources in sources.csv
uv run crp crawl --agency potter_tx
uv run pytest
uv run ruff check .
```

The crawler saves files under `data/raw/<agency_id>/<sha256>.<ext>` and records them in
`data/state.duckdb` (table `files`). On a second run each known file is revalidated with its
ETag / Last-Modified, so an unchanged file comes back as a 304 or as bytes already in the manifest
and nothing new is stored. Index pages are fetched in full every run. Design choices are in
`docs/decisions.md`.

The summary line ends with counters: `skipped` (robots.txt disallows it, or the file is not the
type its link said), `robots_unreadable` (robots.txt could not be read, so that host was not
crawled this run), `failed` (errors after retries) and `offhost_links`. Only `failed` makes the
command exit with code 1.

`sources.csv` lists the pages to crawl. Rows with `verified=no` were found by search and have not
been fetched by a human yet. Check them before relying on them.
If an index page links to files on another host, add that host to the `file_hosts` column
(semicolon-separated). The crawl summary shows `offhost_links` when such links were seen.

## Stage 2: extract

```
uv run crp extract --method text                  # PDFs in the manifest with no extract_status
uv run crp extract --method text --agency potter_tx
uv run crp extract --method text --force          # redo every file
uv run crp extract --method text --retry-failed   # redo only files marked failed or suspect
```

Rows go to `rows_extracted` and unparsed lines to `rows_rejected` in `data/state.duckdb`.
The layout of each file is detected from its header row (Cass County Claims List, Potter County
register; anything else uses the generic line parser). The optional `layout` column in
`sources.csv` forces one. Each file ends with one status in `files.extract_status`, and
`files.extract_reason` says why when it is not `done`:

- `done`: rows found, at most 10% rejected lines, and the rows add up to the printed total.
- `suspect`: rows are staged, but the reject ratio or the total check failed. Look at the reason.
- `failed`: no rows, or an error (corrupt PDF, database error). `--retry-failed` redoes it.
- `partial`: pages with no text layer were skipped, left for OCR.
- `skipped`: a recognised layout that is not extracted on purpose (Cass County Raw register).
- `duplicate`: same text as another file, nothing staged.

## Stage 2b: OCR, LLM and validate

Three methods write the same staging tables, each under its own `extract_method`, so they can be
compared. `text` is the main path. `ocr` and `llm` are for files the text method doubted and for
measuring how good they are (decisions 37 to 40).

```
uv sync --extra ocr --extra anthropic   # only what you use; text needs neither
uv run crp extract --method ocr                    # files whose text status is partial/suspect/failed
uv run crp extract --method ocr --force --agency potter_tx --dpi 300
uv run crp extract --method llm --only-suspect     # same selection, with a model
uv run crp extract --method llm --pages 1-3,7 --limit-pages 20
uv run crp validate --method text
```

**ocr** renders each page at `--dpi` (300), reads word boxes with tesseract (needs the
`tesseract` program and `pdftoppm`/poppler on PATH) and parses them with the same layout
profiles as the text method. It reads every page, not only scanned ones. Its status is
`files.ocr_status`, with `ocr_reason`; seconds per page are in `ocr_pages`.

**llm** sends a page's text lines (30 per call) to a model, or a page image if the page has no
text and the model can read images, and keeps only rows it can find on one printed line of the
page (check number, amount and date together). The printed total is never taken from the model.
Status is `files.llm_status` / `llm_reason`; every call is in `llm_calls`. A file whose pages were
not all read is `partial` ("sampled 3 of 28 pages", "2 pages unread: model cannot read images").
`--pages` picks pages of each file, `--limit-pages N` stops the whole run after N pages. The
summary line shows provider, model, calls and tokens (and cost if you set the prices).

Choose the provider in `.env` (see `.env.example` for every variable):

```
LLM_PROVIDER=ollama          # anthropic | ollama | openai
LLM_MODEL=llama3.2:3b        # required for llm runs
```

- `ollama`: a local server (default `http://localhost:11434`, set `LLM_BASE_URL` for another).
  No key. Vision is off unless you set `LLM_VISION=true` for a model that reads images. A
  CPU-only local model can take minutes per call: sample with `--pages` and `--limit-pages`
  first, and raise `LLM_TIMEOUT_SECONDS` if needed.
- `openai`: `LLM_API_KEY` (or `OPENAI_API_KEY`); `LLM_BASE_URL` can point at any OpenAI-style server.
- `anthropic`: needs `uv sync --extra anthropic`; `LLM_API_KEY` (or `ANTHROPIC_API_KEY`).

`crp validate [--method m]` flags suspicious rows (zero amount that is not a void, implausible
date, odd check number, no vendor) and files whose check numbers go down too often. It only writes
`validation_results`; it never changes a row. The sum against the printed total is not here: it is
part of the status of each file (decision 32).

## Stage 4: evaluate

```
uv run crp eval                                   # every method, data/gold/gold_rows.csv
uv run crp eval --method text --method llm
uv run crp eval --gold path/to/other_gold.csv
uv run crp gold draft --file <sha or prefix> --page 3 --page 9
uv run crp gold check                             # needs pdftotext; --no-totals to skip that
```

`crp eval` compares each method with a hand-typed gold set, only on the pages that appear in it
and that the method actually processed (decision 44). The table is printed and written to
`data/eval/eval_<timestamp>.csv`; every disagreement (missing row, extra row, wrong field) goes
to `data/eval/mismatches_<timestamp>.csv`. Columns: recall (found), strict recall (all four
fields right), precision, per-field accuracy, voids (scored apart), and a cost per page in the
unit each method really uses (decision 47: dollars from `cost_usd` or tokens times the prices in
`.env`; seconds for local models with no prices; seconds for OCR). Under the table: files that
were skipped, duplicates, unread pages, and the tiered estimate (decision 48): files whose text
status is partial, suspect or failed go to the LLM, the rest stay text, with the routed share of
pages taken from the whole corpus and accuracy from the gold pages.

To build the gold set (details in `data/gold/README.md`, plan in `data/gold/pages_plan.csv`):

1. Run `crp extract --method text` (and `ocr` / `llm` if you compare them), then `crp validate`.
2. `crp gold draft` pre-fills a CSV per page from raw `pdftotext`, never from our parser
   (decision 53). Check every field against the PDF, fix it, remove `UNVERIFIED`, and append the
   rows to `data/gold/gold_rows.csv`. Label every payment line on a page, or none of it.
3. Copy values exactly as printed (Cass cuts vendors at 23 characters, copy the cut), amounts
   with 2 decimals. A void is the printed amount with `void` in notes (decision 50).
4. `crp gold check` lists bad lines and, where the page prints a total under each check
   (Potter), whether your rows add up to it.
5. Run `crp eval`, then read the mismatch CSV against the PDF before changing any code.

## Stage 5: finalize and match

```
uv run crp finalize                  # one method per file -> rows_final, with payee_kind
uv run crp match                     # vendors, aliases and review pairs, inside each agency
uv run crp match --scope global      # also merge the same name across agencies
uv run crp agencies check            # agencies.csv against sources.csv and rows_final
```

`finalize` picks one method per file from the quality gate's statuses (the first of text, ocr,
llm that is `done`, else the best of `suspect`, `partial`; `skipped`, `duplicate` and `failed`
files add nothing) and writes one row per distinct payment to `rows_final` (decision 55). A row
is `verified` when its file is `done` and the register printed a total, otherwise `unverified`.
A file with a text page and a scanned page is `partial` for the text method; the OCR method reads every page, so when its read is `done` that file is taken from OCR and can be `verified`. Which files hold a row stays in `row_sources`. It prints counts and totals by agency, status and
`payee_kind`. `payee_kind` (vendor, payroll, tax_benefit, government) comes from the editable
`payee_kinds.csv` (decision 63): payroll lines are tagged, never removed, so totals do not change.

`match` fills `vendors`, `vendor_aliases`, `vendor_review_pairs` and `rows_final.vendor_id`.
Vendor ids are kept in `vendor_ids` across runs, so they do not change when counts change
(decision 61). Similarity thresholds are `MERGE_AT` and `REVIEW_AT` in `.env`. Cut vendor names
(`vendor_truncated`) that are a prefix of another name are listed for review, never merged
(decision 64). Run `finalize` before `match`, and again after any extraction change.

Before trusting the thresholds, read 20 rows of `vendor_review_pairs` and 20 vendors with more
than one alias in `vendor_aliases`, and move `MERGE_AT` and `REVIEW_AT` only after that.

## Stage 6: export, query, load

```
uv run crp export                    # data/export/<table>.parquet
uv run crp export --format csv       # the same tables as CSV instead
uv run crp query sql/top_vendors_across_agencies.sql
uv run crp query sql/spend_by_vendor.sql --limit 50
uv sync --extra bigquery             # only for crp load
uv run crp load --dry-run            # export Parquet, print the plan, send nothing
uv run crp load
```

`export` writes five tables, each from the final tables in `state.duckdb` (decisions 65 to 67):

| Table | One row per | Notes |
| --- | --- | --- |
| `payments` | distinct payment | `rows_final` as it is, plus `agency_name`, `vendor_canonical` and `vendor_scope` (`agency` or `global`, the scope of the last `match`). `flags` is a comma-separated list: the extractor's (`vendor_truncated`, `fiduciary_star`, `image_page`) then the row checks the payment failed (`amount_nonzero`, `date_plausible`, `check_number_pattern`, `vendor_present`), empty if none; flagged rows are kept. `n_sources` is the number of files that printed the payment, `final_status` is `verified` or `unverified`, `payee_kind` is vendor, payroll, tax_benefit or government. `amount` is exact (DECIMAL(18,2), BigQuery NUMERIC), never a float. |
| `payment_sources` | payment and file that printed it | `row_id`, `extract_method`, `source_sha256`, `page`, `url`. How to get from a payment to its PDF. |
| `vendors` | vendor | `canonical_name`, `n_aliases`, `n_rows`, `total_amount`, `payee_kind`. |
| `vendor_aliases` | name variant | `vendor_name_norm` to `vendor_id`, with `n_rows`. |
| `vendor_review_pairs` | pair left apart | Names `match` did not merge; a person decides. |

`payments` is not deduplicated again on export: a year-to-date register repeats earlier payments
in every new file, and `finalize` has already made that one row per payment. A sum over
`payments.amount` is the total of `rows_final`. A "vendors only" figure is
`WHERE payee_kind = 'vendor'`. The key of `payments` is `(row_id, extract_method)`, the same as in `rows_final`. Export stops if any row has no `vendor_id` or `match` has not recorded its scope (run `match` after
`finalize`), and prints `vendor_scope=...`; `crp load` prints it too. A CSV export replaces a Parquet one, and the reverse, so the two never mix.

**Query it locally.** `crp query file.sql` runs an SQL file with DuckDB over the export, with the
five tables as views, and prints a table (`--limit`, default 25). The files in `sql/` use plain
table names and only SQL that DuckDB and BigQuery share, so each one runs unchanged in both:

- `spend_by_vendor.sql`: top vendors per agency with `payee_kind = 'vendor'`, payroll left out.
- `spend_by_vendor_per_agency.sql`: spend per vendor and agency in a date range, every payee kind.
- `top_vendors_across_agencies.sql`: the same name across agencies.
- `payments_printed_in_several_files.sql`: payments in more than one file, with their URLs.
- `vendor_review_pairs.sql`: the name pairs waiting for a decision.

**Load into BigQuery (optional).** `crp load` exports Parquet and then replaces the five tables
in `GCP_PROJECT.BQ_DATASET` with load jobs (`WRITE_TRUNCATE`, explicit schema, `payments`
clustered by `agency_id`, `vendor_id`). Install the client with `uv sync --extra bigquery` and
log in once with `gcloud auth application-default login`: no key file is used or needed, and none
should ever go in this repo (decisions 68 to 72). Set `GCP_PROJECT` (and optionally `BQ_DATASET`,
`BQ_LOCATION`, `BQ_PARTITIONING`) in `.env`. The dataset is created if it is missing. Afterwards
the row count of each table is compared with the export and any difference is an error. To run
an example in BigQuery, dry-run it first to see the bytes scanned:

```
bq query --use_legacy_sql=false --dataset_id=PROJECT:DATASET --dry_run < sql/spend_by_vendor.sql
bq query --use_legacy_sql=false --dataset_id=PROJECT:DATASET < sql/spend_by_vendor.sql
```

The load is written for the BigQuery sandbox, a project with no billing: no DML and no
streaming, so only load jobs are used, and tables expire after 60 days (run `crp load` again).
Partitioning is off by default because in the sandbox a partition expires 60 days after its own
date, so a table partitioned on `payment_date` would lose every older payment as it loads.
`BQ_PARTITIONING=month` is for projects with billing on. To switch modes, drop the payments
table first (`bq rm -t project.dataset.payments`); `crp load` refuses to load over a table whose
layout differs and prints that command. Decision 71 has the details.

## Results on the real data

Cass County and Potter County, Texas, 17 PDFs, run with `crp extract --method text`, `finalize`,
`match`, `export`:

| Table | Rows |
| --- | --- |
| `payments` | 6,646 (total 11,565,710.80, all `verified`, 37 printed in more than one file) |
| `payment_sources` | 6,683 |
| `vendors` | 631 (from 633 names) |
| `vendor_aliases` | 633 |
| `vendor_review_pairs` | 8 |

The match thresholds and the payee-kind rules are defaults read from these two agencies, not
findings about others. The BigQuery load has been tested only against a fake client, never
against a real project.

## What breaks and what's next

- Rows are read with layout profiles or line rules (a date, an amount); a layout it does not know
  becomes rejects, not rows. Scanned pages need `--method ocr` or `llm`.
- Two real payments with the same agency, check number, date, amount and vendor have one
  `row_id` and appear once (decision 23).
- A file is read by one method. In a file that mixes text and scanned pages, an OCR misread on a text page makes the OCR read `suspect`, and the exact text rows are not used for that page.
- The printed-total check can pass when two errors cancel out, and files with no passing method
  are still exported, marked `unverified`.
- About 50 gold rows cannot give an accuracy figure worth quoting.
- Vendor blocking misses typos in the first letters of a name, and chained matches can merge
  names that are clearly different. Matching stays inside one agency by default.
- The `payee_kind` rules miss spellings they were not written from (for example an insurer's
  claims wire is tagged `vendor`).
- `crp load` replaces whole tables. With billing on, `MERGE` or partition replacement would be
  the next step; not built.

Every design choice, with the options that were rejected, is in
[docs/decisions.md](docs/decisions.md).
