# Gold set

`gold_rows.csv` holds payment rows typed by hand from real PDFs. It is the only thing that tells
us how right the extraction is, so every row has to be correct. It is committed with a header
only. Add rows yourself from the PDFs in `data/raw/`. Never add rows you did not read off a page.

## Columns

| column | what to put |
| --- | --- |
| agency_id | the agency folder name under `data/raw/` |
| source_sha256 | the file name in `data/raw/<agency_id>/` without the extension |
| page | 1-based page number in the PDF |
| payment_date | `YYYY-MM-DD` |
| check_number | as printed, empty if the line has none (ACH, wire) |
| vendor_name | as printed |
| amount | with 2 decimals, no `$`, no thousands comma, minus sign for voids |
| notes | free text, for example `scan`, `wrapped vendor`, `void` |

## Before typing

Spreadsheets drop leading zeros (`00123` becomes `123`). Format the `check_number` column as Text
before you type or paste anything into it, and do the same for `source_sha256` (a hash such as
`1e5...` can be read as a number). `crp eval` counts a check number that differs only by leading
zeros as wrong, and reports it separately as `check_number_leading_zero_only`.

## How to label

1. Pick a page and label every payment line on it. A page is either fully labelled or not at all,
   because the evaluation compares only the pages that appear in this file. A half-labelled page
   counts the unlabelled rows as wrong extractions.
2. One row per printed payment line. If the same payment is printed twice, write two rows.
3. Copy exactly as printed: same spelling, same abbreviations. Do not fix typos or expand names.
   Case and extra spaces are ignored when comparing vendor names, nothing else is.
4. Amounts: `1234.50`, not `$1,234.5`. A void or credit is negative: `-250.00`.
5. A vendor name wrapped over two printed lines goes in one cell, joined with one space.
6. Do not copy from the extractor's output. Read the PDF. Otherwise the gold set only measures
   whether the extractor agrees with itself.

## What to include on purpose

Around 50 rows is a starting point, so spend them where the extractors are likely to fail:

- a scanned page (no text layer)
- a vendor name that wraps onto a second line
- a page break in the middle of a vendor or a table (label both pages)
- a void or negative amount
- a page from a second layout or agency, not only the easy one
- a few rows with no check number

Use a spreadsheet or a text editor. If a vendor name has a comma, the cell needs quotes, which a
spreadsheet adds for you.

Then run `uv run crp eval`.
