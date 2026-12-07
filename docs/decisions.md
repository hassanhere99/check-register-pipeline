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

Chosen: the third, in the same DuckDB file as the manifest. Re-running a file deletes that file's rows for that method, then inserts, in one transaction, so a crash leaves the old rows in place. Inserts use INSERT OR REPLACE because of the key: a payment that two overlapping files both contain is stored once and `source_sha256` points at the file extracted last. `file_rows` (added in PR 3, see decision 30) keeps the per-file list. Side effect: after a parser change, re-run every file of that agency with `--force`, not one. `rows_rejected` has no key (a line can be rejected twice for two reasons in future methods) and keeps the raw line and the reason. `rows_extracted` also has `wrap_lines` (decision 16). `file_extracts` holds pages, scanned pages and the grand total the register printed, which PR 3 uses to validate row sums. The manifest's `extract_status` is `done`, `partial` (at least one scanned page was skipped) or `failed` (the PDF could not be opened).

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

### 24. OCR output goes through the same line parser as the text method

Options considered:
- A separate OCR parser tuned to tesseract's quirks (stray characters, swapped letters and digits): can fix more OCR errors, but two sets of rules drift apart, and PR 4 could not tell whether a method difference came from the text or from the rules.
- Use tesseract's word boxes and rebuild columns from coordinates: closest to what a human sees, but a lot more code, and the text method does not use coordinates either.
- Treat OCR as a text source: `pytesseract.image_to_string`, then `parse_page_text` with `extract_method="ocr"`.

Chosen: the third. The parser takes the method name as an argument, nothing else changes. A misread character (a "$" read as "S", a "5" as an "8") either breaks a rule and becomes a reject with the raw line, or passes as a wrong number and is caught only by the printed-total check in `validate.py`. That second case is the real risk, and it is why the total check exists. Tesseract runs with `--psm 6` (one block of text) because the default page layout mode can read columns one after another instead of line by line. Noise on a page can leave junk after the amount, which lands in `description`. The money, date and check number were still right in the synthetic tests, but a junk-filled description is expected on dirty scans.

Status: PROPOSED, owner to confirm

### 25. OCR resolution: 300 dpi by default, configurable

Options considered:
- 150 dpi: about a quarter of the pixels, faster and lighter on memory, but small print (registers are often 8 pt or less) loses detail.
- 300 dpi: the usual OCR recommendation, one A4 page is about 26 MB as a raw RGB image, and the test page took under a second here.
- 600 dpi: more detail for faint or tiny print, four times the memory and time of 300, and it rarely helps when the scan itself was made at 200 dpi.

Chosen: 300, as `--dpi` on `crp extract --method ocr`. Pages are rendered one at a time so memory stays flat. The dpi and OCR seconds of every page go to `ocr_pages`, so PR 4 can compare settings on the gold set instead of guessing. On the synthetic test page the text still read cleanly at 100 dpi and fell apart at 70, but that page uses a clean font at a fixed size, so it says little about real scans.

Status: PROPOSED, owner to confirm

### 26. LLM input: the text layer when there is one, the page image when there is not

Options considered:
- Always send the page image: one code path, and the model sees layout and columns. Costs more input tokens per page, and the model has to read the numbers off pixels when exact text was available.
- Always send the extracted text: cheapest, but a scanned page has none, and column layout can be lost in the text.
- Text if the page has a text layer (same 20-character test as the text method), else a PNG of the page.

Chosen: the third. Digits copied from a text layer are exact, and the model's job is to structure them. Scanned pages have to be images, and the image path is where an LLM can beat OCR, so it must exist. Images are rendered at 150 dpi (A4 is about 1750 px on the long side. Providers downscale large images, so more pixels may only cost upload time. Check the current vision docs for the limit before changing this). One call per page: a bad reply costs one page, and each call has its own token record in `llm_calls` (with `input_kind` text or image). A consequence for PR 4: LLM rows on text pages are only as independent of the text method as the text layer is.

Status: PROPOSED, owner to confirm

### 27. LLM output: forced tool call, then our own validation

Options considered:
- Ask for JSON in the prompt and parse the reply: works most of the time, and fails with prose around the JSON, trailing commas or missing keys.
- Tool use with `tool_choice` forcing one tool whose `input_schema` is the row schema: the reply arrives as a parsed object with the right keys. The API may offer a stricter schema mode, but it was not used because this PR could not be tried against the real API. Check the current docs when the first real run is done.
- The same, plus checks of our own on every row.

Chosen: the third. The schema steers the model but is not trusted. Each row must have string fields, an ISO date, an amount that is a plain 2-decimal string (so no float ever exists), and it must build a valid `ExtractedRow`. A row that fails goes to `rows_rejected` with the raw JSON and the reason. On a page that has a text layer, a row is also rejected if its amount, check number or any vendor word is not in the page text: this stops an invented row, and word-by-word matching is used because a wrapped vendor has the amount printed between its two lines. Amounts, check numbers and vendor words are matched as whole tokens after dropping `$` and thousands commas and ignoring case, so 500.00 is not found inside 1500.00 and ACME is not found in ACMEX. It is still a weak test (a wrong amount that happens to appear elsewhere on the page passes), and it cannot run on image pages. A reply with no tool call, or cut off at `max_tokens`, marks the page failed and the file `partial`, because losing rows silently is worse than a visible gap. Rate limits, dropped connections and 5xx are retried with exponential backoff, 3 attempts (tenacity). The SDK's own retries are turned off so the two do not multiply. Other errors (a bad key, a bad request) stop the file and mark it `failed`.

Status: PROPOSED, owner to confirm

### 28. Token prices come from .env, not from code

Options considered:
- A price table in code: cost is computed anywhere, but prices change and the table is wrong the day after it is written, with no sign that it is stale.
- Fetch prices from the provider at run time: always current, but there is no stable endpoint to rely on and it adds a network call to every run.
- `LLM_PRICE_IN_PER_MTOK` and `LLM_PRICE_OUT_PER_MTOK` in `.env`, both blank in `.env.example`, to be filled from the provider's pricing page.

Chosen: the third. `Settings` exposes them as Decimal or None. This PR stores only tokens, model and latency per call, never a cost, so a price change cannot rewrite history. PR 4 multiplies tokens by the current price when it reports cost, and says so when a price is blank.

Status: PROPOSED, owner to confirm

### 29. Validation flags, it never deletes or changes rows

Options considered:
- Delete or null out rows that fail: the staging tables look clean, but the reason a row vanished is gone, and a too-strict rule silently loses real payments.
- Fix what can be fixed (zero out a bad date, swap digits): more usable rows, and wrong rows that look right.
- Leave `rows_extracted` alone and write every check result to `validation_results` (scope file or row, sha256, row_id, method, check, passed, detail).

Chosen: the third. Passed checks are stored too (detail "ok"), so PR 4 can compute pass rates per method and per check, and the table is replaced per method on every run. Row checks: amount not zero unless the vendor or description says void, date between 2000-01-01 and today (both configurable), check number matches the id pattern when present, vendor not empty and not only digits. "Amount parses" has no check of its own: the amount is a Decimal before it reaches the table, so it cannot fail there. File checks: row sum against the printed total, share of check numbers out of order, and repeated payment keys. The brief asked for duplicate `row_id`s within a method, but `(row_id, extract_method)` is the table's primary key, so those cannot exist. The check instead looks at what the ids are built from: rows that share check number, date and amount in one file. Those are either a register that prints a row twice or two real identical payments (decision 18), and a person has to decide which. Which one it is cannot be told from the data, so the check flags and does not say.

Update (PR 7): the row checks are also run by `crp finalize` on the rows it writes, and the names of the failed ones go into `rows_final.validation_flags` (comma-separated, empty string if none). A smoke run showed that a future-dated row and a zero-amount row loaded with nothing to tell them apart from clean rows, because the flags lived only in `validation_results`, which the load never reads. Flagged rows are still kept, so the rule above stands. The flags are recomputed on every finalize with the same function, so they cannot drift from `crp validate`. `crp finalize --tolerance` and the date limits follow `Rules`, but the date limits have no finalize option yet, so they are the defaults (2000-01-01 to today).

Status: PROPOSED, owner to confirm

### 30. How the printed-total check works and how strict it is

Options considered:
- Exact match only: any difference is a flag. Amounts are exact cents, so a rounding allowance is not needed for correctness, but a register that rounds its total would always flag.
- A percentage tolerance: forgives small misreads, which are the errors this check is there to find. A misread digit is a small percentage of a big total.
- An absolute tolerance in dollars, default 0.00, set with `--tolerance`.

Chosen: the third. The difference is written into `detail` (sum, printed total, difference, row count). The check runs only when the method read every page of the file (`pages_extracted` equals `pages`): a text run that skipped a scanned page, or an OCR run on only the scanned pages, would otherwise always "fail" for a reason that is not an error. Those files are counted in the summary as not compared. Year-to-date registers: `rows_extracted` keeps a payment once, so `source_sha256` points at the newest file that held it. Checking the older file against that column would flag it every time. The table `file_rows` (source_sha256, row_id, extract_method, page, seq) records every file a row appeared in, written by all three methods in the same transaction as `rows_extracted`. The total check and the out-of-order check read a file's rows from `file_rows`. Row checks still run on `rows_extracted`, once per payment. A database staged before this change has an empty `file_rows`, so re-run extract with `--force` there. The out-of-order check works the same way, as a share and not a count: it needs at least 5 numeric check numbers, and flags when more than 20% of the steps go down. Registers sorted by vendor or fund will flag, which is true to the data, and the limit is a starting guess to tune on real files.

Status: PROPOSED, owner to confirm

### 31. Compare only the pages that are in the gold set

Options considered:
- Compare every extracted row against the gold rows: simple, but a method that read 200 pages would score a precision of 5% when only 5 pages are labelled, because the other 195 pages' rows have no gold row to match.
- Compare per file: still wrong, a labelled file has unlabelled pages.
- Compare only the (source_sha256, page) pairs that appear in `gold_rows.csv`, and only those a method actually ran on.

Chosen: the third. A page is either fully labelled or not at all (the labelling guide says so), so every extracted row on a gold page is either matched or a real extra. "Ran on" comes from `ocr_pages` for OCR and `llm_calls` for the LLM. Text records files, not pages, so every gold page of a file text processed counts. That means a scanned page counts against text with zero rows, which is the right outcome. OCR, which by default reads only scanned pages, is not penalised for text pages it never saw. The table shows `gold_pages` and `pages` side by side, so a method scored on 10 of 40 pages is visible. Rows are read from `file_rows`, so a payment repeated in a year-to-date file is found in each file it was printed in.

Status: PROPOSED, owner to confirm

### 32. Matching extracted rows to gold rows: exact first, then a fuzzy fallback

Options considered:
- Exact match on (payment_date, check_number, amount) only: clear, but one misread digit turns one error into two (a missing row and an extra row), and precision and recall both drop for a single mistake. It also cannot tell "wrong amount" from "row not found".
- Optimal assignment (Hungarian algorithm) over a similarity score: finds the best global pairing, but needs a scipy-sized dependency and is harder to explain than the problem needs.
- Two steps, greedy and one to one. Step 1: exact key match. Step 2, for what is left: a pair is a candidate if the date or the amount agrees and either both agree or the vendor similarity (rapidfuzz ratio on whitespace and case normalised names) is at least 80. Candidates are taken best first (more agreeing fields, then higher similarity).

Chosen: the third. Each gold row and each extracted row is used once, so two identical printed payments need two extracted rows (decision 18). A misread amount is then a matched row with a failed amount field, which is what the owner wants to see. Pairs found in step 2 are counted (`fallback_matched` in the code), because a lot of them means the extractor is close but not exact. Weak spots: the 80 threshold is a guess, and a missed payment with the same date and a similar vendor as another payment can be paired with the wrong row. At 50 rows this is rare and the mismatch CSV shows every pair so it can be checked by eye.

Status: PROPOSED, owner to confirm

### 33. Amounts must be exactly equal

Options considered:
- A tolerance (a cent, or 0.1%): forgives rounding, but the errors worth finding are one wrong digit, and a tolerance hides the small ones.
- Compare as float: never. 0.1 + 0.2 is not 0.3.
- Decimal equality, no tolerance.

Chosen: the third. Gold amounts are typed with 2 decimals and extracted amounts are `DECIMAL(18,2)`, so equal means equal. Vendor names are the only field normalised, and only for whitespace and case, so a dropped period or a misread letter still counts as an error. Check numbers are compared as strings, so `00123` and `123` differ. When two check numbers differ only by leading zeros, the field still counts as wrong, but the mismatch is labelled `check_number_leading_zero_only` and tallied in its own column and printed line. Spreadsheets drop leading zeros, so this is more likely a gold file mistake than an extractor bug, and the gold README tells the owner to format that column as Text. Dates are compared as dates.

Status: PROPOSED, owner to confirm

### 34. Cost per page has a different unit for each method

Options considered:
- Convert everything to dollars: OCR runs on the owner's machine, so a dollar figure would need an invented hourly rate for the machine, and it would look more precise than it is.
- Report only the LLM cost: honest, but leaves the comparison between methods blank.
- Report each method in its own unit, labelled in a `cost_unit` column.

Chosen: the third. LLM: tokens from `llm_calls` for the gold pages times the prices from `.env` (decision 28), divided by pages evaluated, in USD. If either price is blank the cell says "price not set". OCR: mean `ocr_seconds` per page from `ocr_pages`. Text: "~0", compute only. This does not make the three comparable in one number. It says how much each costs in what it really consumes. LLM cost per page uses only the latest `llm_calls` row per (file, page, method), so a `--force` re-run does not double a page's cost. All calls stay in the table, and `crp eval` prints a separate line "LLM spend on gold pages, re-runs included" with the total over every call, which is what was actually paid. `ocr_pages` has one row per page (re-runs replace it), so it needs no such handling. The cost is measured on the gold pages only, so it is a sample of the register's layout.

Update (PR 7): a call is written to `llm_calls` as soon as the API call returns, not after the whole file succeeds. A smoke run showed the old way losing the record of calls already paid for when a file failed on a later page (a bad request on page 3 of 4 left no trace of pages 1 and 2), so spend and cost per page came out low. `extract_pdf` now takes an `on_call` callback and `run_llm` passes one that inserts the row and adds the tokens to the run summary. The log is append-only and sits outside the transaction that replaces a file's rows, so a failed file keeps its calls while its rows are still all-or-nothing and a re-run still replaces them. A call that raised (a 4xx, or a 429 or 5xx that ran out of retries) returned no usage, so it has no row. If the API billed for one anyway, it is not in the log.

Status: PROPOSED, owner to confirm

### 35. The tiered estimate: text first, LLM for pages that fail validation

Options considered:
- Do not estimate, only report each method alone: leaves out the question the pipeline is built to answer, whether paying for the LLM everywhere is needed.
- Run the router for real and score it: more exact, but it is another extraction mode to build and explain, and the gold set is too small to tell it apart from the estimate.
- Estimate from existing results: tiered cost per page = share of gold pages where text failed validation times the LLM cost per page (text costs ~0).

Chosen: the third, printed under the table and added to the CSV as the row `tiered_estimate`, always labelled an estimate from the gold pages only. A gold page counts as failed if any of its text rows failed a row check, or its file failed a file check (the file checks cannot say which page is wrong, so every gold page of the file is counted), or text found no rows on it (a scanned page, which a router would see as having no text layer). It uses only the gold pages that both text and the LLM processed, so the share and the LLM cost come from the same pages. It says nothing about accuracy after the switch: a page that text got wrong but passed validation stays wrong, and the estimate does not show it. Compare the recall and accuracy of the text row to see that risk.

Status: PROPOSED, owner to confirm

### 36. Why about 50 gold rows is a starting point, and what it cannot tell you

Options considered:
- Label whole registers (thousands of rows): a better estimate, and days of typing by one person, with typing errors of its own.
- Label a few dozen rows and chase only the failures.
- Label about 50 rows chosen on purpose to include hard cases: a scan, a wrapped vendor, a page break, a void.

Chosen: the third, as a start. It is enough to find out whether the pipeline works at all and where it breaks, and the mismatch CSV turns each failure into something to fix. It cannot give a trustworthy percentage. With 50 rows, a measured accuracy of 96% is consistent with a true value anywhere from roughly 86% to 99% (a 95% interval for a proportion, wider than most people expect), and a difference of a few points between two methods is noise. The hard cases are over-represented on purpose, so the scores are lower than the register as a whole would give, and they cannot be read as the error rate of the full dataset. All rows come from a few files, so they say nothing about agencies and layouts not in the sample. Read the table as "method A fails on these kinds of pages", not as a score to quote. To get a number worth quoting, label more pages at random from each agency, separate from the hard-case set. The gold set is typed by one person, so some gold rows may be wrong: when a mismatch looks like an extractor error, check the PDF before fixing the extractor.

Status: PROPOSED, owner to confirm

## PR 5: standardize, match vendors, link agencies

### 37. Which method's rows become the final rows of a file: per page, first method that read it

Options considered:
- Always use one method (say the LLM): simple, but pays for the model on every page, including clean text PDFs that the free method reads perfectly.
- Merge rows from all methods (union, or vote per row): can recover a row one method missed, but mixes error types, and a payment two methods read slightly differently becomes two rows. Hard to explain and hard to audit.
- Pick one method per file (the first version of this decision): prefer a method whose rows sum to the printed total, in the order text, ocr, llm. It broke on a PDF with a text page and a scanned page. Text skips the scan, OCR reads only the scan, so neither method has the whole file, neither can pass the total, and the file ended up with the text rows only.
- Pick one method per page. For each page, take the rows of the first method in the order text, ocr, llm that really read that page (`file_pages`: text reads the pages it did not skip as scanned, ocr the pages it OCR'd, llm the pages whose reply was usable). A page that gave a row counts as read.

Chosen: the fourth, one method per page, never a mix inside a page. Then the check on the printed total runs on the combined rows of the whole file, with the same function `crp validate` uses (`check_total`), and the file is `verified` if the sum matches. The printed total is the first one found, in the order text, ocr, llm, because a total printed on a scanned page is only seen by OCR. Two more candidates are tried before giving up: each method that read every page by itself. This keeps the old rescue, where the text rows miss the total and an LLM read of the whole file matches it. The first candidate that matches wins, the per-page mix first. If none matches, the per-page mix is kept as `unverified`. A candidate with no rows is never trusted (a register that prints 0.00 is not a register), and a file where some page was read by no method is always `unverified`, and `crp finalize` prints the missing pages. `chosen_method` is stored on each row (it can differ within a file), next to `final_status`. If a text row and an OCR row from different pages share a `row_id` (two identical payments, decision 18), the later one gets the next occurrence number, so the key stays unique in the file. `rows_final` has one row per payment per file, copied from `file_rows`, so a year-to-date file that repeats earlier payments keeps them. A payment printed in two files appears twice in `rows_final` with the same `row_id`, and the load step dedupes it (decision 45). `crp finalize` deletes and rebuilds the whole table, so it is safe to rerun, and it clears `vendor_id` (run `crp match` after it). It now compares the total itself, with `--tolerance` as in `crp validate`, so it does not depend on `validation_results`. A database staged before `file_pages` existed needs `crp extract --force` for each method, until then only pages that gave rows count as read. Weak spots: a page that the first method read but got wrong (rows missing, no error) hides a better read by a later method, and the total check is the only thing that can notice. A method can still match the total with two errors that cancel out.

Status: PROPOSED, owner to confirm

### 38. Vendor name normalisation, and why suffixes only come off the end

Options considered:
- No normalisation, match on the raw text: nothing is lost, but "ACME PAVING LLC" and "ACME PAVING, L.L.C." never meet.
- Heavy normalisation (stemming, stop words, phonetic codes): merges more, but it also merges different companies, and each rule is harder to defend.
- A short fixed recipe in one file (`standardize.py`): uppercase, delete periods and apostrophes (so "L.L.C." becomes "LLC" and "O'BRIEN" becomes "OBRIEN"), turn other punctuation into spaces, "&" into AND, expand six abbreviations (SVCS, SVC, ASSOC, MGMT, DEPT, INTL), then drop legal suffixes (INC, LLC, L L C, CO, CORP, CORPORATION, COMPANY, LTD, LP, LLP, PC, PLLC).

Chosen: the third. Suffixes are removed only from the end, repeatedly ("ACME CO INC" becomes "ACME"), because a suffix word in the middle is part of the name: "CO OP SUPPLY" is not "OP SUPPLY" and "ACME CORP PAVING" is a different business from "ACME PAVING". A name that is only a suffix keeps it, so no vendor gets an empty name. `vendor_name_raw` is never changed, `vendor_name_norm` is a copy beside it. Known costs: removing LLC and INC treats "ACME INC" and "ACME LLC" as one vendor, and two unrelated companies that differ only by suffix will merge. "PC" at the end can be a real word ("IBM PC"). The lists are short on purpose and are meant to grow after reading real review pairs, not before.

Update (PR 7): a trailing VOID or VOIDED token (after punctuation is stripped, so "BETA ELECTRIC (VOID)" counts) is removed from `vendor_name_norm` before the suffixes, because a smoke run showed "BETA ELECTRIC VOID" becoming a separate vendor from "BETA ELECTRIC". Options were to leave it to the fuzzy match (the two names score about 84 with the default scorer, so they sit in the review band and are not merged), to drop the whole row, or to strip the marker. Chosen: strip it, and keep the information in a new boolean `rows_final.is_void`, true when the amount is negative or the raw name ended in the marker. `vendor_name_raw` is untouched. Only a trailing marker counts: "VOID BETA ELECTRIC" is left alone, and a name that is only VOID keeps it. A void shows up in registers as a negative amount, as a VOID in the name, or both, so `is_void` is an either-or flag and a query can sum payments with `NOT is_void`. A negative amount that is a credit and not a void is also marked, and the data cannot tell them apart. Voids are not removed or netted against the original payment: the original and the void are separate rows with different check numbers or amounts, and pairing them is not built.

Status: PROPOSED, owner to confirm

### 39. Thresholds are config, and they come from reading the review band

Options considered:
- Hard-code 90 or 95 because it looks right: quick, and the number will be quoted in an interview without a reason.
- Tune on a labelled set of vendor pairs: the right method, but there is no labelled vendor set yet.
- Two thresholds in config, `MERGE_AT` (default 92) and `REVIEW_AT` (default 80), and a table of pairs in between that a person reads.

Chosen: the third. Scores of at least `MERGE_AT` merge, scores in `[REVIEW_AT, MERGE_AT)` go to `vendor_review_pairs` and are not merged, anything lower is ignored. The defaults are starting points, not findings. The owner should read about 20 review pairs and 20 merged pairs from real data (aliases of one vendor in `vendor_aliases`) and move the numbers if the review band is full of true duplicates (merge threshold too high) or the merged aliases contain different companies (too low). Short names are sensitive: one character in a 10 character name costs about 10 points, and two real companies such as "ACME PAVING AND SEALING" and "ACME PAVING AND STRIPING" score about 85. The settings are read from `.env` or the environment, and `match` prints the values it used.

Status: PROPOSED, owner to confirm

### 40. Blocking key: first 4 characters of the name, words sorted first

Options considered:
- Compare every pair of names: exact, but the work grows with the square of the vendor count. Fine for 500 names, not for 50,000.
- Block on the first 4 characters of the normalised name, as written: cheap, but "PAVING ACME" and "ACME PAVING" land in different blocks even though the scorer (`token_sort_ratio`) would call them identical.
- Block on the first 4 characters of the name with its words sorted alphabetically.

Chosen: the third. It uses the same idea as the scorer, so word order does not matter to either. This is a small change from "first 4 characters of the name" and is the reason the test for "PAVING ACME" can pass. The names compared are all pairs inside one block (and one scope). What it misses: a typo in the first letters of the first sorted word ("AMARICAN PAVING" against "AMERICAN PAVING" are in different blocks and never scored, a test shows it), and a leading extra word that sorts first ("THE ACME" sorts as "ACME THE", which blocks with "ACME" but scores only 66, so it is not merged anyway). Blocking can only lose matches, never create wrong ones, so the cost is recall. A second pass with a different key (last 4 characters, or a phonetic code) would catch more and is not built. A block with thousands of names (a key like "CITY") would be slow, and `crp match` prints the number of blocks, the largest block (key and size) and the number of pairs scored, and warns when the largest block has more than 500 names.

Status: PROPOSED, owner to confirm

### 41. Union-find, and the risk of chaining

Options considered:
- Merge each name into its best match only: no chaining, but depends on the order pairs are seen and leaves two names that both score 100 against a third in different groups.
- Hierarchical clustering with a distance cut: well known, but it needs a distance matrix and a dependency, and the cut has the same chaining problem under another name.
- Union-find over every pair at or above `MERGE_AT`: every connected group becomes one vendor, no order effects, about 20 lines.

Chosen: the third. The risk is chaining: A matches B, B matches C, so A and C merge even if A and C score below the threshold on their own. With names that differ by one character each, a long chain can end up holding names that are clearly different. A test builds a three name chain and shows A and C ending in one vendor. The mitigation is reading the merged aliases (`vendor_aliases`) for the vendors with the most names (`vendors.n_names`), and raising `MERGE_AT`. A review pair whose two names ended up merged through a third is dropped from `vendor_review_pairs`, because there is nothing left to decide there.

Status: PROPOSED, owner to confirm

### 42. Matching stays inside one agency by default

Options considered:
- Match across all agencies: finds the same vendor in several places, which is the question most users of this data ask ("who gets paid by many agencies").
- Match inside each agency only: safe, but the same company in two agencies stays two vendors.
- A flag: `crp match --scope agency|global`, default `agency`.

Chosen: the flag, default `agency`. The same name in two places is not evidence of the same company. SMITH CONSTRUCTION in a Texas county and a Missouri school district are very likely two businesses, and a wrong merge is worse than a missed one: it quietly puts one company's payments on another's name, and nobody reviewing the data finds it. Inside one agency the same name is far more likely to be one payee. A test checks that two agencies with the same name stay apart by default and merge with `--scope global`. In global scope `vendors.agency_id` is null and the review pairs have no agency. Going from agency to global safely would need something besides the name (a state, an address, a tax id), which a check register does not have.

Update (PR 7): `crp match` writes the scope it used to a small table, `pipeline_meta` (key `vendor_scope`, value `agency` or `global`). The load set copies it into a `vendor_scope` column on every payment, and `crp export` prints it. A smoke run showed that nothing in the exported files said which scope produced `vendor_id`, and the two give different vendors for the same data, so a reader could not tell whether two agencies' "ACME" being one vendor or two was intended. The export stops with a message to run `crp match` again if the scope was never recorded (a database matched before this change). Running `crp match` with a different scope replaces the value, and the vendor tables are rebuilt in the same transaction, so the two cannot disagree. `crp finalize` clears `vendor_id` but leaves the scope, and the export refuses rows with no `vendor_id`, so a stale scope is never exported.

Status: PROPOSED, owner to confirm

### 43. vendor_id is a hash of the scope and the canonical name

Options considered:
- A counter (1, 2, 3...): short, but it changes whenever the data or the row order changes, so a vendor_id saved anywhere else points at a different vendor next time.
- A hash of the canonical name only: stable, but two agencies with the same canonical name would share one id, which breaks decision 42.
- A hash of the scope key (the agency_id, or "global") and the canonical name, first 16 hex characters of SHA-256.

Chosen: the third. The canonical name is the most frequent normalised name in the cluster, ties broken alphabetically, so it does not depend on the order rows are read. The same data always gives the same ids, and a test shuffles the rows to show it. It is stable, not permanent: when new files change which spelling is most frequent, the canonical name changes and so does the id. A load step that keeps history should store the id with the date it was made, or keep a table of old ids. 16 hex characters (64 bits) is far more than the vendors of any one agency need to avoid a collision.

Status: PROPOSED, owner to confirm

### 44. The agency master, and how it would map to public ids

Options considered:
- Agency names typed into every source row: no master to maintain, and a spelling change breaks joins.
- One master file (`agencies.csv`: `agency_id`, `name`, `aliases` separated by `;`) that everything else points to by `agency_id`.
- A full reference table of public ids from the start: right in the end, but the five agencies here do not need it, and filling it wrongly is worse than leaving it empty.

Chosen: the second. `agencies.csv` is the one place for agency names and aliases, and `sources.csv` and `rows_final` only carry `agency_id`. The separator was changed from `|` to `;` (the file was not read by any code yet). `crp agencies check` fails on a missing or duplicate `agency_id`, a missing name, a name or alias that belongs to two agencies, any `agency_id` in `sources.csv` that is not in the master, and any `agency_id` in `rows_final` that is not in the master. The check reads files and one table and changes nothing. To map to a real master later: add columns such as `nces_id` (school districts, from the NCES Common Core of Data) and `census_gov_id` (the Census Bureau's government unit identifier, which covers counties, cities and special districts), plus `state` and `type`. The internal `agency_id` stays as the key, so no existing row changes, and the public ids are what a user would join to other public data (enrolment, population, finance surveys). Those ids are not added now because they have to be looked up and checked one by one, and the check does not yet know what a correct one looks like.

Status: PROPOSED, owner to confirm

## PR 6: BigQuery load and README

### 45. One row per payment in the load set: keep the copy from the newest file

Options considered:
- Load `rows_final` as it is: nothing to decide, but a year-to-date register repeats every earlier payment in each new file, so a sum over the table counts those payments several times. The reader would have to know to dedupe.
- Keep the first file's copy (oldest): stable once loaded, but it keeps the version of a row from before any correction in a later file.
- Keep the copy from the newest file by `files.fetched_at` in the manifest, ties broken by the larger `source_sha256`. Record in `n_source_files` how many files the payment appeared in.

Chosen: the third. A later register is the more likely one to carry a corrected spelling or a fixed row, and the tie-break makes the result independent of row order (a test checks that a larger hash loses to a later fetch time, and wins only on a tie). `n_source_files` keeps the information the dedupe would otherwise throw away: it shows how much of the data is repeats and which payments have been seen in several files. A file that is not in the manifest sorts as the oldest. A file fetched from several URLs uses its latest fetch time. Weak spots: `fetched_at` is when we downloaded the file, not when the agency published it, so a backfill crawl of old files can make an old register look newest. `row_id` collisions (decision 18) are not fixed here: two real payments with the same key and the same occurrence number in two files are treated as one. The export stops if any row has no `vendor_id`, so `crp match` has to run first.

Update (PR 7): the load set carries `validation_flags` (STRING, empty string when clean) from `rows_final` to `payments.parquet` and to the BigQuery schema, so a reader can filter with `validation_flags = ''` or look at one check with `LIKE '%date_plausible%'`. Rows with flags are not dropped: the owner decides in a query what to exclude, and a too-strict rule cannot lose a real payment silently (decision 29). `is_void` (BOOL) is carried the same way (decision 38). The column is appended to `PAYMENTS` in `export.py`, which is the one list the Parquet types and the load schema both come from (decision 46).

Status: PROPOSED, owner to confirm

### 46. Parquet as the load format

Options considered:
- CSV: readable by anything, but types are guessed or must be spelled out, dates and amounts depend on text formats, and quoting of vendor names with commas and quotes is a source of silent damage.
- JSON lines: keeps types better than CSV, bigger files, and no decimal type, so an amount is a float or a string.
- Parquet written by DuckDB (`COPY ... TO ... (FORMAT PARQUET)`), with every column cast to an explicit type first.

Chosen: Parquet. The file carries its own types: `DECIMAL(18, 2)` loads as NUMERIC, so amounts never pass through a float (decision 17), DATE stays a date, and the timestamp is written with a time zone so BigQuery reads it as TIMESTAMP and not DATETIME. DuckDB can write it with one statement and no new dependency. The BigQuery client loads the file straight from disk with `load_table_from_file`, so `pyarrow` is not needed. The cost is that a human cannot open the file in a text editor. The types are written once, in `export.py`, and the load job schema is built from the same list, so the two cannot drift. The files go to `data/export/`, which is gitignored.

Status: PROPOSED, owner to confirm

### 47. WRITE_TRUNCATE full reload, and what changes once billing is on

Options considered:
- Incremental load (append only new rows): cheap on a big table, but on the sandbox it means DML or an append job that can duplicate rows when a load is repeated, and it cannot fix a row that changed.
- `MERGE` on `row_id`: the right tool for upserts, and not available in the sandbox (no DML).
- Full reload: every `crp load` replaces each table with a load job and `WRITE_TRUNCATE`.

Chosen: the full reload. The sandbox allows load jobs and nothing that changes rows, and the data here is small (thousands to a few hundred thousand rows), so reloading everything is fast and has no state to get wrong. It is idempotent: running it twice gives the same tables, and a change in extraction or matching reaches BigQuery by loading again. A failed load job leaves the old table in place. The cost is that the whole file is sent every time. Once billing is enabled and the table is large, there are two better options. `MERGE` into the payments table from a staging table, keyed on `row_id`, which also lets a later file correct an earlier row. Or partition replacement: load only the months that changed into their partition (`table$202403` with `WRITE_TRUNCATE`), which is a load job and so works with or without DML. Both need a rule for how to find the changed rows, for example by `loaded_at` or by the files fetched since the last load. That rule is not built. Sandbox tables expire after 60 days, so a full reload is also how the data comes back.

Status: PROPOSED, owner to confirm

### 48. No partitioning by default in the sandbox, month partitioning when billing is on

Options considered:
- No partitioning: simplest, and fine for a table this small. A date filter scans the whole table, which is a few megabytes. Clustering (decision 49) still applies.
- Daily partitions: the finest filter, but registers are posted by check run, so many days have no rows, and a few years of five agencies would be over a thousand partitions each holding a few kilobytes. Tiny partitions do not make queries cheaper.
- Monthly partitions on `payment_date`: a few dozen partitions for several years, and the partition filter works for the usual question ("spend in a quarter or a year"). Setting `BQ_PARTITIONING=month` does this.

Chosen: no partitioning by default (`BQ_PARTITIONING=none`), month as an option. The reason is partition expiration. In the sandbox every partition expires after 60 days, and the expiration is counted from the partition's own date, not from the load time. A table partitioned on a date column is partitioned by the value in that column, so a payment from March 2021 goes into the 2021-03 partition, which is already past 60 days and is dropped right after it is created. The registers here run from about 2020 to 2026, so a month-partitioned load in the sandbox would succeed and then lose almost every row. This is from the BigQuery documentation on partitioned tables (https://cloud.google.com/bigquery/docs/managing-partitioned-tables). Not partitioning by `payment_date` avoids it, because the table-level 60 day expiry then applies to the whole table and the rows stay until it expires. Registers are a small dataset and the saving from pruning is a few megabytes, so nothing real is lost.

Switch to month when billing is enabled and the table is large enough that pruning matters (hundreds of megabytes or more, or queries that are billed by bytes scanned). In month mode `crp load` leaves the partition expiration unset (never expires) and prints a warning that this only works with billing on. The sandbox does not honour the unset value.

Two guards are in the code. After every load, `crp load` compares the row count BigQuery reports for each table with the number of rows exported, and exits with an error naming the table and both counts if BigQuery has fewer. Partition expiration is the first thing to check. And switching modes means dropping the table first (`bq rm -t project.dataset.payments`): `crp load` refuses to load over a payments table whose partitioning differs from `BQ_PARTITIONING`, and says so. I did not rely on `WRITE_TRUNCATE` to change the partitioning of an existing table. A load with a different partition setup may be rejected by BigQuery, or may be accepted, and this way the result is the same either way.

Status: PROPOSED, owner to confirm

### 49. Cluster payments by agency_id, then vendor_id

Options considered:
- No clustering: simplest.
- Cluster by `payment_date` only: month partitioning (decision 48) already covers it when it is on, and it is not the column most queries group on.
- Cluster by `agency_id`, `vendor_id`: the two columns most queries filter or group on after the date. Order matters, since BigQuery sorts by the first column, then the second inside it.
- Cluster by `vendor_canonical`: matches the cross-agency question, but it is a long text column, and the id is the cleaner key.

Chosen: `agency_id`, `vendor_id`. The questions this table exists for are "what did this agency pay" and "what did this agency pay this vendor". `agency_id` has few values (five now) and `vendor_id` has many, so putting the small one first means each agency's rows sit together, and inside an agency each vendor's rows do. The top-vendors query across agencies groups on `vendor_canonical` and does not benefit. Clustering does not expire anything, so it is safe in the sandbox (decision 48). On a table this small the saving is probably too small to see in a dry run, so the benefit is not measured. It costs nothing to add, since the load job sets it when it creates the table. `vendors` and `vendor_aliases` are small lookup tables and are neither partitioned nor clustered.

Status: PROPOSED, owner to confirm

### 50. Authenticate with Application Default Credentials

Options considered:
- A service account key file: works anywhere, but it is a long-lived secret that can end up in a repo, a backup or a chat, and the sandbox does not need one.
- A key or token in `.env`: same risk, and the code would have to pass it around.
- Application Default Credentials: `gcloud auth application-default login` once on the machine, and `google-cloud-bigquery` finds the credentials by itself.

Chosen: ADC. No secret is stored in the project, so none can be committed, and the code does not read a credential at all. The project and dataset names go in `.env` (`GCP_PROJECT`, `BQ_DATASET`, `BQ_LOCATION`), and those are not secret. For a scheduled job on a server the right version is a service account attached to the job or workload identity, which ADC also picks up without a code change. The cost is that a person has to log in on the machine that runs `crp load`, and the login expires and has to be repeated. `crp load --dry-run` never creates a client, so it works with no login, which also keeps the tests from needing one.

Status: PROPOSED, owner to confirm
