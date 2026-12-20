# check-register-pipeline

Pipeline for US local government spending data. It crawls the check registers (lists of
payments) that local governments publish as PDFs, reads the rows out of them, checks each file's
rows against the total printed on the register, groups vendor-name variants, and writes Parquet
files that DuckDB queries on your machine. Loading the tables into BigQuery is optional. It is a
learning project; every design choice, with the options that were rejected, is in
[docs/decisions.md](docs/decisions.md).

```
crawl -> extract -> validate -> finalize -> match -> export -> query
          (text)                                       |
                                         optional:     +-> load (BigQuery)
                                         eval + gold set, to measure extraction
```

Text extraction is the main path. OCR and LLM extraction are fallbacks for files the text method
doubted, and the way to measure how good each method is.

## Quick start (Docker)

You need Docker Desktop (or Docker Engine with compose). The image has Python, poppler and
tesseract, so nothing else is installed on the machine. State stays in `./data`.

```
cp .env.example .env            # set CONTACT_EMAIL first; compose mounts this file
docker compose build
docker compose run --rm test    # ruff + pytest inside the image, no network
docker compose run --rm crp crawl
docker compose run --rm crp extract --method text
docker compose run --rm crp validate
docker compose run --rm crp finalize
docker compose run --rm crp match
docker compose run --rm crp export
docker compose run --rm crp query sql/spend_by_vendor.sql
docker compose run --rm crp --help          # every other command
```

Results are in `data/export/*.parquet` (five tables) and `data/state.duckdb`. Each stage reads
only what the earlier ones wrote, so one can be re-run alone. After any change to extraction, run
`finalize` and then `match` again: `finalize` empties the vendor tables, and `export` stops if
`match` has not run since. After changing the code, run `docker compose build` again.

Docker notes:

- The container reads and writes `./data` and reads `.env`, `sources.csv`, `agencies.csv`,
  `payee_kinds.csv` and `sql/` from the repository folder.
- Intel Mac and Linux amd64 work as they are; the image is built for the machine that builds it.
- On Linux the container runs as user 1000. If yours differs, run
  `export CRP_UID=$(id -u) CRP_GID=$(id -g)` first. Docker Desktop for Mac needs nothing.
- Ollama (for the LLM fallback) runs on the host, not in a container; see
  [docs/llm-and-ocr.md](docs/llm-and-ocr.md).
- `crp load` (BigQuery) needs credentials that the container does not have; see
  [docs/bigquery.md](docs/bigquery.md).

## Example queries

`crp query <file.sql> [--limit N]` runs an SQL file with DuckDB over the export, with the five
tables as views. The files in `sql/` use SQL that DuckDB and BigQuery share.

| File | Question |
| --- | --- |
| `sql/spend_by_vendor.sql` | Top vendors per agency, with payroll, taxes/benefits and other governments left out |
| `sql/spend_by_vendor_per_agency.sql` | Spend per vendor and agency in a date range, every payee kind |
| `sql/top_vendors_across_agencies.sql` | Which payee names are paid the most across agencies |
| `sql/payments_printed_in_several_files.sql` | Payments printed in more than one file, with the PDF URLs |
| `sql/vendor_review_pairs.sql` | Vendor name pairs `match` left apart for a person to decide |

## Configuration

`.env` (copy from `.env.example`; it is gitignored). Only `CONTACT_EMAIL` is required.

| Key | Used by | Meaning |
| --- | --- | --- |
| `CONTACT_EMAIL` | crawl | Goes into the crawler User-Agent so a site owner can reach a person. Required |
| `MERGE_AT` / `REVIEW_AT` | match | Name similarity 0-100. At or above `MERGE_AT` (92) names become one vendor; from `REVIEW_AT` (80) up to `MERGE_AT` they are listed for review |
| `PAYEE_KINDS_CSV` | finalize | Path of the payee-kind rules (`payee_kinds.csv`) |
| `LLM_PROVIDER`, `LLM_MODEL` | extract --method llm | `anthropic`, `ollama` (default) or `openai`; the model id (required, no default) |
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_VISION`, `LLM_MAX_TOKENS`, `LLM_NUM_CTX`, `LLM_IMAGE_DPI`, `LLM_TIMEOUT_SECONDS`, `LLM_PRICE_IN_PER_MTOK`, `LLM_PRICE_OUT_PER_MTOK` | llm | Server, key, image reading, limits and optional prices. See [docs/llm-and-ocr.md](docs/llm-and-ocr.md) |
| `CRP_OLLAMA_URL` | llm in Docker | Where ollama is when `LLM_BASE_URL` is blank; compose sets `http://host.docker.internal:11434` |
| `GCP_PROJECT`, `BQ_DATASET`, `BQ_LOCATION`, `BQ_PARTITIONING` | load | Optional BigQuery target. See [docs/bigquery.md](docs/bigquery.md) |

CSV files in the repository root:

- `sources.csv`: the pages to crawl (`agency_id`, `agency_name`, `state`, `url`,
  `expected_format`, `verified`, `file_hosts`, `layout`). `file_hosts` lists extra hosts that
  files may be on (semicolon-separated); `layout` forces a layout profile. `verified=no` means
  nobody has checked the row by hand.
- `agencies.csv`: the agency master (`agency_id`, `name`, `aliases`). `crp agencies check`
  compares it with `sources.csv` and `rows_final`.
- `payee_kinds.csv`: rules that tag a payee as `payroll`, `tax_benefit` or `government`; no match
  means `vendor`. First match wins. Rows are tagged, never removed.

To add an agency: add a row to `sources.csv` with a new `agency_id` and the index page or PDF URL,
add the same `agency_id` to `agencies.csv`, run `crp agencies check`, then
`crp crawl --agency <id>` and `crp extract --method text --agency <id>`. A layout the parser does
not know turns into rejects (see the extract status and reason); a new layout needs code. Add
`payee_kinds.csv` rules only after reading the vendor list.

## Stages

Per-stage detail, statuses and the export tables are in [docs/stages.md](docs/stages.md).

| Command | What it does | Writes | Guarantee |
| --- | --- | --- | --- |
| `crp crawl` | Fetches each source in `sources.csv`, saves PDFs under `data/raw/<agency_id>/` | `files` | Respects robots.txt, 2 s between requests; files are stored by SHA-256 and never rewritten |
| `crp extract --method text` | Reads rows with layout profiles | `rows_extracted`, `rows_rejected`, `row_sources` | A file is `done` only when at most 10% of lines were rejected and the rows sum to the printed total; otherwise `suspect`, `failed` or `partial` |
| `crp validate` | Flags odd rows and check-number order | `validation_results` | Never changes a row |
| `crp finalize` | One method per file, one row per distinct payment, tags `payee_kind` | `rows_final` | `verified` only if the file is `done` and printed a total |
| `crp match` | Groups vendor-name variants | `vendors`, `vendor_aliases`, `vendor_review_pairs` | Ids are stable across runs; cut names are reviewed, never merged |
| `crp export` | Writes the final tables | `data/export/*.parquet` | Stops if a row has no vendor or `match` is stale; `amount` is exact decimal |
| `crp query` | Runs an SQL file over the export | printed table | Same SQL runs in BigQuery |
| `crp eval`, `crp gold ...` | Scores methods against the gold set | `data/eval/*.csv` | Compares only gold pages |
| `crp load` | Replaces the BigQuery tables | BigQuery | Row counts are compared with the export |

## Optional paths

- **LLM fallback.** `crp extract --method llm --only-suspect` (or `--pages 1-3,7 --limit-pages 20`
  to sample) sends pages of doubtful files to a model, and keeps only rows it can find on one
  printed line of the page. Ollama runs natively on the host (`ollama pull llama3.2:3b`,
  `LLM_MODEL=llama3.2:3b`); anthropic and openai also work. A 3B model on a CPU was not accurate
  enough to rely on (see results). Details in [docs/llm-and-ocr.md](docs/llm-and-ocr.md).
- **OCR.** `crp extract --method ocr` renders pages and reads them with tesseract, for scanned
  files. None of the current files needs it.
- **Evaluation.** `crp eval` scores each method against `data/gold/gold_rows.csv`. The gold set
  is read off the PDF pages: `crp gold draft` pre-fills them, `crp gold check` validates the file.
  See [docs/gold-and-eval.md](docs/gold-and-eval.md) and [data/gold/README.md](data/gold/README.md).
- **BigQuery.** `crp load --dry-run` prints the plan and sends nothing; `crp load` needs the
  `bigquery` extra and Application Default Credentials. See [docs/bigquery.md](docs/bigquery.md).

## Results on real data

Run on 2026-12-19 (pipeline with uv, tests in Docker) with Potter County TX (1 file, September
2020) and Cass County TX (21 files, January to November 2026):

- Extract (text): 22 files, of which 12 done, 9 skipped, 1 duplicate and 0 suspect or failed.
  8,809 rows. The rows of every `done` file sum to its printed total.
- Rejects: 162, all voided check lines; 0 lines failed to parse.
- Finalize: 8,699 payments, $15,886,159.12, all `verified`. 110 payments were printed in two
  files and are counted once.
- Match: 716 names became 713 vendors; 17 pairs wait for review.
- 552 tests pass in the Docker test image.
- On January to August the run reproduces the earlier numbers exactly (6,683 rows, 155 rejects,
  6,646 payments, $11,565,710.80).

Total by `payee_kind`:

| Agency | vendor | payroll | tax_benefit | government |
| --- | ---: | ---: | ---: | ---: |
| cass_tx | 6,371,537.98 | 5,094,538.49 | 1,094,156.26 | 630,261.67 |
| potter_tx | 976,037.08 | 1,189,466.20 | 507,876.11 | 22,285.33 |

The match thresholds and payee-kind rules were set by reading these two agencies; they are not
findings about others. In an earlier run (2026-12-12, not repeated), a local `llama3.2:3b` run on
one Potter page kept 10 rows and rejected 8.

Known source problems: `stlps_mo` (the single PDF URL now returns 404), `richland_sc` (the page
moved, 404), `dallas_tx` (robots.txt timed out, so the host was skipped). The BigQuery load has
been tested only against a fake client. Other limits are in [docs/stages.md](docs/stages.md).

### Evaluation

The text method against the gold set: 126 payments and 4 voids on 4 pages (Potter p3 and p4,
Cass 02.2026 p18, Cass 07.2026 p8). The two runs differ only in how gold types one vendor, printed
`T C S D U` and extracted as `TCSDU` (17 rows,
[decision 79](docs/decisions.md#79-a-letter-spaced-name-is-one-word-in-the-gold-set-too)).

| Gold types it as | recall | strict recall | precision | date | check number | amount | vendor name |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `T C S D U`, as printed (before the rule) | 100.0% | 86.5% | 100.0% | 100.0% | 100.0% | 100.0% | 86.5% |
| `TCSDU`, one word (after the rule) | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% |

The method set aside 4 void lines on these pages, the same number as the gold set.
The CSV output of both runs is in [data/gold/eval_runs/](data/gold/eval_runs/). To reproduce the numbers, run extract on the same files, then `crp eval --method text`.

Limits:

- The pages are hard cases picked on purpose, not a random sample, so this is not an error rate
  for the dataset.
- The rule was settled after the first run showed the difference. The extractor did not change.
- The draft was checked against page images with Claude, and 20 rows were spot-checked by hand.
- Only the text method was scored.

## Running without Docker

Needs Python 3.12 or newer, [uv](https://docs.astral.sh/uv/), and system tools: `pdftotext` and
`pdftoppm` from poppler, and `tesseract` for OCR. macOS: `brew install poppler tesseract`.
Debian/Ubuntu: `sudo apt install poppler-utils tesseract-ocr`.

```
uv sync                          # add --extra ocr, --extra anthropic or --extra bigquery as needed
cp .env.example .env             # set CONTACT_EMAIL
uv run crp crawl
uv run crp extract --method text
```

The other commands work the same with `uv run crp ...`. Without `pdftotext`, `crp gold draft`
stops and `crp gold check` exits with 2 unless you pass `--no-totals`.

## Development

```
uv sync --all-extras
uv run ruff check .
uv run pytest
```

Or `docker compose run --rm test`.

```
src/crp/           the package: cli.py, crawl.py, extract/, validate.py, evaluate.py,
                   finalize.py, standardize.py, match.py, export.py, query.py, load_bq.py, gold.py
tests/             pytest suite
sql/               example queries
data/gold/         gold set (rows, pages plan, labelling guide)
docs/              stage detail, LLM/OCR, gold/eval, BigQuery, decisions.md
sources.csv  agencies.csv  payee_kinds.csv  .env.example
Dockerfile  docker-compose.yml
```

Every design choice, with the options that were rejected, is in
[docs/decisions.md](docs/decisions.md).

## License

MIT. See [LICENSE](LICENSE).
