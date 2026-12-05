"""Score each extraction method against the hand-typed gold set (decisions 31-36).

Only the (file, page) pairs that appear in the gold set are compared, so a page nobody labelled
cannot count as a false positive. Nothing here writes to the staging tables.
"""

import csv
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

import duckdb
from rapidfuzz import fuzz

GOLD_COLUMNS = (
    "agency_id", "source_sha256", "page", "payment_date", "check_number", "vendor_name",
    "amount", "notes",
)  # fmt: skip
FIELDS = ("payment_date", "check_number", "amount", "vendor_name")
MIN_VENDOR_SIMILARITY = 80  # rapidfuzz ratio, 0-100, for the fallback match
PRICE_NOT_SET = "price not set"

Page = tuple[str, int]  # (source_sha256, page)


@dataclass(frozen=True)
class Row:
    """A payment as compared: the same shape for a gold row and an extracted row."""

    sha: str
    page: int
    payment_date: date
    check_number: str
    vendor_name: str
    amount: Decimal


def norm_vendor(s: str) -> str:
    """Whitespace and case only. Punctuation and spelling differences count as errors."""
    return " ".join(s.split()).casefold()


def load_gold(path: Path) -> list[Row]:
    """Read the gold CSV. A bad line stops the run with its line number, never skipped."""
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        missing = set(GOLD_COLUMNS) - set(reader.fieldnames or [])
        if missing:
            raise SystemExit(f"{path}: missing columns {sorted(missing)}")
        rows = []
        for line, rec in enumerate(reader, start=2):
            try:
                rows.append(
                    Row(
                        sha=rec["source_sha256"].strip(),
                        page=int(rec["page"]),
                        payment_date=date.fromisoformat(rec["payment_date"].strip()),
                        check_number=rec["check_number"].strip(),
                        vendor_name=rec["vendor_name"],
                        amount=Decimal(rec["amount"].strip()),
                    )
                )
            except (ValueError, InvalidOperation) as e:
                raise SystemExit(f"{path} line {line}: {e}") from None
    return rows


# ---- matching ---------------------------------------------------------------------------------


def _key(r: Row) -> tuple:
    return (r.payment_date, r.check_number, r.amount)


def _vendor_sim(g: Row, f: Row) -> float:
    return fuzz.ratio(norm_vendor(g.vendor_name), norm_vendor(f.vendor_name))


def match_page(gold: list[Row], found: list[Row]) -> list[tuple[int, int, str]]:
    """Pair gold rows with extracted rows of one page. Returns (gold idx, found idx, how).

    Step 1: same date, check number and amount. Each gold row takes one extracted row, so two
    identical printed payments need two extracted rows.
    Step 2: for what is left, a pair is a candidate if the date or the amount agrees and either
    both agree or the vendors look alike. Best pairs are taken first, again one to one.
    """
    pairs: list[tuple[int, int, str]] = []
    used_g: set[int] = set()
    used_f: set[int] = set()

    for gi, g in enumerate(gold):
        for fi, f in enumerate(found):
            if fi not in used_f and _key(f) == _key(g):
                pairs.append((gi, fi, "exact"))
                used_g.add(gi)
                used_f.add(fi)
                break

    scored = []
    for gi, g in enumerate(gold):
        for fi, f in enumerate(found):
            if gi in used_g or fi in used_f:
                continue
            same_date = f.payment_date == g.payment_date
            same_amount = f.amount == g.amount
            sim = _vendor_sim(g, f)
            if (same_date or same_amount) and (
                (same_date and same_amount) or sim >= MIN_VENDOR_SIMILARITY
            ):
                scored.append((same_date + same_amount, sim, gi, fi))
    for _, _, gi, fi in sorted(scored, key=lambda s: (-s[0], -s[1], s[2], s[3])):
        if gi not in used_g and fi not in used_f:
            pairs.append((gi, fi, "fallback"))
            used_g.add(gi)
            used_f.add(fi)
    return pairs


def _only_leading_zeros(g: Row, f: Row) -> bool:
    a, b = g.check_number, f.check_number
    return bool(a) and bool(b) and a != b and a.lstrip("0") == b.lstrip("0")


def field_equal(name: str, g: Row, f: Row) -> bool:
    if name == "vendor_name":
        return norm_vendor(g.vendor_name) == norm_vendor(f.vendor_name)
    return getattr(g, name) == getattr(f, name)  # Decimal compared exactly, no tolerance


# ---- reading staging ----------------------------------------------------------------------------


def processed_pages(con: duckdb.DuckDBPyConnection, method: str, pages: set[Page]) -> set[Page]:
    """Gold pages the method actually ran on. A method that never saw a page is not scored on it.

    ocr and llm record pages. text only records files, so every page of a file counts.
    """
    if method == "ocr":
        sql = "SELECT source_sha256, page FROM ocr_pages"
    elif method == "llm":
        sql = "SELECT DISTINCT source_sha256, page FROM llm_calls"
    else:
        files = {
            sha
            for (sha,) in con.execute(
                "SELECT source_sha256 FROM file_extracts WHERE extract_method = ?", [method]
            ).fetchall()
        }
        return {p for p in pages if p[0] in files}
    return {(sha, page) for sha, page in con.execute(sql).fetchall()} & pages


def extracted_rows(con: duckdb.DuckDBPyConnection, method: str, pages: set[Page]) -> list[Row]:
    """Rows per file and page, from file_rows so a payment repeated in a year-to-date file is
    found in each file it was printed in."""
    out = []
    for sha, page, d, cn, vendor, amount in con.execute(
        "SELECT f.source_sha256, f.page, r.payment_date, r.check_number, r.vendor_name, r.amount "
        "FROM file_rows f JOIN rows_extracted r "
        "ON r.row_id = f.row_id AND r.extract_method = f.extract_method "
        "WHERE f.extract_method = ? ORDER BY f.source_sha256, f.page, f.seq",
        [method],
    ).fetchall():
        if (sha, page) in pages:
            out.append(Row(sha, page, d, cn, vendor, amount))
    return out


# ---- scoring ------------------------------------------------------------------------------------


@dataclass
class MethodResult:
    method: str
    gold_pages: int = 0  # gold pages in total
    pages: int = 0  # gold pages this method processed
    gold_rows: int = 0
    found_rows: int = 0
    matched: int = 0
    fallback_matched: int = 0
    leading_zero_only: int = 0  # check numbers that differ only by leading zeros
    correct: dict[str, int] = field(default_factory=lambda: dict.fromkeys(FIELDS, 0))
    mismatches: list[dict] = field(default_factory=list)

    def recall(self) -> Decimal | None:
        return _ratio(self.matched, self.gold_rows)

    def precision(self) -> Decimal | None:
        return _ratio(self.matched, self.found_rows)

    def accuracy(self, name: str) -> Decimal | None:
        return _ratio(self.correct[name], self.matched)


def _ratio(n: int, d: int) -> Decimal | None:
    return Decimal(n) / Decimal(d) if d else None


def _mismatch(method, kind, fieldname, g: Row | None, f: Row | None) -> dict:
    ref = g or f
    out = {"method": method, "kind": kind, "field": fieldname, "source_sha256": ref.sha,
           "page": ref.page}  # fmt: skip
    for prefix, r in (("gold", g), ("found", f)):
        for name in FIELDS:
            out[f"{prefix}_{name}"] = "" if r is None else getattr(r, name)
    return out


def score_method(con: duckdb.DuckDBPyConnection, method: str, gold: list[Row]) -> MethodResult:
    gold_pages = {(g.sha, g.page) for g in gold}
    scope = processed_pages(con, method, gold_pages)
    res = MethodResult(method, gold_pages=len(gold_pages), pages=len(scope))
    gold_by_page: dict[Page, list[Row]] = {p: [] for p in sorted(scope)}
    found_by_page: dict[Page, list[Row]] = {p: [] for p in sorted(scope)}
    for g in gold:
        if (g.sha, g.page) in scope:
            gold_by_page[(g.sha, g.page)].append(g)
    for f in extracted_rows(con, method, scope):
        found_by_page[(f.sha, f.page)].append(f)

    for page, gs in gold_by_page.items():
        fs = found_by_page[page]
        res.gold_rows += len(gs)
        res.found_rows += len(fs)
        pairs = match_page(gs, fs)
        res.matched += len(pairs)
        for gi, fi, how in pairs:
            res.fallback_matched += how == "fallback"
            for name in FIELDS:
                if field_equal(name, gs[gi], fs[fi]):
                    res.correct[name] += 1
                    continue
                label = name
                if name == "check_number" and _only_leading_zeros(gs[gi], fs[fi]):
                    # Still wrong for accuracy, but likely a spreadsheet dropping zeros in the
                    # gold file, so it is tallied and labelled apart from real misreads.
                    res.leading_zero_only += 1
                    label = "check_number_leading_zero_only"
                res.mismatches.append(_mismatch(method, "wrong_field", label, gs[gi], fs[fi]))
        left_f = [fi for fi in range(len(fs)) if fi not in {p[1] for p in pairs}]
        for gi in sorted(set(range(len(gs))) - {p[0] for p in pairs}):
            # The closest unmatched extracted row by vendor, to help the owner see what went wrong.
            g = gs[gi]
            closest = max(left_f, key=lambda i: _vendor_sim(g, fs[i]), default=None)
            res.mismatches.append(
                _mismatch(
                    method, "missing", "row", gs[gi], None if closest is None else fs[closest]
                )
            )
        matched_f = {p[1] for p in pairs}
        for fi, f in enumerate(fs):
            if fi not in matched_f:
                res.mismatches.append(_mismatch(method, "extra", "row", None, f))
    return res


# ---- cost ---------------------------------------------------------------------------------------


def cost_per_page(
    con: duckdb.DuckDBPyConnection,
    method: str,
    pages: set[Page],
    price_in: Decimal | None,
    price_out: Decimal | None,
) -> tuple[str, str]:
    """Returns (value, unit). The unit differs per method on purpose (decision 34)."""
    if not pages:
        return "n/a", ""
    if method == "text":
        return "~0", "compute only, no API"
    if method == "ocr":
        secs = sum(
            s
            for sha, page, s in con.execute(
                "SELECT source_sha256, page, ocr_seconds FROM ocr_pages"
            ).fetchall()
            if (sha, page) in pages
        )
        return f"{secs / len(pages):.2f}", "seconds per page"
    if price_in is None or price_out is None:
        return PRICE_NOT_SET, "USD per page"
    # Latest call per page only: a --force re-run must not double the cost of one page.
    rows = con.execute(
        "SELECT source_sha256, page, input_tokens, output_tokens FROM llm_calls "
        "QUALIFY row_number() OVER (PARTITION BY source_sha256, page, extract_method "
        "ORDER BY created_at DESC) = 1"
    ).fetchall()
    tok_in = sum(i for sha, page, i, _ in rows if (sha, page) in pages)
    tok_out = sum(o for sha, page, _, o in rows if (sha, page) in pages)
    dollars = (Decimal(tok_in) * price_in + Decimal(tok_out) * price_out) / Decimal(1_000_000)
    return f"{dollars / len(pages):.5f}", "USD per page"


def llm_total_spend(
    con: duckdb.DuckDBPyConnection,
    gold_pages: set[Page],
    price_in: Decimal | None,
    price_out: Decimal | None,
) -> str:
    """Every llm_calls row on the gold pages, re-runs included: what was actually spent."""
    pages = processed_pages(con, "llm", gold_pages)
    calls = [
        (i, o, sha, page)
        for sha, page, i, o in con.execute(
            "SELECT source_sha256, page, input_tokens, output_tokens FROM llm_calls"
        ).fetchall()
        if (sha, page) in pages
    ]
    if not calls:
        return "n/a"
    if price_in is None or price_out is None:
        return PRICE_NOT_SET
    tok_in, tok_out = sum(c[0] for c in calls), sum(c[1] for c in calls)
    dollars = (Decimal(tok_in) * price_in + Decimal(tok_out) * price_out) / Decimal(1_000_000)
    return f"{dollars:.5f} USD over {len(calls)} calls"


# ---- tiered estimate ----------------------------------------------------------------------------


def text_failed_pages(con: duckdb.DuckDBPyConnection, pages: set[Page]) -> set[Page]:
    """Gold pages where text extraction would have been sent on to the LLM.

    A page fails if any of its text rows failed a row check, or its file failed a file check
    (the file checks cannot say which page is wrong, so every gold page of the file fails), or
    text found no rows on it at all (a scan, which any router would see as no text layer).
    """
    bad_rows = {
        rid
        for (rid,) in con.execute(
            "SELECT row_id FROM validation_results "
            "WHERE extract_method = 'text' AND scope = 'row' AND NOT passed"
        ).fetchall()
    }
    bad_files = {
        sha
        for (sha,) in con.execute(
            "SELECT source_sha256 FROM validation_results "
            "WHERE extract_method = 'text' AND scope = 'file' AND NOT passed"
        ).fetchall()
    }
    with_rows: set[Page] = set()
    failed: set[Page] = set()
    for sha, page, rid in con.execute(
        "SELECT source_sha256, page, row_id FROM file_rows WHERE extract_method = 'text'"
    ).fetchall():
        if (sha, page) in pages:
            with_rows.add((sha, page))
            if rid in bad_rows:
                failed.add((sha, page))
    return {p for p in pages if p in failed or p[0] in bad_files or p not in with_rows}


def tiered_estimate(
    con: duckdb.DuckDBPyConnection,
    gold_pages: set[Page],
    price_in: Decimal | None,
    price_out: Decimal | None,
) -> dict:
    """Text for every page, plus the LLM for the share of pages that fail validation.

    Cost per page = text cost (~0) + failed share * LLM cost per page. Uses only the gold pages
    that both text and the LLM processed, so the two numbers describe the same pages.
    """
    pages = processed_pages(con, "text", gold_pages) & processed_pages(con, "llm", gold_pages)
    if not pages:
        return {"pages": 0, "failed": 0, "share": None, "cost": "n/a"}
    failed = text_failed_pages(con, pages)
    share = Decimal(len(failed)) / Decimal(len(pages))
    llm_cost, _ = cost_per_page(con, "llm", pages, price_in, price_out)
    try:
        cost = f"{share * Decimal(llm_cost):.5f}"
    except InvalidOperation:  # "price not set"
        cost = llm_cost
    return {"pages": len(pages), "failed": len(failed), "share": share, "cost": cost}


# ---- output -------------------------------------------------------------------------------------

TABLE_COLUMNS = (
    "method", "gold_pages", "pages", "gold_rows", "found_rows", "matched", "recall", "precision",
    "acc_payment_date", "acc_check_number", "acc_amount", "acc_vendor_name",
    "check_number_leading_zero_only", "cost_per_page", "cost_unit",
)  # fmt: skip
MISMATCH_COLUMNS = (
    "method", "kind", "field", "source_sha256", "page",
    *(f"gold_{n}" for n in FIELDS), *(f"found_{n}" for n in FIELDS),
)  # fmt: skip


def _pct(x: Decimal | None) -> str:
    return "n/a" if x is None else f"{x:.1%}"


def table_row(res: MethodResult, cost: tuple[str, str]) -> dict:
    return {
        "method": res.method, "gold_pages": res.gold_pages, "pages": res.pages,
        "gold_rows": res.gold_rows, "found_rows": res.found_rows, "matched": res.matched,
        "recall": _pct(res.recall()), "precision": _pct(res.precision()),
        **{f"acc_{n}": _pct(res.accuracy(n)) for n in FIELDS},
        "check_number_leading_zero_only": res.leading_zero_only,
        "cost_per_page": cost[0], "cost_unit": cost[1],
    }  # fmt: skip


def format_table(rows: list[dict], columns=TABLE_COLUMNS) -> str:
    widths = [max(len(c), *(len(str(r.get(c, ""))) for r in rows)) for c in columns]
    lines = ["  ".join(c.ljust(w) for c, w in zip(columns, widths, strict=True))]
    for r in rows:
        lines.append(
            "  ".join(str(r.get(c, "")).ljust(w) for c, w in zip(columns, widths, strict=True))
        )
    return "\n".join(lines)


def write_csv(path: Path, columns, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def run_eval(
    con: duckdb.DuckDBPyConnection,
    gold: list[Row],
    methods: list[str],
    price_in: Decimal | None,
    price_out: Decimal | None,
) -> tuple[list[dict], list[dict], dict]:
    """Returns (table rows, mismatch rows, tiered estimate). The tiered row is in the table too."""
    gold_pages = {(g.sha, g.page) for g in gold}
    table, mismatches = [], []
    for m in methods:
        res = score_method(con, m, gold)
        scope = processed_pages(con, m, gold_pages)
        table.append(table_row(res, cost_per_page(con, m, scope, price_in, price_out)))
        mismatches.extend(res.mismatches)
    tier = tiered_estimate(con, gold_pages, price_in, price_out)
    table.append(
        {"method": "tiered_estimate", "gold_pages": len(gold_pages), "pages": tier["pages"],
         "cost_per_page": tier["cost"], "cost_unit": "USD per page, estimate"}
    )  # fmt: skip
    return table, mismatches, tier
