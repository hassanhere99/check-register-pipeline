# Decisions

Each entry is a choice made in a PR. Each entry is a choice made in a PR and confirmed by the owner.

## PR 1: scaffold, manifest, crawler

### 1. DuckDB for pipeline state (not SQLite)

Options considered:
- SQLite: in the standard library, great for small row-at-a-time writes. Weak at the analytical SQL later stages need.
- DuckDB: one file, same SQL we will use for staging and evaluation, reads CSV/Parquet directly. Heavier install, single writer.
- Plain CSV or JSON files: no dependency, but no uniqueness constraint, so idempotency would be hand-written.

Chosen: DuckDB. The same engine holds the manifest now and staging tables later, and the primary key gives idempotency for free. The single-writer limit is fine for a sequential batch job.

### 2. Manifest key is (url, sha256), SHA-256 of the raw bytes

Options considered:
- Key on url only: simple, but a re-uploaded file silently replaces the old one and history is lost.
- Key on sha256 only: dedupes identical files, but loses which URL and agency each copy came from.
- Key on (url, sha256): same URL with new bytes is a new row, same bytes at the same URL is never inserted twice.

Chosen: (url, sha256). Registers get corrected and re-posted, and we want both versions so the pipeline can say which one a row came from. SHA-256 over MD5/SHA-1 because it costs nothing at this file size and nobody has to explain a collision argument.

### 3. File type comes from the bytes, not the URL or Content-Type

Options considered:
- Trust the URL extension: free, wrong for login pages and error pages served at a .pdf URL.
- Trust the Content-Type header: better, but many small government servers send application/octet-stream or the wrong type.
- Sniff the first bytes (%PDF, PK zip with xl/workbook.xml, HTML markers, a delimited-text check): a few lines of code, matches what the file really is.

Chosen: sniff the bytes. A PDF link that returns HTML is logged and skipped, never stored, so later stages never try to parse a login page as a register. HTML is recognised loosely (any of `<!doctype html`, `<html`, `<head`, `<body`, `<a `, `<div`, `<table`, `<p>`, `<script`, `<title` or `<!--` in the first 2048 bytes, any case), because error pages often have no doctype. Text is accepted as CSV only if the first few non-empty lines split into the same number (at least 2) of fields on one of `,` `;` tab or `|`, so a plain-text soft-404 or JSON is rejected. A UTF-8 character cut off at byte 2048 is ignored, and text that is not UTF-8 is accepted as cp1252 or latin-1 (government exports often are) if it has no NUL or control bytes. Known limit: a CSV with a title row above a differently shaped header is skipped. The URL extension is still used as the expectation to compare against.

### 4. Link discovery: stdlib HTML parser, same host, extension allowlist

Options considered:
- Regex over the HTML: shortest, breaks on odd quoting and relative links.
- BeautifulSoup or lxml: robust, but an extra dependency for one job (collect `<a href>`).
- html.parser from the standard library: no dependency, handles quoting, resolves relative links with urljoin.

Chosen: html.parser. Links resolve against the index page's final URL after redirects, or against its first `<base href>` if it has one, and the final host counts as allowed alongside the source host. A link that cannot be parsed (for example `http://[bad/a.pdf`) is logged and skipped. A link counts only if it is an `<a href>`, http(s), on an allowed host (exact netloc match), and its path ends in .pdf, .xlsx or .csv. Nothing else is followed and there is no recursion into sub-pages. Links with no extension (for example `/DocumentCenter/View/123`) are missed. Other hosts are handled by decision 12.

### 5. Index pages are fetched every run and not stored

Options considered:
- Store index HTML in the manifest like any other file: full provenance, but pages with a date or a session token would create a new version every run.
- Send If-None-Match to the index page too: saves bytes, but dynamic pages often ignore validators or change their ETag on every request, so the saving is unreliable.
- Fetch the index in full each run, store only data files: one cheap request per source, link discovery always sees the current page.

Chosen: fetch in full, do not store (after following redirects, see decision 15). Data files are revalidated with their own ETag / Last-Modified. The manifest then holds data files only.

### 6. robots.txt handling

Options considered:
- Skip robots.txt: not acceptable for a crawler that identifies itself and uses public sites.
- urllib.robotparser with its own fetch (`read()`): standard library, but it treats 401/403 as disallow-all and does not use our User-Agent or rate limit.
- urllib.robotparser for parsing, our own fetch: our headers, our delay, our rule for error codes.

Chosen: our own fetch, robotparser for the rules. 200 parses the rules, 4xx other than 429 means no robots.txt so everything is allowed (RFC 9309). The fetch is retried like any other request (decision 8), and 429 is treated like 5xx. If it is still unreadable after the retries (429, 5xx, a network error or a redirect loop), the host is not crawled for this run. Those URLs are counted as `robots_unreadable` in the summary and logged as "robots.txt unreadable", separate from `skipped` ("disallowed by robots.txt"), so an outage is not mistaken for a site that said no. Rules are cached per scheme and host for the run. Redirects are followed by hand so every hop is checked. Decision 13 covers redirects on robots.txt itself.

### 7. Rate limit: sequential, at least 2 seconds between requests to one host

Options considered:
- Concurrent downloads with a per-host semaphore: faster on many hosts, more code and harder to reason about.
- Sequential with a fixed delay per host: slow, obviously polite, trivial to test.
- Adaptive delay from response times: kind to slow servers, more moving parts.

Chosen: sequential with a fixed per-host delay (default 2.0 s). The delay, the clock and the sleep function are constructor arguments so tests run in milliseconds. Robots.txt requests and each retry count as requests. At this volume (tens of files a month) speed is not a problem.

### 8. Retry policy: tenacity, 3 tries, exponential backoff

Options considered:
- Hand-written loop: no dependency, easy to get the edge cases wrong.
- tenacity decorator with stop_after_attempt(3) and wait_exponential: declarative, readable in an interview.
- More tries with longer waits: better odds on a flaky server, worse manners.

Chosen: tenacity, max 3 tries, retry on 429, 5xx and transport errors (timeouts, connection resets), wait 2 s then 4 s. A 404 or 403 fails at once. After the last try the URL counts as failed and the crawl continues with the next one. Retry-After is handled as in decision 14.

### 9. Raw files are content-addressed and never rewritten

Options considered:
- Name by URL or original filename: readable, but collides across re-uploads and breaks on odd characters.
- Name by timestamp: unique, but the same bytes downloaded twice are stored twice.
- data/raw/<agency_id>/<sha256>.<ext>: same bytes give the same path, so a second download is a no-op.

Chosen: the hash path. Files are written to a .part file and renamed, so a crash never leaves a half-written file under a final name. The extension comes from the detected type.

### 10. One nullable status column per later stage

Options considered:
- A separate `file_status` table keyed by sha256: normalised, but a join for every question.
- One status column per stage on `files` (extract, ocr, llm, standardize, load), NULL until the stage runs: one row answers "where is this file".
- Add columns in each later PR: smaller PR 1, but schema migrations for a table that already holds data.

Chosen: the columns now, all NULL. Each later PR only writes its own column. The values (for example `done`, `failed`, `skipped`) are decided by those PRs.

### 11. Refuse to run without CONTACT_EMAIL; read .env by hand

Options considered:
- python-dotenv: one more dependency for a ten-line job.
- Default to a placeholder email: the crawler would send a User-Agent nobody can answer.
- Read .env ourselves and exit if CONTACT_EMAIL is missing or still the example value.

Chosen: the last one. Real environment variables take precedence over .env.

### 12. Cross-host file links need an explicit allowlist (`file_hosts` in sources.csv)

Options considered:
- Follow any host linked from an index page: catches document servers, but one stray link sends the crawler to hosts nobody chose, and robots.txt and rate limits for those hosts were never reviewed.
- Same host only, silently: safe, but a source that serves its PDFs from another host yields zero files and nothing says why.
- Same host plus an optional per-source `file_hosts` list (semicolon-separated), with every other file-looking link logged and counted: safe by default, and the owner opts in per source.

Chosen: the third. The host of the index page's final URL after redirects is allowed too. Links to PDF/XLSX/CSV files on a host that is not allowed are logged at INFO with the host and counted as `offhost_links` in the summary. Allowed hosts go through the same robots.txt check and per-host delay as any other host. The cost is a manual step per source.

### 13. robots.txt redirects: follow up to 5 hops, then disallow

Options considered:
- Do not follow redirects: simple, but http to https or bare to www is common, and the redirect response would be read as "no robots.txt" and allow everything.
- Let httpx follow redirects: short, but hops skip our per-host delay and cross-host hops are invisible.
- Follow by hand, max 5 hops (RFC 9309), every hop rate limited. If it still ends in a redirect or loops, treat robots.txt as unreadable and disallow.

Chosen: the third. Failing closed on a loop costs one skipped site, and failing open could crawl something the owner asked us not to.

### 14. Retry-After on 429 and 503: honour whole seconds up to 60, give up beyond that

Options considered:
- Ignore it: simplest, but retrying sooner than the server asked is rude.
- Honour it fully, including HTTP-dates: correct, but a server can stall the crawl for hours.
- Honour a number of seconds, wait the longer of that and our own backoff, and give up on the URL if the server asks for more than 60 s. The HTTP-date form and anything that is not plain ASCII digits is ignored and falls back to backoff.

Chosen: the third. Retrying earlier than the server asked would be rude, and waiting longer than 60 s stalls the whole sequential crawl, so a larger value fails that URL at once (counted as `failed`, logged with the number of seconds requested) and the next run tries again. Otherwise, after 3 tries the URL is marked failed and the next crawl run tries again.

### 15. Redirects on files: follow up to 3 hops by hand

Options considered:
- Let httpx follow redirects: short, but hops skip robots.txt and the per-host delay.
- Do not follow: simple, but http to https and moved files are common, and every one would fail.
- Follow by hand, max 3 hops, each hop checked against robots.txt and rate limited.

Chosen: the third. The manifest is keyed on the URL that was linked, not the final URL, so the same link maps to the same rows across runs and its ETag / Last-Modified are found again. For an index page the final URL is used as the base for its links (decision 4). Known limitation: redirect targets are checked against robots.txt only, not against `file_hosts`, so a redirect can lead the crawler to a host nobody listed.

### 16. One bad URL never stops the run; only `failed` sets the exit code

Options considered:
- Stop at the first error: simple, but one malformed link would hide every file after it.
- Catch only the errors we expect: precise, but an unexpected input (a bad Location header, a disk error) still ends the run.
- Wrap each URL in a broad try/except, log it with the traceback and count it as `failed`.

Chosen: the third. Unparsable links are skipped at extraction. The exit code is 1 only if `failed` is above 0. URLs skipped or not crawled because of robots.txt (`skipped`, `robots_unreadable`) and off-host links (`offhost_links`) exit 0, because they are decisions or settings to review, not crawler errors. The cost is that a robots.txt outage exits 0, so the summary line is the place to look.

### 17. Link scope: .pdf, .xlsx and .csv only

Options considered:
- Follow every link on the index page: catches everything, but also pages, images and logins.
- Allowlist of data extensions: predictable, misses data served another way.
- Also follow .xls, .xlsm and links with no extension (for example `/DocumentCenter/View/123`) by checking the response.

Chosen: the second for now: `.pdf`, `.xlsx` and `.csv`. `.xls`, `.xlsm` and extensionless links are not followed yet. The extensionless case needs a rule for which links are worth fetching, so it waits for a real source that needs it.

### 18. Timeouts, and no download size cap yet

Options considered:
- No timeout: a hung server blocks the run forever.
- One short timeout: protects the run, but large files on slow government servers would fail.
- httpx timeout of 30 s (read, write and pool) with a 10 s connect timeout, plus the retry policy of decision 8.

Chosen: the third. There is no cap on download size yet: the whole body is read into memory and hashed. At this volume that is fine, but a very large file could use a lot of memory. A size cap (check Content-Length, stream and stop) is a candidate for a later PR.

### 19. Unchanged bytes: a 200 with bytes already in the manifest for that URL

Options considered:
- Insert a row anyway: records every fetch, but breaks the (url, sha256) key (decision 2).
- Count it as unchanged and write nothing.
- Count it as unchanged and update the stored validators and a `last_seen_at` column.

Chosen: the second. A 200 whose bytes are already stored for that URL counts as `unchanged`. The stored ETag / Last-Modified are not updated, so a server that changes its ETag without changing the bytes gets a full download each run. Known limitation: if a URL goes back to an older version, we do not record that it is the current one, because the newest row by `fetched_at` stays the newest. A `last_seen_at` column is the candidate fix.
