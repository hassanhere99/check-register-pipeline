# Evaluation and the gold set

Commands are written as `crp ...`; in Docker put `docker compose run --rm` in front. Column
definitions, labelling rules and the mismatch CSV are in
[../data/gold/README.md](../data/gold/README.md).

## crp eval

```
crp eval                                   # every method, data/gold/gold_rows.csv
crp eval --method text --method llm
crp eval --gold path/to/other_gold.csv
```

Compares each method with the hand-typed gold set, only on the pages that appear in it and that
the method processed (decision 44). The table is printed and written to
`data/eval/eval_<timestamp>.csv`. Every disagreement (missing row, extra row, wrong field) goes to
`data/eval/mismatches_<timestamp>.csv`.

Columns: recall (found), strict recall (all four fields right), precision, per-field accuracy,
voids (scored apart), and a cost per page in the unit each method uses (decision 47): dollars from
`cost_usd` or tokens times the prices in `.env`; seconds for local models with no prices; seconds
for OCR. Under the table: skipped files, duplicates, unread pages, and the tiered estimate
(decision 48). In that estimate, files whose text status is partial, suspect or failed go to the
LLM and the rest stay text; the routed share of pages is taken from the whole corpus and accuracy
from the gold pages.

## Building the gold set

`data/gold/gold_rows.csv` holds the pages labelled so far (four). `data/gold/pages_plan.csv` lists
about 17 pages worth labelling first, and why (decision 49).

1. Run `crp extract --method text` (and `ocr` / `llm` if you compare them), then `crp validate`.
2. `crp gold draft --file <sha or prefix> --page 3 --page 9` pre-fills a CSV per page from raw
   `pdftotext`, never from our parser (decision 53). Check every field against the PDF, fix it,
   remove `UNVERIFIED`, and append the rows to `data/gold/gold_rows.csv`. Label every payment
   line on a page, or none of it.
3. Copy values exactly as printed (Cass cuts vendors at 23 characters, copy the cut), amounts with
   2 decimals. A void is the printed amount with `void` in notes (decision 50). A letter-spaced
   name is typed as one word (decision 79).
4. `crp gold check` lists bad lines and, where the page prints a total under each check (Potter),
   whether your rows add up to it. Without `pdftotext` it exits with 2; `--no-totals` skips that
   comparison (decision 78).
5. Run `crp eval`, then read the mismatch CSV against the PDF before changing any code.

About 50 gold rows cannot give an accuracy figure worth quoting; the plan aims for 400 to 600.
