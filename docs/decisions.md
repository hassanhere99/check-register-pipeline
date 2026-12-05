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

Chosen: html.parser. A link counts only if it is an `<a href>`, http(s), on the same host (exact netloc match) as the index page, and its path ends in .pdf, .xlsx or .csv. Nothing else is followed and there is no recursion into sub-pages. Links with no extension (for example `/DocumentCenter/View/123`) are missed. Other hosts are handled by decision 12.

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

Chosen: our own fetch, robotparser for the rules. 200 parses the rules, 4xx means no robots.txt so everything is allowed (RFC 9309), 5xx or a network error means disallow everything for this run. Rules are cached per scheme and host for the run. Redirects are followed by hand so every hop is checked. Decision 13 covers redirects on robots.txt itself.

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

Chosen: tenacity, max 3 tries, retry on 429, 5xx and transport errors (timeouts, connection resets), wait 2 s then 4 s. A 404 or 403 fails at once. After the last try the URL counts as failed and the crawl continues with the next one. Retry-After is handled as in decision 14.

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

### 12. Cross-host file links need an explicit allowlist (`file_hosts` in sources.csv)

Options considered:
- Follow any host linked from an index page: catches document servers, but one stray link sends the crawler to hosts nobody chose, and robots.txt and rate limits for those hosts were never reviewed.
- Same host only, silently: safe, but a source that serves its PDFs from another host yields zero files and nothing says why.
- Same host plus an optional per-source `file_hosts` list (semicolon-separated), with every other file-looking link logged and counted: safe by default, and the owner opts in per source.

Chosen: the third. Links to PDF/XLSX/CSV files on a host that is not allowed are logged at INFO with the host and counted as `offhost_links` in the summary. Allowed hosts go through the same robots.txt check and per-host delay as any other host. The cost is a manual step per source.

Status: PROPOSED, owner to confirm

### 13. robots.txt redirects: follow up to 5 hops, then disallow

Options considered:
- Do not follow redirects: simple, but http to https or bare to www is common, and the redirect response would be read as "no robots.txt" and allow everything.
- Let httpx follow redirects: short, but hops skip our per-host delay and cross-host hops are invisible.
- Follow by hand, max 5 hops (RFC 9309), every hop rate limited. If it still ends in a redirect or loops, treat robots.txt as unreadable and disallow.

Chosen: the third. Failing closed on a loop costs one skipped site, and failing open could crawl something the owner asked us not to.

Status: PROPOSED, owner to confirm

### 14. Retry-After on 429 and 503: honour whole seconds, cap at 60

Options considered:
- Ignore it: simplest, but retrying sooner than the server asked is rude.
- Honour it fully, including HTTP-dates: correct, but a server can stall the crawl for hours.
- Honour a number of seconds, wait the longer of that and our own backoff, cap at 60 s. The HTTP-date form is ignored and falls back to backoff.

Chosen: the third. After 3 tries the URL is marked failed and the next crawl run tries again.

Status: PROPOSED, owner to confirm

## PR 2: text PDF extraction

### 15. Read lines of text, not pdfplumber tables

Options considered:
- pdfplumber `extract_tables()`: gives clean cells when the PDF draws ruling lines. Many registers are plain text with no ruling lines, and there it returns nothing or merges columns (not yet checked against real files), and a wrapped vendor becomes a row with empty cells that still needs special handling.
- Word positions (`extract_words()`) with column boundaries per agency: precise, but every agency needs its own boundaries and a layout change breaks it quietly.
- `extract_text()` then line rules: a payment line starts with a date and ends with an amount, the check number and vendor are in between. Works on any left-to-right layout with those three parts, and each rule is one regex.

Chosen: line rules. They are easy to explain and to debug (print the line, see why it was rejected). The cost is that layouts the rules do not describe fail. Examples: amount in the middle of the line, check number before the date. Those lines become rejects, not wrong rows (decision 20).

Status: PROPOSED, owner to confirm

### 16. How wrapped vendor names are joined

Options considered:
- Use the y-gap between lines: tells wraps from new rows without text rules, but needs word coordinates and a gap threshold per layout.
- Treat every line without a date as a wrap: no extra rules, but titles, footers and stray text would be glued onto vendors.
- A line with no date and no amount, directly after a row on the same page, is a wrap, up to 2 lines per row. Header words, "Page x of y", "Run date" and total lines are recognised first and end the chain.

Chosen: the third. Text is appended to the previous row's vendor with one space, and the row records how many lines were joined (`wrap_lines`, 0 to 2) so wrapped rows can be audited later. A third and later line after the same row is not appended. It goes to `rows_rejected` as "unattached text after row", because a block like "FUND 101 / GENERAL FUND / OPERATING ACCOUNT" is more likely a heading than a vendor that wraps three times. The cost is that a real 3-line vendor name is cut and its tail is rejected (visible, not silent). The cap of 2 is a guess to revisit on real files. A rejected row also ends the chain, so its wrap cannot land on the row before it. A line with an amount but no date is a reject. A wrap that crosses a page break is not joined. Text before the first row of a page (titles) is ignored without a record, since it is not a payment. Known gap: the first 2 lines of a heading block that follows a row are still glued on, so check `wrap_lines = 2` rows first when auditing.

Status: CONFIRMED by owner (cap 2)

### 17. Amounts are Decimal, never float

Options considered:
- float: shortest to write, but 0.1 + 0.2 != 0.3, and sums of thousands of payments drift. PR 3 compares our row sum to the printed total to the cent.
- Integer cents: exact and fast, but every display and every SQL query has to convert, and mistakes are silent.
- Decimal in Python, DECIMAL(18,2) in DuckDB: exact, reads as money, and the schema rejects floats outright.

Chosen: Decimal. The model refuses a float amount, and amounts are parsed from the printed text, never through a float. Voids are negative values.

Status: PROPOSED, owner to confirm

### 18. row_id: hash of agency, check number, date and amount

Options considered:
- Row number or UUID: unique, but a new version of the same register gives every row a new id, so overlapping files would double count.
- Hash of the whole line: stable, but a changed column width or spelling in a re-issued file changes the id.
- sha256 of agency_id, check_number, payment_date (ISO) and amount (fixed 2 decimals), joined with "|". Vendor name and page are left out on purpose, since they change when a register is re-run or re-laid out.

Chosen: the third. Year-to-date registers (Dallas County) repeat old rows in each new file, and this key gives those rows the same id, so they are staged once.

Known weakness: two genuine payments with the same agency, check number, date and amount collide. It matters when the check number is empty (ACH, wires), for example two identical $100 ACH payments to different vendors on one day.

What the code does about it: when the same key shows up again inside one file, the second row gets the key plus its occurrence number ("|2"), so both are kept. The first occurrence has the plain key, so a later YTD file that repeats the same rows in the same order gives the same ids. What it does not cover: the same pair split across two files (the second file looks like a repeat of the first), a register that prints the same row twice by mistake (it is kept as a second payment), and reordered or corrected files where occurrence numbers shift. Adding the vendor to the key would fix some of these but make ids depend on spelling. PR 5 can revisit it after vendor standardisation, with real collisions to look at.

Status: PROPOSED, owner to confirm

### 19. Staging tables: `rows_extracted`, `rows_rejected`, `file_extracts`

Options considered:
- One table per method: no key conflicts, but every consumer has to union them.
- One table with the row_id as key: simplest, but PR 3's OCR and LLM output could not sit next to the text output for comparison in PR 4.
- One table keyed by (row_id, extract_method), plus a rejects table and a small per-file table.

Chosen: the third, in the same DuckDB file as the manifest. Re-running a file deletes that file's rows for that method, then inserts, in one transaction, so a crash leaves the old rows in place. Inserts use INSERT OR REPLACE because of the key: a payment that two overlapping files both contain is stored once and `source_sha256` points at the file extracted last. Side effect: after a parser change, re-run every file of that agency with `--force`, not one. `rows_rejected` has no key (a line can be rejected twice for two reasons in future methods) and keeps the raw line and the reason. `rows_extracted` also has `wrap_lines` (decision 16). `file_extracts` holds pages, scanned pages and the grand total the register printed, which PR 3 uses to validate row sums. The manifest's `extract_status` is `done`, `partial` (at least one scanned page was skipped) or `failed` (the PDF could not be opened).

Status: PROPOSED, owner to confirm

### 20. Never guess: unparseable lines are rejects; scanned pages are skipped

Options considered:
- Drop lines that do not parse: clean output, but the loss is invisible.
- Best-effort fix (swap day and month, infer an amount): more rows, but wrong rows look the same as right ones.
- Record the raw line with a reason and move on. A page with fewer than 20 characters is counted as scanned and skipped, left for OCR in PR 3.

Chosen: the third. A date that is not a real calendar date, a dated line with no amount, and an amount with no date each give a reject. Subtotal lines are skipped on purpose and the grand total is kept per file. A total line must contain an amount, so a wrapped vendor like "TOTAL WINE" is not mistaken for one.

Status: PROPOSED, owner to confirm

### 21. Date forms accepted at the start of a line

Options considered:
- Only numeric dates (MM/DD/YYYY, YYYY-MM-DD): simplest, but some registers print "Jan 5, 2024".
- Any date a library can guess (dateutil): covers everything, and guesses day/month order silently.
- A fixed list of forms, each a regex plus a strptime format: 01/05/2024, 1/5/24, 2024-01-05, 01-05-2024, 5-Jan-2024, Jan 5, 2024, January 5, 2024.

Chosen: the fixed list. Numeric dates are read month first (US registers). A month-name date spans several tokens, so the rest of the line is cut after the matched text, not after one token. A line that matches a form but is not a real date ("Feb 30, 2024") is a reject with the reason. Month-first order for 01-05-2024 is an assumption: a register that prints day first would parse wrongly when the day is 12 or less, and nothing flags it.

Status: PROPOSED, owner to confirm

### 22. Check and payment ids

Options considered:
- Digits only, 4 or more: misses ACH and wire ids and short check numbers.
- Any first token after the date: takes the vendor's first word as an id when there is no id column.
- 3+ digits, or 1-4 letters then an optional dash and 3+ digits (10234, ACH12345, EFT-0042, WT1001), only if at least one more token sits between it and the amount. The id is stored as a string exactly as printed.

Chosen: the third. "3M COMPANY" is not an id (it does not fit the pattern), and a line with only one token between date and amount treats it as the vendor. If that vendor is only digits ("01/05/2024 10234 $5.00"), the row goes to `rows_rejected` with the reason "vendor looks like an id, no vendor name" instead of being staged, since a number is not a payee. Remaining ambiguity: a vendor whose first word is 3+ digits or letters-plus-digits, on a register with no id column ("123 MAIN ST PROPERTIES", "A100 SERVICES"), is read as check number plus vendor. The row is still staged, but `check_number` is wrong and so is its `row_id` input. It shows up as a check number that is unique per row where the rest of the file has blanks.

Status: PROPOSED, owner to confirm

### 23. CONTACT_EMAIL is required by crawl only

Options considered:
- Keep one `get_settings()` that always demands it: extract and later stages would fail for a reason that has nothing to do with them.
- Move the check into the crawl command: a second place that reads settings.
- A `require_email` argument on `get_settings()`, true by default, which extract sets to false.

Chosen: the argument. Crawl behaves as before, and the email is only needed where it goes into a User-Agent.

Status: PROPOSED, owner to confirm
