# Gold set

`gold_rows.csv` holds payment rows read off real PDF pages. It is the only thing that tells
us how right the extraction is, so every row has to be correct. It holds four pages so far,
drafted with `crp gold draft` and checked against page images with Claude, with 20 rows
spot-checked by hand. Add more from the PDFs in `data/raw/`. Never add rows you did not read off
a page. `pages_plan.csv` lists about 17 pages worth labelling first, and why (decision 49).

## Columns

| column | what to put |
| --- | --- |
| agency_id | the agency folder name under `data/raw/` |
| source_sha256 | the file name in `data/raw/<agency_id>/` without the extension. A unique prefix (8 characters or more) is fine: `crp eval` expands it |
| page | the PDF page number, 1-based, as your PDF viewer counts. NOT the number printed on the page: Potter's PDF page 3 is printed "Page 2 of 27", Cass's PDF page 9 is printed "PAGE 5" |
| payment_date | `YYYY-MM-DD` |
| check_number | as printed, empty if the line has none (ACH, wire) |
| vendor_name | exactly as printed, see below |
| amount | with 2 decimals, no `$`, no thousands comma, no parentheses. A credit printed `11.69-` is `-11.69` |
| notes | free text, for example `scan`, `wrapped vendor`, `void` |

## Before typing

Spreadsheets drop leading zeros (`00123` becomes `123`) and turn dates into their own format.
Format the `check_number`, `source_sha256` and `payment_date` columns as Text before you type or
paste anything. Save as CSV (UTF-8; a byte order mark is fine). `crp eval` counts a check number
that differs only by leading zeros as wrong, and reports it separately as
`check_number_leading_zero_only`. Blank rows are ignored. `crp gold check` lists every bad line
with its line number and what to change.

## How to label

1. Pick a page and label every payment line on it. A page is either fully labelled or not at all,
   because the evaluation compares only the pages that appear in this file. A half-labelled page
   counts the unlabelled rows as wrong extractions.
2. One row per printed payment line. If the same payment is printed twice, write two rows.
3. Copy exactly as printed: same spelling, same abbreviations. Do not fix typos or expand names.
   Case and extra spaces are ignored when comparing vendor names, nothing else is.
   **Do not shorten a vendor**: Cass cuts vendors at 23 characters in the PDF itself, copy what
   is printed (`AMERICAN FIRE PROTECTIO`). If a register prints a longer name than the extractor
   keeps, the extractor's `vendor_truncated` rows are compared with the start of your name.
   **One exception, letter-spaced names** (decisions 54 and 79): a run of 4 or more single letters
   separated by spaces is typed as one word. The page shows `T C S D U`; type `TCSDU`, so the dataset
   holds the name as it would be searched. Three or fewer letters (`J K SMITH`, `A B C SUPPLY`)
   stay apart. `crp gold draft` already writes this one joined, because `pdftotext -layout`
   closes the gaps.
4. Amounts: `1234.50`, not `$1,234.5`. A credit or return printed with a minus is negative:
   `-250.00`.
5. **Voids.** The Cass register prints a voided check with a `V` after the check number
   (`163774V 155.27`). Copy the amount as printed (positive) and put `void` in notes; the check
   number is the printed one without the `V`. Void rows do not count as payments: they are
   left out of recall and precision but still make the page a labelled page, and `crp eval`
   compares their number with the void lines the method set aside (columns `gold_voids` and
   `found_voids`).
6. A vendor name wrapped over two printed lines goes in one cell, joined with one space.
7. Do not copy from the extractor's output. Read the PDF. Otherwise the gold set only measures
   whether the extractor agrees with itself.

## Starting from a draft

`uv run crp gold draft --file <sha or prefix> --page 3 --page 9` writes
`data/gold/draft_<sha8>_p<N>.csv` per page, filled from the raw `pdftotext -layout` text with a
small regex of its own (a date, a check-like number, a money amount per line). It does not use
the extractor on purpose (decision 53). Every row has `UNVERIFIED` in notes; a line that looks
like a payment but does not fit has blank fields and `UNVERIFIED unparsed:<the printed line>`.

Then for each draft file: open the PDF page, check **every field of every row** (vendor
especially, the draft guesses it), add the payment lines the draft missed, delete the lines that
are not payments, remove `UNVERIFIED` from notes (keep `void` where it applies) and append the
rows to `gold_rows.csv`. `crp eval` and `crp gold check` refuse a gold file that still has
`UNVERIFIED` rows. Delete the draft files when done.

`uv run crp gold check` then prints, per page, the row count and the sum of the amounts. Where
the page prints a total under each check (Potter: `Total - Wire / Check # 192287 (5 detail
records) 265.93`) it also says whether your rows of that check add up to it. A check that
continues from or onto another page shows as "spans pages" and is not compared; label both pages
and the sum can be checked by hand.

## What to include

About 17 pages and 400 to 600 rows, chosen by `pages_plan.csv`: a few hard pages from each
layout (fund splits, a check across a page break, voids, repeated identical lines, vendors cut
at 23 characters, amounts of 1,000 or more, the last page with rows) and six different months.
That is enough to see where each method breaks. It is still a sample of two agencies and not
the error rate of the whole dataset (decision 49). A scanned page is worth adding if you find
one: none of the current files has any.

## Reading the mismatch CSV

`crp eval` writes `data/eval/mismatches_<timestamp>.csv`, one line per disagreement:

| kind | meaning |
| --- | --- |
| `wrong_field` | a gold row and an extracted row were paired and the field in `field` differs (`gold_*` and `found_*` columns show both) |
| `missing` | a gold row no extracted row was paired with; the `found_*` columns show the closest unmatched extracted row by vendor, if any |
| `extra` | an extracted row on a gold page that no gold row was paired with (a real extra, or a line you forgot to label) |

`field` is `check_number_leading_zero_only` when the two check numbers differ only by leading
zeros (check your spreadsheet before the extractor). Before changing any code, open the PDF at
that page and decide who is wrong: the extractor or the gold row. A gold file typed by one
person has typos too.

Then run `uv run crp eval`.
