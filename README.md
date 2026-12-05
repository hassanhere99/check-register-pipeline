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
