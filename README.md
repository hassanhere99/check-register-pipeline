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
