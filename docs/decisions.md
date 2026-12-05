# Decisions

Each entry is a choice made in a PR. Status stays PROPOSED until the owner confirms it.

## PR 1: scaffold, manifest, crawler

### 1. DuckDB for pipeline state (not SQLite)

Options considered:
- SQLite: in the standard library, great for small row-at-a-time writes. Weak at the analytical SQL later stages need.
- DuckDB: one file, same SQL we will use for staging and evaluation, reads CSV/Parquet directly. Heavier install, single writer.
- Plain CSV or JSON files: no dependency, but no uniqueness constraint, so idempotency would be hand-written.

Chosen: DuckDB. The same engine holds the manifest now and staging tables later, and the primary key gives idempotency for free. The single-writer limit is fine for a sequential batch job.

Status: PROPOSED, owner to confirm

### 2. Manifest key is (url, sha256), SHA-256 of the raw bytes

Options considered:
- Key on url only: simple, but a re-uploaded file silently replaces the old one and history is lost.
- Key on sha256 only: dedupes identical files, but loses which URL and agency each copy came from.
- Key on (url, sha256): same URL with new bytes is a new row, same bytes at the same URL is never inserted twice.

Chosen: (url, sha256). Registers get corrected and re-posted, and we want both versions so the pipeline can say which one a row came from. SHA-256 over MD5/SHA-1 because it costs nothing at this file size and nobody has to explain a collision argument.

Status: PROPOSED, owner to confirm

### 3. File type comes from the bytes, not the URL or Content-Type

Options considered:
- Trust the URL extension: free, wrong for login pages and error pages served at a .pdf URL.
- Trust the Content-Type header: better, but many small government servers send application/octet-stream or the wrong type.
- Sniff the first bytes (%PDF, PK zip with xl/workbook.xml, HTML markers): a few lines of code, matches what the file really is.

Chosen: sniff the bytes. A PDF link that returns HTML is logged and skipped, never stored, so later stages never try to parse a login page as a register. The URL extension is still used as the expectation to compare against.

Status: PROPOSED, owner to confirm

### 4. Link discovery: stdlib HTML parser, same host, extension allowlist

Options considered:
- Regex over the HTML: shortest, breaks on odd quoting and relative links.
- BeautifulSoup or lxml: robust, but an extra dependency for one job (collect `<a href>`).
- html.parser from the standard library: no dependency, handles quoting, resolves relative links with urljoin.

Chosen: html.parser. A link counts only if it is an `<a href>`, http(s), on the same host (exact netloc match) as the index page, and its path ends in .pdf, .xlsx or .csv. Nothing else is followed and there is no recursion into sub-pages. The cost is that file links hosted on a CDN or document service, and links with no extension (for example `/DocumentCenter/View/123`), are missed.

Status: PROPOSED, owner to confirm

### 5. Index pages are fetched every run and not stored

Options considered:
- Store index HTML in the manifest like any other file: full provenance, but pages with a date or a session token would create a new version every run.
- Send If-None-Match to the index page too: saves bytes, but dynamic pages often ignore validators or change their ETag on every request, so the saving is unreliable.
- Fetch the index in full each run, store only data files: one cheap request per source, link discovery always sees the current page.

Chosen: fetch in full, do not store. Data files are revalidated with their own ETag / Last-Modified. The manifest then holds data files only.

Status: PROPOSED, owner to confirm

### 6. robots.txt handling

Options considered:
- Skip robots.txt: not acceptable for a crawler that identifies itself and uses public sites.
- urllib.robotparser with its own fetch (`read()`): standard library, but it treats 401/403 as disallow-all and does not use our User-Agent or rate limit.
- urllib.robotparser for parsing, our own fetch: our headers, our delay, our rule for error codes.

Chosen: our own fetch, robotparser for the rules. 200 parses the rules, 4xx means no robots.txt so everything is allowed (RFC 9309), 5xx or a network error means disallow everything for this run. Rules are cached per scheme and host for the run. Redirects are followed by hand so every hop is checked.

Status: PROPOSED, owner to confirm

### 7. Rate limit: sequential, at least 2 seconds between requests to one host

Options considered:
- Concurrent downloads with a per-host semaphore: faster on many hosts, more code and harder to reason about.
- Sequential with a fixed delay per host: slow, obviously polite, trivial to test.
- Adaptive delay from response times: kind to slow servers, more moving parts.

Chosen: sequential with a fixed per-host delay (default 2.0 s). The delay, the clock and the sleep function are constructor arguments so tests run in milliseconds. Robots.txt requests and each retry count as requests. At this volume (tens of files a month) speed is not a problem.

Status: PROPOSED, owner to confirm

### 8. Retry policy: tenacity, 3 tries, exponential backoff

Options considered:
- Hand-written loop: no dependency, easy to get the edge cases wrong.
- tenacity decorator with stop_after_attempt(3) and wait_exponential: declarative, readable in an interview.
- More tries with longer waits: better odds on a flaky server, worse manners.

Chosen: tenacity, max 3 tries, retry on 429, 5xx and transport errors (timeouts, connection resets), wait 2 s then 4 s. A 404 or 403 fails at once. After the last try the URL counts as failed and the crawl continues with the next one. Retry-After headers are not read yet.

Status: PROPOSED, owner to confirm

### 9. Raw files are content-addressed and never rewritten

Options considered:
- Name by URL or original filename: readable, but collides across re-uploads and breaks on odd characters.
- Name by timestamp: unique, but the same bytes downloaded twice are stored twice.
- data/raw/<agency_id>/<sha256>.<ext>: same bytes give the same path, so a second download is a no-op.

Chosen: the hash path. Files are written to a .part file and renamed, so a crash never leaves a half-written file under a final name. The extension comes from the detected type.

Status: PROPOSED, owner to confirm

### 10. One nullable status column per later stage

Options considered:
- A separate `file_status` table keyed by sha256: normalised, but a join for every question.
- One status column per stage on `files` (extract, ocr, llm, standardize, load), NULL until the stage runs: one row answers "where is this file".
- Add columns in each later PR: smaller PR 1, but schema migrations for a table that already holds data.

Chosen: the columns now, all NULL. Each later PR only writes its own column. The values (for example `done`, `failed`, `skipped`) are decided by those PRs.

Status: PROPOSED, owner to confirm

### 11. Refuse to run without CONTACT_EMAIL; read .env by hand

Options considered:
- python-dotenv: one more dependency for a ten-line job.
- Default to a placeholder email: the crawler would send a User-Agent nobody can answer.
- Read .env ourselves and exit if CONTACT_EMAIL is missing or still the example value.

Chosen: the last one. Real environment variables take precedence over .env.

Status: PROPOSED, owner to confirm
