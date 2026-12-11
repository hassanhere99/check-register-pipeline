# check-register-pipeline

Small end-to-end pipeline for US local government spending data.

## How to run (stage 1: crawl)

```
uv sync
cp .env.example .env     # then set CONTACT_EMAIL (it goes into the User-Agent)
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
uv run crp gold check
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
Which files hold a row stays in `row_sources`. It prints counts and totals by agency, status and
`payee_kind`. `payee_kind` (vendor, payroll, tax_benefit, government) comes from the editable
`payee_kinds.csv` (decision 63): payroll lines are tagged, never removed, so totals do not change.

`match` fills `vendors`, `vendor_aliases`, `vendor_review_pairs` and `rows_final.vendor_id`.
Vendor ids are kept in `vendor_ids` across runs, so they do not change when counts change
(decision 61). Similarity thresholds are `MERGE_AT` and `REVIEW_AT` in `.env`. Cut vendor names
(`vendor_truncated`) that are a prefix of another name are listed for review, never merged
(decision 64). Run `finalize` before `match`, and again after any extraction change.

Before trusting the thresholds, read 20 rows of `vendor_review_pairs` and 20 vendors with more
than one alias in `vendor_aliases`, and move `MERGE_AT` and `REVIEW_AT` only after that.
