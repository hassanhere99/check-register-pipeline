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
`data/state.duckdb` (table `files`). Running it twice downloads nothing new. Design choices are
in `docs/decisions.md`.

`sources.csv` lists the pages to crawl. Rows with `verified=no` were found by search and have not
been fetched by a human yet. Check them before relying on them.
If an index page links to files on another host, add that host to the `file_hosts` column
(semicolon-separated). The crawl summary shows `offhost_links` when such links were seen.

## Stage 2: extract

```
uv run crp extract --method text                  # PDFs in the manifest with no extract_status
uv run crp extract --method text --agency potter_tx
uv run crp extract --method text --force          # redo files that already have a status
```

Rows go to `rows_extracted` and unparsed lines to `rows_rejected` in `data/state.duckdb`.
Pages with no text layer are skipped and counted, and the file is marked `partial`.

## Stage 3: OCR, LLM, validate

```
uv run crp extract --method ocr                   # scanned pages only
uv run crp extract --method ocr --all-pages --dpi 300
uv run crp extract --method llm                   # needs ANTHROPIC_API_KEY and LLM_MODEL in .env
uv run crp extract --method ocr --agency potter_tx --force
uv run crp validate                               # every method
uv run crp validate --method llm --min-date 2015-01-01 --tolerance 0.00
```

Each method writes to `rows_extracted` with its own `extract_method`. Calls to the model go to
`llm_calls`, per-page OCR settings to `ocr_pages`, and check results to `validation_results`.
Prices for cost figures are optional (`LLM_PRICE_IN_PER_MTOK`, `LLM_PRICE_OUT_PER_MTOK` in `.env`).

## Stage 4: evaluate

```
uv run crp eval                                   # every method, data/gold/gold_rows.csv
uv run crp eval --method text --method llm
uv run crp eval --gold path/to/other_gold.csv
```

It compares each method with a hand-typed gold set, only on the pages that appear in that set.
The table is printed and also written to `data/eval/eval_<timestamp>.csv`. Every disagreement
(missing row, extra row, wrong field) goes to `data/eval/mismatches_<timestamp>.csv`. Below the
table is a tiered estimate ("text first, LLM only for pages that fail validation"), based on the
gold pages only. Cost per page needs `LLM_PRICE_IN_PER_MTOK` and `LLM_PRICE_OUT_PER_MTOK` in `.env`.

To build the gold set (details in `data/gold/README.md`):

1. Run the methods you want to compare first: `crp extract --method text`, `ocr`, `llm`, then
   `crp validate`.
2. Open real PDFs from `data/raw/` and add rows to `data/gold/gold_rows.csv`. Label every payment
   line on a page, or none of it.
3. Copy values exactly as printed, amounts with 2 decimals, negative for voids.
4. Include hard cases on purpose: a scan, a wrapped vendor, a page break, a void.
5. Run `crp eval`, then read the mismatch CSV against the PDF before changing any code.

## Stage 5: finalize and match

```
uv run crp finalize                  # one method per file -> rows_final
uv run crp match                     # vendors, aliases and review pairs, inside each agency
uv run crp match --scope global      # also merge the same name across agencies
uv run crp agencies check            # agencies.csv against sources.csv and rows_final
```

`finalize` chooses the method for each file (decision 37) and rebuilds `rows_final`.
`match` writes `vendors`, `vendor_aliases` and `vendor_review_pairs`, and sets `vendor_id` on
`rows_final`. Run `finalize` before `match`, and again after any extraction change. Similarity
thresholds are `MERGE_AT` and `REVIEW_AT` in `.env`.

Before trusting the thresholds, read 20 rows of `vendor_review_pairs` and 20 vendors with more
than one alias in `vendor_aliases`, and move `MERGE_AT` and `REVIEW_AT` only after that.
