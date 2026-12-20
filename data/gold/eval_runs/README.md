# Saved eval output

Output of `crp eval --method text` on the first four gold pages (126 payments, 4 voids). The
timestamp in a file name is when the eval ran. Extraction was the same for both runs; only the
gold rows for one vendor differ.

| Run | Gold typed the vendor as | strict recall | mismatches | Files |
| --- | --- | ---: | ---: | --- |
| before decision 79 | `T C S D U` (17 rows) | 86.5% | 17 | `eval_20261219_123854.csv`, `mismatches_20261219_123854.csv` |
| after decision 79 | `TCSDU` | 100.0% | 0 | `eval_20261219_133323.csv`, `mismatches_20261219_133323.csv` |

The gold file of the first run was not committed. To rebuild it, change `TCSDU` back to
`T C S D U` in a copy of `gold_rows.csv` and pass the copy with `crp eval --gold`. Both runs
were reproduced that way on 2026-12-20, with identical CSV output.

These are records of two runs, not live results. `crp eval` still writes to `data/eval/`.
