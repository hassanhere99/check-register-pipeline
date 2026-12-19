# Decisions

Each entry is a choice made in a PR and confirmed by the owner.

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

Chosen: the last one. Real environment variables take precedence over .env. The reader strips an unquoted value's trailing ` # comment` (a `#` with no space before it stays), takes the text inside matching single or double quotes (ignoring anything after the closing quote), and accepts an optional `export ` prefix.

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

## PR 2: text PDF extraction

### 20. Layout profiles from word positions, with the line parser as a fallback

Options considered:
- pdfplumber `extract_tables()`: clean cells when the PDF draws ruling lines, but the real registers are plain text with no ruling lines, so it finds nothing or merges columns.
- Line rules for every file (the first version of this PR: a payment line starts with a date, ends with an amount): easy to debug, but on the 17 real PDFs it read 0 rows and rejected 14,879 lines, because real layouts do not start with a date (Cass County starts with the vendor, Potter with the check number).
- Words with positions (`extract_words()`), a small `Layout` profile per known register family (header signature, how each column starts, which lines are totals), and the old line parser kept as a `generic` fallback.

Chosen: the third. Each page is read as words grouped into lines. A profile locates its columns from the header row of that page (decision 29), so a page whose columns sit a few points to the side still works. Where the header does not line up with the data (the Cass date, check and amount columns drift by up to 20 points between pages), those three fields are read from the end of the line by shape instead: date, then check number, then amount. A line that does not fit its profile becomes a reject with a reason, not a guessed row. The generic fallback is used only when no header matches. It keeps the old rule (a line starts with a date, the amount is the money token) with one change: a line with more than one money token is rejected as "ambiguous amount", because without columns we cannot tell `1,200.00 Rate 4.50` from an amount followed by a rate. The cost is one profile per register family, written when a new family shows up.

### 21. How wrapped vendor names are joined (generic layout only)

Options considered:
- Use the y-gap between lines: tells wraps from new rows without text rules, but needs a gap threshold per layout.
- Treat every line without a date as a wrap: no extra rules, but titles, footers and stray text would be glued onto vendors (`ACME CO POTTER COUNTY CHECK REGISTER September 2020`).
- A line with no date and no money, directly after a row on the same page, is a wrap, up to 2 lines per row, unless it looks like a title, header, footer or contains a date.

Chosen: the third, in the generic layout only. The profile layouts have no wraps: Cass County cuts vendor names at 23 characters (flagged `vendor_truncated`, decision 29) and Potter prints one line per record. Text is appended to the previous row's vendor with one space, and the row records how many lines were joined (`wrap_lines`, 0 to 2) so wrapped rows can be audited. A third and later line after the same row goes to `rows_rejected` as "unattached text after row", because a block like "FUND 101 / GENERAL FUND / OPERATING ACCOUNT" is more likely a heading than a vendor that wraps three times. A title line (`... CHECK REGISTER`, `... REPORT 2020`, a month and year) or a line holding a date ends the chain and is ignored. Header words, "Page x of y", "Run date" and total lines end it too. A rejected row also ends the chain, a line with an amount but no date is a reject, and a wrap that crosses a page break is not joined. The cap of 2 is a guess to revisit on a real generic file. Known gap: a heading that is not a title and does not match the patterns can still be glued on, so check `wrap_lines = 2` rows first when auditing.

### 22. Amounts are Decimal, never float

Options considered:
- float: shortest to write, but 0.1 + 0.2 != 0.3, and sums of thousands of payments drift. PR 3 compares our row sum to the printed total to the cent.
- Integer cents: exact and fast, but every display and every SQL query has to convert, and mistakes are silent.
- Decimal in Python, DECIMAL(18,2) in DuckDB: exact, reads as money, and the schema rejects floats outright.

Chosen: Decimal. The model refuses a float amount or one outside DECIMAL(18,2), and amounts are parsed from the printed text, never through a float. A credit written `(x)`, `x-`, `-x` or `$(x)` is negative. Money forms are in decision 34 and voided checks in decision 35.

### 23. row_id: hash of agency, check number, date, amount and vendor

Options considered:
- Row number or UUID: unique, but a new version of the same register gives every row a new id, so overlapping files would double count.
- Hash of the whole line: stable, but a changed column width or spelling in a re-issued file changes the id.
- sha256 of agency_id, check_number, payment_date (ISO), amount (fixed 2 decimals) and the normalised vendor name, joined with "|". Normalised means upper case, letters and digits only, single spaces, so `Acme Co.` and `ACME CO` give the same id. Page, description and the exact line are left out.

Chosen: the third. The first version left the vendor out and two different vendors paid the same amount on the same date with no check number (two ACH payments, or two wires) collapsed into one row when they came from different files. Year-to-date registers (Dallas County) repeat old rows in each new file, and this key gives those rows the same id, so they are staged once.

Known weakness: two genuine payments with the same agency, check number, date, amount and vendor collide. Cass County does this on purpose (the same vendor, check, date and amount on several fund-split lines, for example five `A-JIMS CO ... 33.27` lines). When the same key shows up again inside one file, the second row gets the key plus its occurrence number ("|2"), so all are kept. The first occurrence has the plain key, so a later YTD file that repeats the same rows in the same order gives the same ids. What it does not cover: the same pair split across two files (the second file looks like a repeat of the first), a register that prints the same row twice by mistake (it is kept as a second payment), and reordered or corrected files where occurrence numbers shift. A vendor spelled differently in two files (a truncated name in one) gives two ids; PR 5 can merge them after vendor standardisation. In the real Cass files 37 payments appear in two monthly files and are staged once.

### 24. Staging tables: `rows_extracted`, `rows_rejected`, `file_extracts`, `row_sources`

Options considered:
- One table per method: no key conflicts, but every consumer has to union them.
- One table with the row_id as key and INSERT OR REPLACE (the first version): a payment two overlapping files both contain is stored once, but `source_sha256` points at the file extracted last, and re-running one file with `--force` deleted the rows of that file, including rows another file also contained. That loses data for good.
- One table keyed by (row_id, extract_method), plus a link table `row_sources(row_id, extract_method, source_sha256)` that lists every file containing a row.

Chosen: the third, in the same DuckDB file as the manifest. Re-running a file deletes only that file's links, then deletes a row only when no link remains, then inserts, in one transaction together with the file's status (decision 25), so a crash leaves the old rows and status in place. A payment already staged by another file is kept as it is and only gets a new link. `rows_extracted.source_sha256` is therefore "a file that contains this row" (the first one that staged it, or the lowest sha256 of the remaining files after a replace) and so are its `page` and `description`; use `row_sources` for the full list. `rows_rejected` has no key (a line can be rejected twice for two reasons in future methods) and keeps the raw line and the reason. `rows_extracted` also has `wrap_lines` (decision 21) and optional `account_number`, `account_name`, `fund`, `department`, `invoice_number` and `flags` (comma-separated: `vendor_truncated`, `misplaced_comma`, `fiduciary_star`). `file_extracts` holds pages, scanned pages, the printed total, the `layout` used, a hash of the normalised text and, for duplicates, `duplicate_of`. The columns were added by additive migrations, and a database from the first version of this PR gets `row_sources` backfilled from `rows_extracted`. The manifest's `files.extract_status` and `files.extract_reason` hold the outcome per file (decision 32).

### 25. Never guess: unparseable lines are rejects, scanned pages are skipped, no silent success

Options considered:
- Drop lines that do not parse: clean output, but the loss is invisible.
- Best-effort fix (swap day and month, infer an amount, take the last money token): more rows, but wrong rows look the same as right ones. The first version did this with the amount and read `ACME SUPPLY 1,200.00 Rate 4.50` as amount 4.50.
- Record the raw line with a reason and move on, and judge the whole file afterwards (decision 32) instead of marking every file done.

Chosen: the third. A date that is not a real calendar date, a dated line with no amount, an amount with no date, a line with several amounts and nothing to tell them apart, and an amount outside DECIMAL(18,2) each give a reject. A page with fewer than 20 characters is counted as scanned and skipped, left for OCR in PR 3. Subtotal lines are skipped on purpose and the printed total is kept per file, strongest kind first (decision 33). The first version marked all 17 real files `done` with 0 rows and 14,879 rejects; a file is now `done` only when the quality gate says so.

### 26. Date forms accepted

Options considered:
- Only numeric dates (MM/DD/YYYY, YYYY-MM-DD): simplest, but some registers print "Jan 5, 2024".
- Any date a library can guess (dateutil): covers everything, and guesses day/month order silently.
- A fixed list of forms, each a regex plus a strptime format: 01/05/2024, 1/5/24, 2024-01-05, 01-05-2024, 5-Jan-2024, Jan 5, 2024, January 5, 2024.

Chosen: the fixed list, used at the start of a line by the generic layout and in the date column by profiles. Numeric dates are read month first (US registers). A month-name date spans several tokens, so the rest of the line is cut after the matched text, not after one token. A line that matches a form but is not a real date ("Feb 30, 2024") is a reject with the reason. Month-first order for 01-05-2024 is an assumption: a register that prints day first would parse wrongly when the day is 12 or less, and nothing flags it.

### 27. Check and payment ids (generic layout)

Options considered:
- Digits only, 4 or more: misses ACH and wire ids and short check numbers.
- Any first token after the date: takes the vendor's first word as an id when there is no id column.
- 3+ digits, or 1-4 letters then an optional dash and 3+ digits (10234, ACH12345, EFT-0042, WT1001), only if at least one more token sits between it and the amount. The id is stored as a string exactly as printed.

Chosen: the third, in the generic layout. Profiles read the check number from its own column (Cass County: 3 or more digits, optional `V` for a voided check, decision 35). "3M COMPANY" is not an id (it does not fit the pattern), and a line with only one token between date and amount treats it as the vendor. If that vendor is only digits ("01/05/2024 10234 $5.00"), the row goes to `rows_rejected` with the reason "vendor looks like an id, no vendor name" instead of being staged, since a number is not a payee. Remaining ambiguity: a vendor whose first word is 3+ digits or letters-plus-digits, on a register with no id column ("123 MAIN ST PROPERTIES", "A100 SERVICES"), is read as check number plus vendor. The row is still staged, but `check_number` is wrong and so is its `row_id` input. It shows up as a check number that is unique per row where the rest of the file has blanks.

### 28. CONTACT_EMAIL is required by crawl only (amends decision 11)

Options considered:
- Keep one `get_settings()` that always demands it: extract and later stages would fail for a reason that has nothing to do with them.
- Move the check into the crawl command: a second place that reads settings.
- A `require_email` argument on `get_settings()`, true by default, which extract sets to false.

Chosen: the argument. Decision 11 (refuse to run without CONTACT_EMAIL) still holds for crawl, which behaves as before; the email is only needed where it goes into a User-Agent, so extract and later stages work without a `.env`.

### 29. Layout profiles, detected per file from the header row

Options considered:
- Choose the layout by agency or file name: simple, but the Cass file named `05.2026 Raw Check Register.pdf` is really a Claims List, and an agency can change its software.
- Try every layout and keep the one with the most rows: needs no signatures, but a wrong layout that reads many wrong rows wins.
- A signature per layout: the set of header words that must all be on one line. The first page (of the first 5) with a matching header decides the layout of the whole file; an optional `layout` column in sources.csv forces one; no match means `generic`.

Chosen: the third. Profiles: `cass_claims_list` (header `VENDOR NAME PP ACCOUNT # ACCOUNT NAME ITEM/REASON DATE CHECK AMOUNT`: vendor, account number and name, description, date, check, amount; vendor cut at 23 characters by the source and flagged `vendor_truncated` when it is 23 long), `cass_raw_register` (header with `PO NO`, decision 30) and `potter_check_register` (`Wire/Check # | Date | Vendor | Amount | Description | Fund | Department | Invoice #`; a trailing `*` on the amount is the flag `fiduciary_star`; the `Total - Wire / Check #` lines and the fund summary page are skipped). Column positions come from the header row of each page, with offsets measured on the real files. Cass pages that start with continuation lines and no header row (a fund spilling over) reuse the previous page's columns. A Cass description that fills its column runs into the date (`TECHNOLOG04/14/2026`) and is split again. Unicode hyphens (U+2010, U+2011) are turned into `-` everywhere. A fund-split line (same vendor, check and date, another account) is its own row, as the register prints it. Limit: the offsets were measured on 17 files of two agencies; a new software version may need new ones, and the sum check (decision 32) will say so.

### 30. Cass County: the Claims List is the payment record, the Raw register is skipped (owner decision)

Options considered:
- Extract both: the Raw register has PO numbers and batch codes, but it prints the check id on a separate line after a group total (`CHK#`), so one payment is spread over several lines and the check id has to be joined back on.
- Extract only the Raw register: it is the harder layout to read, and the owner treats the Claims List as the record of payments.
- Extract the Claims List only. The Raw register is recognised by its header and the file gets status `skipped` with the reason "cass raw register: payments come from the Claims List (decision 30)". No row of it is parsed.

Chosen: the third, on the owner's decision. The Claims List has one line per payment line with the check number, date and amount on it, and a printed grand total that the rows add up to the cent. Cost: PO numbers and batch codes are not captured. The Raw register can get its own profile later if they are needed.

### 31. Identical files are detected by a hash of their text

Options considered:
- Compare file hashes: already done by the crawler, and useless here. The two `05.2026` Cass files differ in bytes but print the same text.
- Compare row sets after extraction: finds duplicates, but only after both files were staged.
- A sha256 of the normalised extracted text per file (words in reading order, lower case, spaces collapsed, hyphen look-alikes unified). When another extracted file (status done, suspect or partial) has the same hash, this file gets status `duplicate`, `duplicate_of` is the other file's sha256, and no rows are staged.

Chosen: the third. The first file processed stays the original, and a `duplicate` is never the original of anything, so `--force` on both files gives the same result. In the real data the claims-list file `05.2026 Check Claims List by Fund.pdf` came out as the duplicate of `05.2026 Raw Check Register.pdf`, because that one was fetched first; which one is called the duplicate does not matter. Two files that print the same payments with different text (a re-run with a new time stamp) are not caught here, they are caught by the row_id (decision 23).

### 32. File quality gate and statuses

Options considered:
- `done` whenever the PDF opened (the first version): 17 files with 0 rows were `done`.
- Fail the file on any reject: too strict, real registers have stray lines.
- `done` only if there are rows, at most 10% of lines were rejected, and the rows add up to the printed total within 0.01 when the register prints one. Otherwise `suspect` with the reason stored, and rows are still staged.

Chosen: the third. Statuses (in `files.extract_status`, reason in `files.extract_reason`): `done`; `suspect` ("total mismatch: rows 1,234.00 vs printed 1,300.00", "reject ratio 20.0% (2 of 10 lines)", "void total mismatch ..."); `failed` (no rows, or an error such as a corrupt PDF or a database error, with the message); `partial` (pages with no text layer, for OCR in PR 3, takes precedence over suspect and the reason lists both); `skipped` (decision 30); `duplicate` (decision 31). The reject ratio does not count voided checks (decision 35). A file with no printed total can only be checked by the ratio. A wrong printed total gives a false `suspect`, which costs a look and no data. Each file is processed in its own try/except and its rows, links and status commit in one transaction, so one failure (including a database error such as an overflowing amount) marks that file `failed` and the run goes on. `--retry-failed` redoes only `failed` and `suspect` files (decision 36).

### 33. Which printed total counts

Options considered:
- The last line that looks like a total (the first version): a later plain `Total 5.00` replaced a real Grand Total.
- The largest amount: wrong for registers that print a subtotal bigger than a late correction.
- Ranked lines. 3: `Grand Total`, `GRAND TOTAL AMOUNT`. 2: `TOTAL CHECK AMOUNT` (generic only), `TOTAL FOR CHECKS ...`. 1: a plain `Total x`. 0: subtotals, skipped. A line replaces the stored total only if its rank is equal or higher.

Chosen: the third. Cass per-fund `TOTAL CHECKS WRITTEN / TOTAL VOID CHECKS / TOTAL CHECK AMOUNT` blocks are subtotals; only the final `GRAND TOTAL AMOUNT` counts. Potter prints `TOTAL FOR CHECKS ... $2,695,664.72` on the summary page and `Grand Total $2,695,664.72` on the last page, and the `Total Payroll TransferS` line before it is a subtotal. Plain totals still count as rank 1 for the generic layout, so a generic file whose only total is a subtotal can be `suspect` wrongly.

### 34. Money forms, including misplaced commas

Options considered:
- Regular grouping only (`1,036,491.92`): the first version. It rejected `GRAND TOTAL AMOUNT 1036,491.92` and `1339,861.02`, which the Cass report really prints for totals of a million or more, and gave `$(1,200.00)` the wrong reason.
- Strip every comma and parse: accepts the misplaced form, but also `1,23.45`, which is not money.
- Digits, then optional groups of a comma and exactly 3 digits (so `1036,491.92` fits, `1,23.45` does not), with `$`, parentheses and a leading or trailing `-` around it. An irregular comma gives the warning `misplaced_comma` (kept in `flags` for rows).

Chosen: the third. A value of 10^16 or more cannot be stored in DECIMAL(18,2); it is rejected in the parser with "amount out of range for DECIMAL(18,2)" and the model refuses it too, so a single bad line cannot raise a database error and abort a run. A comma at a wrong place still means we trust the digits as printed: `1036,491.92` is read as 1,036,491.92, and the printed total matching the row sum confirms it on the real files.

### 35. Void handling

Options considered:
- Stage voided checks as negative rows: the sum of rows then is written minus 2 x voided, and the register's own net total no longer matches.
- Stage them as ordinary positive rows: they are not payments, and the net total would not match either.
- Leave them out of `rows_extracted`, keep each in `rows_rejected` with the reason "voided check (V suffix)", and check their sum against the printed voided total.

Chosen: the third. In the Cass Claims List a voided check keeps its line, with a `V` after the check number (`164369V`). `TOTAL CHECKS WRITTEN` counts it and `TOTAL CHECKS VOIDED` takes it out again, and `GRAND TOTAL AMOUNT` is written minus voided, which equals the sum of the non-void lines to the cent on all 8 real files (this was the shortfall of 1.2 to 6% in the July and August files: the first version did not know the `V`). The gate (decision 32) checks both sums: rows against the grand total, and void lines against `TOTAL CHECKS VOIDED`. Void lines are not counted in the reject ratio. Credits and returns (`11.69-`, `RET'D A PLANNER`) are real negative payments and stay rows. A register that prints a void as a negative line (generic layout) keeps it as a negative row, as in the first version.

### 36. `--force` and `--retry-failed`

Options considered:
- Only `--force`: after fixing one failed PDF or a parser, the only way to redo it is to redo every file.
- `--retry-failed` as a per-URL flag: precise, but needs the URL typed in.
- `--force` redoes every file, `--retry-failed` redoes only files whose status is `failed` or `suspect`, and giving both is an error.

Chosen: the third. `done`, `partial`, `skipped` and `duplicate` files are left alone by `--retry-failed`. A file redone with either flag swaps its own rows and links only (decision 24), so redoing one file never removes a payment that another file also contains. `--agency` combines with both.

## PR 3: OCR, LLM extraction, validation

### 37. OCR text goes through the layout profiles, from tesseract word boxes at 300 dpi

Options considered:
- Tesseract's plain text (`image_to_string`) into the generic line parser (the first version of this PR): it works on a clean synthetic scan, but gave 0 rows on the real Potter and Cass pages, where the columns are far apart and the generic parser needs a date at the start of a line and exactly one amount.
- A second set of OCR-specific rules: two parsers to keep in step, and a difference between the methods would be a difference in rules.
- Tesseract's word boxes (`image_to_data`, `--psm 6`, words with confidence 0 or more, positions converted from pixels to points) grouped into the same `Line` objects pdfplumber gives, then the text method's own code: header detection, layout profile, column split, money and date rules (decisions 20, 29, 34).

Chosen: the third, rendered at 300 dpi (`--dpi` changes it). Words are grouped by the line numbers tesseract assigns (so a crooked scan still gives whole lines), and groups on the same row (within 2.5 points, not overlapping) are joined. The page is read whole-file (every page), not only scanned pages, so the two methods can be compared; `crp extract --method ocr` takes the files whose text status is `partial`, `suspect` or `failed` (never `skipped` or `duplicate`), and `--force` takes all of them. Status goes in `files.ocr_status` / `ocr_reason`, decided by the same gate as text (decision 32). Seconds per page are kept in `ocr_pages`. On the real files (read-only copy): the Potter register, 28 pages, 926 rows, 925 agree with the text method on (check number, date, amount), 2.3 s per page, status `done`; the Cass Claims List of 08.2026, 32 pages, 631 rows, 629 agree (OCR read 77.45 as 717.45 twice), 1.7 s per page, `suspect` because the sum is off, which is the gate doing its job. These are rendered vector pages, not true scans, so a real scan (skew, noise, stamps) will be worse. `pdf2image` and `pytesseract` are the optional `ocr` extra and are imported only when OCR runs.

### 38. The LLM provider is chosen in `.env` (anthropic, ollama or openai); the Anthropic SDK is an optional extra

Options considered:
- Anthropic only, with the SDK a required dependency (the first version): ties the project to one paid vendor, and a free local model cannot be tried.
- Anything through one OpenAI-style endpoint: Ollama and many servers speak it, but Anthropic does not, and forced tool calls differ.
- A small provider interface (`complete(system, page, schema)` returning parsed JSON, token counts and a truncated flag) with three implementations: Ollama's native `/api/chat` with the JSON schema as `format`, the OpenAI chat API with a `json_schema` response format, and Anthropic's Messages API with a forced tool call. Everything else (prompting, validation, retries, staging) is shared.

Chosen: the third. `LLM_PROVIDER` is `anthropic`, `ollama` or `openai` (default `ollama`), `LLM_MODEL` is required only when running `--method llm`, `LLM_BASE_URL` has defaults for Ollama and OpenAI, the key comes from `LLM_API_KEY` or the provider's own `ANTHROPIC_API_KEY` / `OPENAI_API_KEY`, and `LLM_VISION` says whether the model can read images (default true for anthropic and openai, false for ollama). Ollama and OpenAI use `httpx`, already a dependency; `anthropic` is the optional `anthropic` extra, imported only by that provider, with an error naming the extra when it is missing. Each provider maps 429, 5xx, timeouts and dropped connections to one `RetryableError` (a numeric `Retry-After` is kept, up to 60 seconds, as in decision 14); anything else (a bad key or model) is not retried. The shared layer tries each call 3 times. No real model was called while writing this PR: the providers are tested against recorded request and response shapes.

### 39. What the model is given, what it must return, and what we check

Options considered:
- Send the whole page, trust the reply (the first version asked for a page total too): a model can invent a row, copy a wrong number, or write a total that makes the sum check pass.
- Send images always: costs more, and small local models cannot read them.
- Send the page as text lines, an image only when the page has no text and the model can read images; ask for rows only; check every row ourselves.

Chosen: the third. A page with a text layer is sent as the text method's own word-position lines (hyphens normalised), at most 30 lines per call, so a long page is several calls. A page with no text layer is sent as a 150 dpi PNG if the model can read images; otherwise no call is made and the page is recorded as unread ("model cannot read images"). The answer is a JSON schema of rows with `date`, `check_number`, `vendor_name`, `amount` (a string, never a float) and `void`; there is no description field, which saves output tokens. Each row goes through the same pydantic model as the other methods; a row that fails is kept in `rows_rejected` with its raw JSON. A row marked void is a reject with the text method's reason and is counted in the void lines and void total like decision 35. On a text page a row is also kept only if its check number, its amount (with sign) and its date are all printed on one source line (dates are compared after normalising), and one line can ground only one row; otherwise it is rejected as "not found on page". Image pages have no text to check against, so their rows carry the flag `image_page`. A reply cut off by the token limit is split in half and tried once more; if a half is cut off again the page counts as unread. A non-retryable error stops the file but keeps the rows and calls already made; three pages in a row lost to retryable errors do the same (the service is down). The printed total is never taken from the model: it is the text method's total for the same file when there is one, else read from the page lines with decision 33's ranking.

### 40. LLM and OCR are a fallback and an evaluation sample, not the main path

Options considered:
- Run the model on every file by default: slow and paid, for files the text method already reads exactly.
- Run it only on files nobody doubts: tells us nothing about how good it is.
- Run it on demand: `--only-suspect` (files whose text status is `partial`, `suspect` or `failed`), `--pages 1-3,7` (only those pages of each file), `--limit-pages N` (a hard cap on pages read in the whole run: the run stops cleanly and the files it touched end `partial`).

Chosen: the third. The gate (decision 32) still decides the status, in `files.llm_status` / `llm_reason`: a file whose pages were not all read is `partial` with the reason ("sampled 3 of 28 pages", "2 pages unread: model cannot read images"), because its rows cannot be compared with a printed total; a file read fully is judged like a text file. Rows are staged under `extract_method = 'llm'` next to the text rows, with the same `row_id` for the same payment, so PR 4 can compare methods. Every call is recorded in `llm_calls` (run id, provider, model, page, chunk, tokens, latency, truncated, error) in the same transaction as the rows and kept when a file is redone. Slow local models on a CPU can take minutes per page, so `--pages` and `--limit-pages` are the way to sample one.

### 41. Token prices are optional and never built in

Options considered:
- A price table in the code: out of date as soon as a provider changes a price, and wrong for local models.
- Always require prices: blocks the free path.
- `LLM_PRICE_IN_PER_MTOK` and `LLM_PRICE_OUT_PER_MTOK` in `.env`, dollars per million tokens, both optional.

Chosen: the third. A cost is computed per call (and in the run summary) only when both prices are set and the provider reported tokens; otherwise `llm_calls.cost_usd` is NULL and the summary prints tokens only. A negative or non-numeric price stops the run with the variable's name.

### 42. `validate` only flags: row checks and check order

Options considered:
- Also compare the sum of a file with its printed total, and flag repeated payment keys (the first version).
- Fix or delete what it flags: loses the evidence.
- Two checks, written to `validation_results` and never touching a row. Row checks per staged payment: amount not zero unless void (matched as the word "void", so `AVOIDANCE` is not a void), date between 2000-01-01 and today, check number shaped like an id, vendor present. File check: check order, the share of numeric check numbers that go down must be at most 20%, from the order in `row_sources` (page, seq), skipped for a file whose links have no seq.

Chosen: the third. The sum against the printed total is decision 32's check, already in `files.extract_status` for every method (verified on main: the gate, with the total ranking of decision 33, is the only place that compares them, and a second copy would drift). The duplicate-key check is dropped: on the real text rows 425 keys repeat (1,063 extra rows, e.g. the same check, date, amount and vendor on several lines), and they are separate lines of the register that add up to its printed total (decision 23), so the check flagged real data and taught nothing. Results are replaced per method on each run: `crp validate [--method m]`.

### 43. `row_sources` carries page and seq; there is no `file_rows`

Options considered:
- A new `file_rows` table and `rows_extracted.seq` (the first version): a second copy of the links that `row_sources` (decision 24) already holds, and a `seq` on a row that several files share is only true for one of them.
- Order from `rows_extracted.page` alone: no order inside a page.
- Add `page` and `seq` (the index of the row in that file's output, from 0) to `row_sources`, which is already one row per file and payment.

Chosen: the third. A payment found in two files has a page and a position in each. Links made before this PR get their page and a NULL seq (order unknown), and validation skips order for such a file. The migrations are `ALTER ... IF NOT EXISTS`, so a database from PR 2 opens as it is. `file_extracts.pages_extracted` says how many pages a method read; `ocr_pages`, `llm_calls` and `validation_results` are the three new tables.

## PR 4: evaluation

### 44. Scope: gold pages, processed by the method, latest run of each file

Options considered:
- Compare every extracted row with the gold rows: a method that read 600 pages would score a precision of 3% when 17 pages are labelled.
- Compare per file: a labelled file has unlabelled pages.
- Compare only the (file, page) pairs in `gold_rows.csv` that a method actually processed, resolved per method.

Chosen: the third. A page is labelled completely or not at all, so every extracted row on a gold page is matched or a real extra. Rows are read from `row_sources` (decision 43) joined to `rows_extracted` on row id and method, with that link's own page and `seq`, so a payment repeated in two files is found in each. Links with no page (made before PR 3) are skipped and counted in the output. What "processed" means: text records files, not pages, so every page of a processed file counts, except that in a `partial` text file a page with no rows is reported as unread (left for OCR), not as missed; `ocr` is the pages in `ocr_pages`; `llm` is the pages present in `llm_calls` for the latest `run_id` of each file, because an earlier run's rows were replaced and its pages no longer have rows. Gold pages in a file the method never ran on are listed, not scored. The table shows `gold_pages` and `pages` side by side.

### 45. Matching: two steps, vendor-ordered exact, a stricter fallback, strict recall

Options considered:
- Exact match on (date, check number, amount) only: one misread digit becomes one missing and one extra row, and nothing says which field was wrong.
- Optimal assignment over a similarity score: finds the best global pairing, needs a scipy-sized dependency and is harder to explain.
- Greedy and one to one in two steps.

Chosen: the third. Step 1: same date, check number and amount; candidate pairs are taken most similar vendor first, so two identical keys with different vendors (Cass fund splits, Potter detail lines) cannot swap vendors. Step 2, for what is left: the date or the amount must agree and the check number must agree (when printed) or the vendor similarity (rapidfuzz ratio on whitespace and case normalised names) must be at least 80. Date plus amount alone no longer pairs two rows: on a register where several payments share a date and an amount, that pairing makes an unrelated row look like a misread one. Best pairs first (more agreeing fields, then similarity). The table reports recall (a row was found), strict recall (a row was found with all four fields right), precision, per-field accuracy, and the counts of missing and extra rows. Pairs made in step 2 are counted (`fallback_matched`). The 80 threshold is still a guess; every pair is in the mismatch CSV to check by eye.

### 46. Amounts must be exactly equal

Options considered:
- A tolerance (a cent or 0.1%): hides the small errors worth finding, such as one wrong digit.
- Compare as float: never.
- Decimal equality, no tolerance.

Chosen: the third. Gold amounts are typed with at most 2 decimals and extracted amounts are `DECIMAL(18,2)`. The gold loader rejects `$`, commas, parentheses, a trailing minus, NaN and Infinity with the line number and what to write instead. Check numbers are compared as strings, so `00123` and `123` differ; the mismatch is labelled `check_number_leading_zero_only` and tallied apart, because spreadsheets drop leading zeros and the gold file is the likelier culprit. Dates are compared as dates and must be written `YYYY-MM-DD`.

### 47. Cost: `cost_usd` or tokens times price, seconds for local models, latest run, chunks summed

Options considered:
- Convert everything to dollars: OCR and local models cost electricity and time, not API money, and an invented hourly rate looks precise and is not.
- Report only the LLM cost: leaves the comparison blank.
- Each method in its own unit, labelled in `cost_unit`.

Chosen: the third. LLM, per page: the sum over every chunk (call) of the latest run of that file (a `--force` re-run does not double a page). A call's dollars are its `cost_usd` when set, else `input_tokens` and `output_tokens` times the `.env` prices (decision 41) when both tokens and both prices exist. If every call has a dollar figure the cell is USD per page; if any call has none (local models, NULL tokens after an error, no prices) the cell is latency seconds per page and a separate column gives tokens per page, instead of "price not set". The provider and model of the latest run are shown. A separate line, "LLM spend on gold pages", totals every call of every run, errors included, because that is what was paid. OCR is `ocr_seconds` per page. Text is "~0, compute only". Costs are measured on gold pages, a sample of the layout.

### 48. The tiered estimate is file-level, from the quality gate

Options considered:
- Page-level: a page "fails" if a row check failed (the first version). The pipeline cannot route a page: the gate (decision 32) decides per file, and the LLM runner takes files.
- Run the router for real and score it: another mode to build, and the gold set is too small to tell it from an estimate.
- Estimate from existing results with the gate's own rule: files whose `extract_status` is `partial`, `suspect` or `failed` go to the LLM, the rest stay text.

Chosen: the third. The routed share is counted over the whole corpus from `file_extracts.pages` joined to the file status (skipped and duplicate files are not part of it), so it needs no gold. Cost per page = routed share of pages times the LLM cost per page (dollars or seconds, as in decision 47). Accuracy uses the gold pages only: text rows for gold pages of files the gate passes, llm rows for gold pages of routed files; routed gold pages with no llm run are listed and not scored. The estimate cannot see silent errors in files with status `done`; those are exactly what the gold pages are for, so its recall is read next to the text row's, and the output says so.

### 49. Gold size and strategy: about 17 pages, 400 to 600 rows, chosen from a plan

Options considered:
- Label whole registers (thousands of rows): a better estimate, days of typing by one person, with typing errors of its own.
- About 50 rows chosen by hand (the first version).
- About 17 pages chosen to cover the hard cases of both layouts and several months, with a draft helper (decision 53) doing the first pass.

Chosen: the third, listed in `data/gold/pages_plan.csv` with the reason for each page (picked from the real files and checked with `pdftotext`: Potter fund splits, a check across a page break, the last page with rows, the wire section, the letter-spaced vendor; Cass pages from six months, void-heavy pages, repeated identical lines, vendors cut at 23 characters, amounts of 1,000 or more, the last page with rows). Fifty rows was too few: on one or two pages a result such as 96% is consistent with a true value anywhere from about 86% to 99%, every Cass page shares one layout so the rows are not independent, and a method that fails on a layout feature (voids, fund splits) could simply not be on the sampled pages. 400 to 600 rows from 17 pages still does not give the error rate of the dataset: hard pages are over-represented on purpose, there are two agencies, and rows on one page are correlated. Read the table as "this method fails on these kinds of pages". A random sample per agency, kept apart from the hard-case set, would be needed for a number worth quoting. A page of totals only (the Cass TOTAL block, Potter's last page) has no payment rows and cannot be a gold page.

### 50. Void convention in gold: the printed amount, positive, `void` in notes

Options considered:
- Negative amounts for voids (the first version): the register prints them positive, with a `V` after the check number, so the gold file would not match the PDF.
- Leave voids out of gold: then a page is not completely labelled, and extra rows cannot be told from voids.
- Copy the amount as printed and put `void` in notes.

Chosen: the third. Void lines are not payments (decision 35: they are in `rows_rejected` with a void reason), so gold void rows are left out of recall and precision, but they still make the page a labelled page, and are scored apart: `gold_voids` against the void lines the method set aside on those pages (`found_voids`), as counts. The draft helper marks a check with a `V` suffix `void`.

### 51. Truncated vendors are compared with the start of the gold name

Options considered:
- Compare full strings: every Cass vendor longer than 23 characters is a mismatch, which measures the register, not the extractor.
- Ask the gold typist to cut names at 23 characters: error-prone, and hides what the PDF shows.
- Copy the vendor as printed; when the extracted row has the `vendor_truncated` flag, compare it with the first `len(found)` characters of the gold name.

Chosen: the third. Cass cuts the vendor in the PDF itself (`AMERICAN FIRE PROTECTIO`), so for Cass the printed and extracted names agree anyway; the rule protects the case where the extractor flags a cut and gold holds the longer name. A row without the flag is still compared in full. Whitespace and case stay the only normalisation.

### 52. Duplicate and skipped files

Options considered:
- Score every gold page against its own file's rows: a duplicate file has no rows (decision 31), so every page would be missed.
- Refuse gold in such files.
- A duplicate is read through the file it duplicates (`file_extracts.duplicate_of`); a `skipped` file is reported as "not scored".

Chosen: the third, with a warning for each gold page in a skipped or duplicate file, and for a page past the end of the file. The Cass Raw registers are `skipped` on purpose and have no extraction to compare. In the real data the 05.2026 Claims List is a duplicate of a file that sits under a URL called "Raw Check Register" but has the Claims layout; label the canonical file.

### 53. The gold draft comes from raw `pdftotext`, never from our parser; UNVERIFIED rows are refused

Options considered:
- Pre-fill gold from the extractor's output: fast, and a gold set that measures whether the extractor agrees with itself.
- No help: 400 to 600 rows typed by hand with typos.
- A draft from raw `pdftotext -layout` with a small regex of its own (a date, a check-like number next to it, the last money amount, the first text column as vendor), every row marked `UNVERIFIED`, every payment-looking line that does not fit written with blank fields and `UNVERIFIED unparsed:<line>`.

Chosen: the third. `crp.gold` and `crp.evaluate` do not import `crp.extract` (a test checks it), and `crp eval` and `crp gold check` refuse a gold file with an `UNVERIFIED` row, so the draft cannot become gold unread. The draft still reads the PDF's text layer, like the text method, so a text-layer fault (a missing glyph) would be copied into both; scanned pages have no draft. `crp gold check` prints per page the row count and the sum, and, where the page prints "Total - Wire / Check # N (k detail records) X" (Potter), whether the gold rows of each check add up; a check that continues on another page is reported as spanning pages and not compared.

### 54. Letter-spaced single letters are one word

Options considered:
- Leave `T C S D U` as extracted: the real Potter register prints it so, and gold typed as `TCSDU` would mismatch (17 rows).
- A text rule (a regex that removes single spaces between capitals): merges `A B C SUPPLY` and `J K SMITH`.
- A position rule on the words of a line: a run of at least 4 one-letter words, the same font size, each gap at most 0.3 em and all gaps equal within 0.1 em, becomes one word.

Chosen: the third, in `page_lines`. In the real file the gaps inside `T C S D U` are 1.8 points at 8 point type, the width of an ordinary space in that font, and every space in the PDF is a no-break space, so no gap rule can tell the run from words by width alone: the run length and evenness are what separate it. Three or fewer letters (`J K SMITH`, `A B C SUPPLY`) are never joined, and neither are digits or runs with a wide or uneven gap. A real register with four or more evenly spaced single-letter words would be joined wrongly; no such line is in the real data. Only the vendor, and so the `row_id` (decision 23), of the 17 TCSDU rows of the Potter file change (5 on page 3, 12 on page 4); row counts, rejects, statuses and every file total stay the same. The OCR method has its own word assembly and is not changed.

## PR 5: finalize, standardize, match

### 55. One method per file from the gate statuses, one row per distinct payment, verified needs a printed total

Options considered:
- Always use one method (say the LLM): simple, but pays for the model on every page, including clean text PDFs the free method reads perfectly.
- Merge rows from all methods (union, or vote per row): can recover a row one method missed, but mixes error types, and a payment two methods read slightly differently becomes two rows. Hard to audit.
- Recompute each method's sum against the printed total in `finalize` (the first version): a second copy of the quality gate (decision 32) that can disagree with it.
- Pick one method per file from the statuses the gate already wrote (`files.extract_status`, `ocr_status`, `llm_status`), and take the printed total from `file_extracts.printed_total`.

Chosen: the fourth. For each file the first of text, ocr, llm whose status is `done` is used. If none is `done`, the best of the rest, `suspect` before `partial` and in the same order. `failed`, `skipped`, `duplicate` and empty statuses contribute nothing. The rows of the chosen (file, method) are the distinct rows linked to it in `row_sources`, so `rows_final` has one row per distinct payment (primary key `row_id` and `extract_method`), not one per file. A year-to-date register repeats earlier payments: the 37 payments printed in two Cass files appear once, with `n_sources` 2, and the file totals therefore add up to more than `rows_final` (11,582,367.66 against 11,565,710.80, the 16,656.86 difference is those 37). Which files hold a row stays in `row_sources`, nothing is copied per file; `first_source_sha256` is only the smallest hash, for a quick look. `final_status` is `verified` only when the file's status is `done` and the register printed a total: the gate returns `done` when there is no printed total (the total check is skipped), and that is not a check passed. A row linked from several files takes the best status among them. `rows_final` and the three vendor tables are dropped and created again in one transaction on every run; a failure leaves the old tables. Weak spots: a method can match the total with two errors that cancel out, a `done` file with no rows still blocks the later methods, and `first_source_sha256` is not the earliest file.

### 56. Name normalisation: a cut name is left alone, NA is a suffix, suffixes only come off the end

Options considered:
- No normalisation, match on the raw text: nothing is lost, but "ACME PAVING LLC" and "ACME PAVING, L.L.C." never meet.
- Heavy normalisation (stemming, stop words, phonetic codes): merges more, but also merges different companies, and each rule is harder to defend.
- A short fixed recipe in one file (`standardize.py`): uppercase, delete periods and apostrophes ("L.L.C." becomes "LLC", "O'BRIEN" "OBRIEN"), other punctuation to spaces, "&" to AND, expand SVCS, SVC, ASSOC, MGMT, DEPT, INTL, then drop legal suffixes from the end.
- The same recipe, except that a name the register cut (flag `vendor_truncated`, Cass cuts at 23 characters) only gets the case and punctuation steps.

Chosen: the fourth. The cut names showed real damage: "TEXAS ASSOCIATION OF CO" lost its last word, because CO at the end looked like the suffix (it is the start of COUNTIES), and "TEXAS DEPT OF STATE HEA" grew to 29 characters when DEPT was expanded, so it was no longer a prefix of the full name. `NA` (bank suffix, "WELLS FARGO BANK, N.A." and "TEXANA BANK NA") is added to the suffixes. Suffixes are removed only from the end, repeatedly ("ACME CO INC" becomes "ACME"), because a suffix word in the middle is part of the name: "CO OP SUPPLY" is not "OP SUPPLY". A name that is only a suffix keeps it. `vendor_name_raw` is never changed. Known costs: "ACME INC" and "ACME LLC" become one name, and two unrelated companies that differ only by suffix merge; "PC" or "NA" at the end can be a real word. In the real data normalisation joins 6 pairs of spellings before any scoring (PITNEY BOWES / INC, TEXANA BANK / NA, LIFENET / INC, two Potter SALARIES spellings, and WORKERS` / WORKERS' COMPENSATION INSURANCE).

### 57. Thresholds are config: MERGE_AT 92 and REVIEW_AT 80, to be read from the data

Options considered:
- Hard-code 90 or 95 because it looks right: quick, and a number nobody can explain.
- Tune on a labelled set of vendor pairs: the right method, but there is none yet.
- Two thresholds in config (`MERGE_AT`, `REVIEW_AT`), and a table of the pairs between them that a person reads.

Chosen: the third. A score of at least `MERGE_AT` merges, a score in `[REVIEW_AT, MERGE_AT)` goes to `vendor_review_pairs` with the reason "similar name", lower scores are ignored. The defaults are starting points. On the real data (633 names after normalisation) two pairs score above 92 and merge: RIVER VALLEY TRACTOR with RIVER VALLEY TRACTOR TE (93.0) and SNYDER JUDITH with SNYDER JUDITH F (92.9). The review band holds 8 pairs and mixes both kinds: GARNER KIM / GARNER KIM J (90.9) is probably one person and sits below the merge line, FINNEY COUNTY and GREENE COUNTY SHERIFFS DEPARTMENT (87.9) and SCOTT / STORER EQUIPMENT COMPANY (82.6) are different payees. Short names are sensitive: one character in a 10 character name costs about 10 points. So neither threshold can be moved to separate the two kinds; a person reads the table. The values are read from `.env`, and `crp match` prints the ones it used.

### 58. Blocking: three keys, stop words, and a digit guard

Options considered:
- Compare every pair: exact, but quadratic in the number of names.
- One key, the first 4 characters of the name with its words sorted (the first version): misses "SNYDER JUDITH" against "SNYDER JUDITH F" (92.9), because the sorted words start with F in one and JUDITH in the other.
- Several keys, a pair is scored when it shares any one, and pairs are counted once: the sorted-words key, the first 4 characters of the first sorted word of 3+ letters that is not a stop word (AND, OF, THE, CITY, COUNTY, TEXAS, CO, INC, LLC, DEPARTMENT, DEPT), and the same for the first word as printed.
- Always compare names that differ only in a number: "CONSTABLE PRECINCT 1" and "CONSTABLE PRECINCT 2" score 95 and "MUD 1" and "MUD 2" 80.

Chosen: the third, plus a guard against the fourth. Names whose words with digits differ are never merged and never listed for review; a number is part of the identity. The third key (first word as printed) goes beyond the first-sorted-word rule: "JONES T THERESA" and "JONES T THERESA GALINDO" sort GALINDO first, so only the printed order brings them together (they score 78.9, below the review band, so they are compared and left apart). In the real data this gives 1,103 pairs scored, the largest block has 30 names, and the digit guard never fires. Blocking can only lose matches, never create wrong ones. What it still misses: a typo in the first letters of the first word ("AMARICAN PAVING", a test shows it), a word added in front that is not a stop word. `crp match` prints blocks with two or more names, the largest one and the pairs scored, and warns above 500 names in one block.

### 59. Union-find, and the risk of chaining

Options considered:
- Merge each name into its best match only: depends on the order pairs are seen.
- Hierarchical clustering with a distance cut: needs a distance matrix and has the same chaining problem under another name.
- Union-find over every pair at or above `MERGE_AT`: every connected group becomes one vendor, no order effects.

Chosen: the third. The risk is chaining: A matches B, B matches C, so A and C merge although they score below the threshold on their own; a test builds such a chain. The mitigation is reading the vendors with the most aliases (`vendors.n_aliases`) and raising `MERGE_AT`. A "similar name" review pair whose names ended up merged through a third is dropped, there is nothing left to decide. A "truncation prefix" pair (decision 64) is kept in review even then, because a merge through a third name still went against the rule.

### 60. Matching stays inside one agency by default

Options considered:
- Match across all agencies: finds the same vendor in several places.
- Match inside each agency only: safe, but the same company in two agencies stays two vendors.
- A flag, `crp match --scope agency|global`, default `agency`.

Chosen: the flag, default `agency`. The same name in two places is not evidence of the same company: SMITH CONSTRUCTION in a Texas county and a Missouri school district are likely two businesses, and a wrong merge quietly puts one company's payments on another's name. A test checks that two agencies with the same name stay apart by default and merge with `--scope global`. In global scope `vendors.agency_id` and `vendor_aliases.agency_id` are null and the review pairs have no agency. Going global safely would need something besides the name (a state, an address, a tax id), which a check register does not have.

### 61. vendor_id is persisted: a cluster keeps the smallest id its members already had

Options considered:
- A counter: changes whenever data or row order changes.
- A hash of the scope and the canonical name (the first version): the canonical name is the most frequent spelling, so a new register that tips the count changes the id of a vendor that did not change. RIVER VALLEY TRACTOR and RIVER VALLEY TRACTOR TE are the real case.
- A table `vendor_ids(scope_key, vendor_name_norm, vendor_id, first_seen_at)` kept across runs. A cluster takes the smallest vendor_id any of its members had; with none, a new id is made (first 16 hex characters of the SHA-256 of the scope and the sorted member names).

Chosen: the third. The canonical name (most frequent spelling, ties alphabetical) is for display and does not change the id. When two clusters would take the same id (a cluster that split), the one with more rows keeps it and the other gets a new one, so ids stay unique. When clusters merge, the smallest old id survives and the others are retired. `vendor_ids` is the only matching table that is not rebuilt, and it keeps names that have left the data, so a name that comes back gets its old id. `vendors`, `vendor_aliases`, `vendor_review_pairs` and `rows_final` are rebuilt. A test changes the counts and shows the id does not move; running `match` twice on the real data, and `finalize` plus `match` again, gives identical ids. Weak spot: the table lives in the same DuckDB file, so deleting the file loses the history.

### 62. The agency master: public ids are not in the file yet

Options considered:
- Agency names typed into every source row: no master, and a spelling change breaks joins.
- One master file (`agencies.csv`: `agency_id`, `name`, `aliases` separated by `;`) that everything else points to by `agency_id`.
- A full reference table of public ids from the start: right in the end, but each id has to be looked up and checked, and a wrong one is worse than none.

Chosen: the second. `agencies.csv` is the one place for agency names and aliases; `sources.csv` and `rows_final` carry only `agency_id`. The separator is `;`: the first version of the file used `|`, and nothing reads `|`. NCES and Census government ids are not in the file yet. `crp agencies check` fails on a missing or duplicate `agency_id`, a missing name, a name or alias that belongs to two agencies, an `agency_id` in `sources.csv` or in `rows_final` that is not in the master. It reads files and one table and changes nothing. To map to public data later: add columns such as `nces_id` (school districts, NCES Common Core of Data), `census_gov_id` (Census Bureau government unit id, for counties, cities and special districts), `state` and `type`, keeping `agency_id` as the key so no existing row changes. The check does not yet know what a correct public id looks like.

### 63. Payroll and account-category payees are tagged, not removed (owner decision)

Options considered:
- Drop them from `rows_final`: the vendor list gets cleaner, but totals no longer match the registers and the payments disappear.
- Leave them as vendors: Cass's "CASS COUNTY PAYROLL ACC" is the largest "vendor" (4.04 million), and Potter's SALARY- and SALARIES- lines, GROUP INSURANCE, RETIREMENT and SOCIAL SECURITY TAX are not businesses.
- Tag each row with `payee_kind` (vendor, payroll, tax_benefit, government) from rules in an editable file, and keep every row.

Chosen: the third. `payee_kinds.csv` has one rule per line (`agency_id` or `*`, match type exact, prefix, contains or regex, the pattern tested against `vendor_name_norm`, the kind and a note); the first matching rule wins and no match means `vendor`. The file is short and conservative: the Cass payroll account, Potter's SALARY and SALARIES lines, Potter's account categories (group insurance, retirement, social security tax, unemployment and workers' compensation insurance), the TAC health benefit pool, and `government` only where unambiguous (Cass County's own offices, "CITY OF ...", the Comptroller, TDCJ, a sheriff, a county clerk, treasurer or constable). A bare county name (RANDALL COUNTY), an association of sheriff's deputies or an insurer is left as `vendor`. `payee_kind` is on `rows_final` and `vendors` (the kind with the most rows). Rows stay in every total. A rule edit takes effect on the next `crp finalize`. On the real data: vendor 5,591 rows (4,616,740.59), payroll 244 (5,229,788.39), tax_benefit 552 (1,256,507.97), government 259 (462,673.85). Weak spot: the rules were written from these two agencies and will miss other spellings in new ones.

### 64. A cut name that is a prefix of another name goes to review, never merged (owner decision)

Options considered:
- Score cut names like any other: "TEXAS ASSOCIATION OF CO" against "TEXAS ASSOCIATION OF COUNTIES" scores 88.5, in the review band, and a longer prefix such as "SOUTHWESTERN ELECTRIC P" against "SOUTHWESTERN ELECTRIC PW" scores above 92 and would merge on a guess.
- Always merge a cut name into the longer name it starts: the cut is a real prefix, but a prefix fits several names ("CASS COUNTY DISTRICT AT" and "CASS COUNTY DISTRICT CL" are different offices).
- Send the pair to `vendor_review_pairs` with the reason "truncation prefix", whatever the score, and never merge it automatically.

Chosen: the third. A name with the `vendor_truncated` flag (on any of its rows) that is a string prefix of another name in the same agency makes one pair, found by a sorted-name scan so no shared block is needed; the digit guard still applies. The score is stored but does not decide. The real data has no such pair (cut names in Cass have no longer spelling there), so this is covered by tests and not yet by real data. The review table is not yet read by anything: a person's decision is not stored, so the same pair is listed again on the next run.

## PR 6: export, BigQuery load, README

### 65. The exported payments are `rows_final`, one row per payment, with no further dedupe

Options considered:
- Keep the newest file's copy of each payment on export (what PR 6 first did, written when `rows_final` still had one row per file): a second dedupe on top of the first, with its own tie-break rules and a hidden dependence on `files.fetched_at`.
- Export `rows_final` as it is. `finalize` already writes one row per distinct payment (decision 55), and the files that printed it stay in `row_sources`.
- Export one row per payment per file and let the reader dedupe: sums over the table would count a repeated payment once per file.

Chosen: the second. `payments` has the columns of `rows_final` (`row_id`, `extract_method`, `agency_id`, `payment_date`, `check_number`, `vendor_name_raw`, `vendor_name_norm`, `amount`, `description`, `flags`, `account_number`, `account_name`, `fund`, `department`, `invoice_number`, `n_sources`, `first_source_sha256`, `final_status`, `vendor_id`, `payee_kind`) plus `agency_name` (from `agencies.csv`), `vendor_canonical` (from `vendors`) and `vendor_scope` (the scope of the last `crp match`, decision 75; amended in PR 7). The count of files is called `n_sources`, as in `rows_final`, and not renamed on export, so a name means one thing everywhere. `(row_id, extract_method)` is the key, as in `rows_final`. Nothing is dropped, so the total of `payments.amount` is the total of `rows_final.amount`, and every payee kind stays (decision 63): a "vendors only" figure is a filter on `payee_kind`, not a smaller table. The export stops with a message to run `crp match` if any row has no `vendor_id` or `match` has not recorded its scope (amended in PR 7), and when `rows_final` is empty. It also stops if a duplicate `vendor_id` in `vendors` would multiply rows in the join. Weak spot: two real payments with the same agency, check number, date, amount and vendor have one `row_id` (decision 23) and appear once.

### 66. Parquet is the main output, CSV is optional, and the same SQL runs locally with DuckDB

Options considered:
- Make BigQuery the only way to read the result: nothing to build locally, but a reader needs a Google Cloud project, a login and, after 60 days in the sandbox, a reload.
- CSV as the main format: opens in anything, but types are guessed or must be spelled out, and quoting of vendor names with commas is a source of silent damage.
- Parquet written by DuckDB with every column cast to an explicit type, CSV as `--format csv`, and `crp query` to run an SQL file over the files with DuckDB.

Chosen: the third. `crp export` writes `data/export/<table>.parquet` (default) or `.csv` for five tables, and removes the other format's files so no stale set can be read. The types are written once in `export.py`: `DECIMAL(18, 2)` for amounts (Parquet decimal, which BigQuery reads as NUMERIC, so no float is involved, decision 22), DATE, BIGINT for counts, DOUBLE for the match score, VARCHAR. `crp query file.sql` creates DuckDB views named `payments`, `payment_sources`, `vendors`, `vendor_aliases` and `vendor_review_pairs` over the files (a CSV export is read as text and cast to the same types) and prints the result. The files in `sql/` use plain names and only syntax DuckDB and BigQuery share (`STRING_AGG`, `DATE '...'`, `COUNT(DISTINCT ...)`, no backticks), so one file runs in both: in BigQuery with `bq query --use_legacy_sql=false --dataset_id=PROJECT:DATASET < file.sql`. The cost is that new SQL has to keep to the common subset (no `QUALIFY`, `GROUP BY ALL` or `::`), and a test runs every file in `sql/` on a small export so a break shows up. DuckDB is already a dependency.

### 67. `payment_sources`: the way from a payment back to its PDF

Options considered:
- Only `n_sources` and `first_source_sha256` on `payments`: small, but a reader who wants to check a row has to open DuckDB and join `row_sources` to `files` by hand.
- Export `row_sources` as it is: the sha256 of each file, but no URL.
- A `payment_sources` table: one row per payment per file that printed it, with `page` and the file's `url`.

Chosen: the third. It is `row_sources` for the rows that are in `rows_final`, joined to `files` for the URL (the smallest URL when a file was fetched from several). On the real data it has 6,683 rows for 6,646 payments, which is the 6,683 links found at extraction. `page` is NULL for links made before pages were recorded. `sql/payments_printed_in_several_files.sql` uses it to list the URLs of payments printed in more than one file.

### 68. BigQuery is an optional extra, imported when `crp load` runs

Options considered:
- A required dependency (what PR 6 first did): `uv sync` pulls in Google's client and its dependencies for everyone, including people who only read the local files.
- An optional extra, `uv sync --extra bigquery`, imported inside the functions that use it, as `anthropic` and `ocr` are (decisions 37 to 40).
- A separate script outside the package: nothing in `crp` depends on it, but the load logic and its tests would drift from the export.

Chosen: the second. Without the extra, `crp load` stops with "BigQuery loading needs the 'bigquery' extra: uv sync --extra bigquery". `crp load --dry-run` needs neither the extra nor a login: it exports Parquet and prints the plan, from the same column lists the export uses, so the schema it shows is the schema of the files. The client library is also in the `dev` group so the tests, which use a fake client and make no network call, can import its types.

### 69. Log in with Application Default Credentials, no key file

Options considered:
- A service account key file: works anywhere, but it is a long-lived secret that can end up in a repo, a backup or a chat.
- A key or token in `.env`: same risk, and the code would have to pass it around.
- Application Default Credentials: `gcloud auth application-default login` once on the machine, and the client library finds the credentials by itself.

Chosen: ADC. No secret is stored in the project, so none can be committed, and the code reads no credential. Only `GCP_PROJECT`, `BQ_DATASET`, `BQ_LOCATION` and `BQ_PARTITIONING` go in `.env`, and none is secret. For a scheduled job on a server the right version is a service account attached to the job or workload identity, which ADC also picks up. The cost is that a person has to log in on the machine that runs `crp load`, and the login expires. Missing credentials give "No Google credentials found. Run `gcloud auth application-default login`" and exit code 1. The code has never been run against a real BigQuery project: the tests use a fake client.

### 70. Replace the tables on every load (WRITE_TRUNCATE), no incremental load

Options considered:
- Append new rows: cheap on a big table, but in the sandbox it means an append job that duplicates rows when a load is repeated, and it cannot fix a row that changed.
- `MERGE` on `row_id`: the right tool for upserts, and not available in the sandbox (no DML).
- A full reload: every `crp load` replaces each of the five tables with a load job and `WRITE_TRUNCATE`.

Chosen: the full reload. The sandbox allows load jobs and nothing that changes rows, and the data is small (thousands to a few hundred thousand rows), so reloading everything is fast and has no state to get wrong. It is idempotent: a second run gives the same tables, and a change in extraction or matching reaches BigQuery by loading again. A failed load job leaves the old table in place. The dataset is created when missing, and a dataset that exists in another location than `BQ_LOCATION` stops the load, because a location cannot change. After loading, the row count BigQuery reports for each table must equal the number exported, more or fewer, or the load exits with 1 and names the table. Once billing is on and the table is large, `MERGE` from a staging table or partition replacement (`table$202403`) are the next steps; the rule for finding changed rows is not built.

### 71. No partitioning by default in the sandbox, month partitioning as an option

Options considered:
- No partitioning: simplest, and fine for a table of this size, where a date filter scans a few megabytes.
- Daily partitions: registers are posted by check run, so many days have no rows, and a few years of a few agencies would be over a thousand tiny partitions that make queries no cheaper.
- Monthly partitions on `payment_date`, switched on with `BQ_PARTITIONING=month`.

Chosen: none by default, month as an option. In the sandbox every partition expires after 60 days, counted from the partition's own date and not from the load, so a payment from 2021 goes into a partition that is already expired and is dropped as it is created. The registers here start in 2020 or later, so a month-partitioned load in the sandbox could succeed and lose almost every row (BigQuery documentation on partitioned tables, https://cloud.google.com/bigquery/docs/managing-partitioned-tables; not tested here). Without partitioning the table-level 60 day expiry applies to the whole table and the rows stay until it expires. Switch to month when billing is on and the table is big enough for pruning to matter; the load then leaves partition expiration unset and prints a warning that this works only with billing. Two guards: the exact row-count check after every load (decision 70), and a refusal to load over an existing `payments` table whose partitioning or clustering differs from the configuration, with the `bq rm -t` command to run first. `WRITE_TRUNCATE` is not relied on to change a table's layout.

### 72. Cluster `payments` by `agency_id`, then `vendor_id`

Options considered:
- No clustering: simplest.
- Cluster by `payment_date`: month partitioning covers it when it is on, and most questions group on agency and vendor.
- Cluster by `agency_id`, `vendor_id`: the two columns most queries filter or group on after the date. The few-valued column goes first.
- Cluster by `vendor_canonical`: matches the cross-agency question, but it is long text and the id is the cleaner key.

Chosen: `agency_id`, `vendor_id`. The questions this table exists for are "what did this agency pay" and "what did this agency pay this vendor". Clustering does not expire anything, so it is safe in the sandbox (decision 71). On a table this small the saving is probably too small to see in a dry run, so the benefit is not measured. The other four tables are small lookups and are neither partitioned nor clustered.

## PR 7: fixes from the end-to-end smoke run

### 73. Failed row checks go into `flags`, not a new column

Options considered:
- Leave the row checks of `crp validate` in `validation_results`: a person who only has the exported `payments` file cannot see that a row has a future date or a zero amount.
- A new column `validation_flags`: keeps extractor flags and check names apart, but adds a second flag column to `rows_final`, `payments` and the BigQuery schema, and a reader has to look in both.
- Append the names of the failed checks to `flags`, which is already a comma-separated list on `rows_final` and `payments`.

Chosen: the third. `finalize` runs the row checks of `crp validate` (`amount_nonzero`, `date_plausible`, `check_number_pattern`, `vendor_present`, with the default rules: dates from 2000-01-01 to today) on every row it writes, and appends the names of the failed ones after the extractor's own flags (`vendor_truncated`, `fiduciary_star`, `image_page`), for example `fiduciary_star,date_plausible`. The names do not clash with the extractor's flags, so `flags` stays one list with one meaning: something about this row deserves a look. The row is always kept (decision 42), and no column is added, so the Parquet, CSV and BigQuery schemas are unchanged. `rows_extracted.flags` is not touched, so a second `finalize` does not pile names up. Known costs: `finalize` has no option for the date limits, and the checks run when `finalize` runs, not when `crp validate` does, so the two can disagree about "today" across days. A check number of one or two digits (`1`) fails `check_number_pattern`; the real registers here have none. On the 6,646 real payments no row fails a check.

### 74. A trailing VOID or VOIDED is not part of the vendor name

Options considered:
- Do nothing: "BETA ELECTRIC VOID" (the reversal line a generic register prints under a payment) becomes a second vendor next to "BETA ELECTRIC", and the two can fall below the merge threshold.
- Mark negative amounts as voids and drop the word at the same time: a negative amount is also a credit or a refund, and the data cannot tell them apart. Real voids are already `rows_rejected` (Cass `V` suffix, the model's void flag, decision 35), so a `rows_final.is_void` would be false for all of them.
- Remove a trailing `VOID` or `VOIDED` in `normalize_vendor`, like a legal suffix.

Chosen: the third, added to the suffix loop of decision 56. It comes off only from the end, so "VOID ACME" and "AVOIDANCE SERVICES" are unchanged, a name that is only "VOID" keeps it, and a cut name (`vendor_truncated`) is not touched. `vendor_name_raw` is never changed. Negative amounts are not treated as voids anywhere. Known cost: a real company whose name ends in VOID would lose the word.

### 75. `crp match` records its scope and the export carries it

Options considered:
- Print the scope only: `crp match --scope global` and the default give different `vendor_id`s and `vendors`, and a Parquet file does not say which one built them.
- A column on `rows_final`: set by `match`, but it is a property of the whole run, not of a row, and it is wiped by `finalize`.
- A small key-value table `pipeline_meta`, written by `match` in the same transaction as the vendor tables. `export` adds its `vendor_scope` value to every row of `payments`.

Chosen: the third. `finalize` deletes the key together with the vendor tables it described, so `export` stops with "`crp match` has not recorded its scope" when `match` has not run after the last `finalize`, and `crp export` prints `vendor_scope=...`. The column is a STRING, `agency` or `global`, in Parquet, CSV and the BigQuery schema. `crp load` prints the same line, because it exports first. A database matched before this change has no scope: run `crp match` again.

## Docker and system tools

### 76. Docker is the recommended way to run the pipeline

Options considered:
- Native only: the README lists `poppler` and `tesseract`, but they are not Python packages. A missing `pdftotext` or `pdftoppm` shows up late, as skipped tests or a failed command.
- A devcontainer or a Makefile around `uv`: ties the setup to an editor or to a shell.
- A Dockerfile and a compose file. The image carries Python 3.13, `poppler-utils`, `tesseract-ocr` (English) and the locked dependencies (`uv sync --frozen --all-extras --no-dev`, uv copied from its official image at a pinned version). `docker compose run --rm crp <command>` runs the CLI from `/app/work`, where `./data`, `.env`, `sources.csv`, `agencies.csv`, `payee_kinds.csv` and `sql/` are bind-mounted, so the CWD-relative paths and all state stay on the host. A `test` service runs ruff and pytest in a target with the dev group.

Chosen: the third, and the native route stays documented. The virtualenv is in `/opt/venv`, outside the mounts, and the container runs as a non-root user (`CRP_UID`/`CRP_GID`, default 1000). No architecture is hardcoded.

### 77. Ollama stays on the host, reached as `host.docker.internal`

Options considered:
- Ollama in a second container: no GPU or Metal on a Mac, a second copy of the models, and a slow CPU-only run.
- `network_mode: host`: does not work on Docker Desktop for Mac, where the container sits in a VM.
- The container uses `http://host.docker.internal:11434`, with `extra_hosts: host.docker.internal:host-gateway` for Linux.

Chosen: the third. Real environment variables beat `.env` (`load_env` uses `setdefault`), so a fixed `LLM_BASE_URL` or `LLM_PROVIDER` in compose or in an entrypoint would override the `.env` and send `anthropic` and `openai` requests to the Ollama address. The default therefore lives in `src/crp/config.py`, after the provider is resolved from env and `.env` together: the ollama default base URL is `CRP_OLLAMA_URL`, else `http://localhost:11434`, and it is used only when the provider is `ollama` and `LLM_BASE_URL` is blank. Compose sets only `CRP_OLLAMA_URL` (default `http://host.docker.internal:11434`); there is no entrypoint script, the image runs `crp` directly.

### 78. `crp gold check` fails loudly without `pdftotext`

Options considered:
- Keep passing: the comparison with the printed per-check totals is skipped without a word, and a gold set that does not add up looks verified.
- Fail with exit 1: the same code as a real disagreement.
- Print a warning with the install hint and exit 2 (an unusable environment, like a missing gold file), unless `--no-totals` says the comparison is not wanted.

Chosen: the third. The per-page lines are still printed. `crp gold draft` already stopped; its message now gives the install hint (`brew install poppler`, `apt install poppler-utils`, or Docker). The tests that read a real page with `pdftotext` are skipped when it is missing, like the OCR tests without `tesseract`.

## Gold set: first labelled pages

### 79. A letter-spaced name is one word in the gold set too

The first eval (4 pages, 126 payments) scored vendor accuracy and strict recall at 86.5%. All 17 differences were one vendor: the gold was typed as printed (`T C S D U`) and the extractor joins the letters (decision 54).

Options considered:
- Change the extractor to keep the spaces: `vendor_name` matches the page, but the dataset then holds `T C S D U`, which a search for `TCSDU` does not find. It undoes decision 54 and changes the `row_id` of those 17 rows.
- Keep the printed text in its own field: nothing is lost, but a new column has to go through staging, finalize and export, for one vendor so far.
- Settle the gold rule: a run of 4 or more single letters separated by spaces, like `T C S D U`, is typed as one word. Three or fewer letters stay apart.

Chosen: the third. The dataset should hold the name as it would be searched, and the extractor already does that.

Cost: these names are no longer "exactly as printed" in gold, so `crp eval` cannot tell a right join from a wrong one for such a run. The rule was settled after the first result was seen, so the later score is not a new test of the extractor. `crp gold draft` cannot show this kind of disagreement: `pdftotext -layout` closes the gaps the same way, so the draft already says `TCSDU` and a labeller who reads only the draft sees nothing to fix. It was found by checking the page image.
