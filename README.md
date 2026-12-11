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
