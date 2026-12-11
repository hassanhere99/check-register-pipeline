"""Checks on staged rows. Validation only flags: it never edits or deletes a row (decision 42).

Two kinds of check:
- row checks (amount, date, check number, vendor) on each staged payment;
- check order: registers are mostly in check number order, so a file where many numbers go
  down is probably misread. The order comes from row_sources (page, seq).

The sum against the printed total is not here: the quality gate (decisions 32 and 33) owns it
and writes the answer into files.extract_status.

Every check writes one line to validation_results, passed or not, so a later stage can count
pass rates per method. Rerunning replaces that method's lines.
"""

import re
from dataclasses import dataclass
from datetime import date

import duckdb

from crp.extract.text_pdf import CHECK_NUMBER
from crp.staging import Staging

VOIDED = re.compile(r"\bvoid(?:ed)?\b", re.I)  # a word, so "AVOIDANCE" is not a void


@dataclass(frozen=True)
class Rules:
    min_date: date = date(2000, 1, 1)
    max_date: date | None = None  # None means today
    # Registers are usually in check number order, but some sort by vendor or fund per page.
    max_out_of_order: float = 0.20
    min_numeric_checks: int = 5  # fewer than this and "share out of order" means nothing


Result = tuple[str, str, str | None, str, bool, str]  # scope, sha, row_id, check, passed, detail


def _check(name: str, ok: bool, problem: str) -> tuple[str, bool, str]:
    return (name, ok, "ok" if ok else problem)


def check_row(r: dict, rules: Rules, today: date) -> list[tuple[str, bool, str]]:
    """r has amount, payment_date, check_number, vendor_name, description."""
    # The amount already parsed (it is a Decimal in the table), so what is left to check is zero.
    voided = bool(VOIDED.search(f"{r['vendor_name']} {r['description'] or ''}"))
    low, high = rules.min_date, rules.max_date or today
    d, cn, vendor = r["payment_date"], r["check_number"], r["vendor_name"].strip()
    return [
        _check("amount_nonzero", r["amount"] != 0 or voided, "zero amount, not marked void"),
        _check("date_plausible", low <= d <= high, f"{d} is outside {low}..{high}"),
        _check("check_number_pattern", not cn or bool(CHECK_NUMBER.match(cn)), f"odd id {cn!r}"),
        _check(
            "vendor_present",
            bool(vendor) and not re.fullmatch(r"[\d\s]+", vendor),
            f"vendor is {vendor!r}",
        ),
    ]


def failed_row_checks(r: dict, rules: Rules, today: date) -> list[str]:
    """Names of the row checks this payment fails, in the order of check_row. Empty if clean."""
    return [name for name, ok, _ in check_row(r, rules, today) if not ok]


def check_order(check_numbers: list[str], rules: Rules) -> tuple[str, bool, str] | None:
    """check_numbers in file order. None when there are too few numeric ones to say anything."""
    numbers = [int(c) for c in check_numbers if c.isdigit()]
    if len(numbers) < rules.min_numeric_checks:
        return None
    steps = len(numbers) - 1
    down = sum(1 for a, b in zip(numbers, numbers[1:], strict=False) if b < a)
    share = down / steps
    return _check(
        "check_order",
        share <= rules.max_out_of_order,
        f"{down} of {steps} steps go down ({share:.1%}), limit {rules.max_out_of_order:.0%}",
    )


def _methods(con) -> list[str]:
    sql = "SELECT extract_method FROM file_extracts UNION SELECT extract_method FROM rows_extracted"
    return sorted(m for (m,) in con.execute(sql).fetchall())


def validate_all(
    con: duckdb.DuckDBPyConnection, rules: Rules = Rules(), method: str | None = None
) -> None:
    Staging(con)  # makes sure the tables exist
    today = date.today()
    for m in [method] if method else _methods(con):
        results = _validate_method(con, m, rules, today)
        con.execute("BEGIN")
        try:
            con.execute("DELETE FROM validation_results WHERE extract_method = ?", [m])
            if results:
                con.executemany(
                    "INSERT INTO validation_results (scope, source_sha256, row_id, "
                    "extract_method, check_name, passed, detail) VALUES (?,?,?,?,?,?,?)",
                    [[s, sha, rid, m, c, p, d] for s, sha, rid, c, p, d in results],
                )
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise


def _validate_method(con, method: str, rules: Rules, today: date) -> list[Result]:
    cols = ["source_sha256", "row_id", "payment_date", "check_number", "vendor_name", "amount",
            "description"]  # fmt: skip
    # Row checks run once per payment, on the deduplicated set.
    stored = con.execute(
        f"SELECT {', '.join(cols)} FROM rows_extracted WHERE extract_method = ? "
        "ORDER BY source_sha256, row_id",
        [method],
    ).fetchall()
    results: list[Result] = []
    for values in stored:
        r = dict(zip(cols, values, strict=True))
        for check, passed, detail in check_row(r, rules, today):
            results.append(("row", r["source_sha256"], r["row_id"], check, passed, detail))

    # Order is a property of a file, so it uses the rows the file contained (row_sources), even
    # those a later file now owns in rows_extracted (year-to-date registers repeat old rows).
    # A link with no seq predates the column: the order of that file is unknown, so skip it.
    by_file: dict[str, list[str]] = {}
    unknown: set[str] = set()
    for sha, check_number, seq in con.execute(
        "SELECT s.source_sha256, r.check_number, s.seq FROM row_sources s "
        "JOIN rows_extracted r ON r.row_id = s.row_id AND r.extract_method = s.extract_method "
        "WHERE s.extract_method = ? ORDER BY s.source_sha256, s.page, s.seq",
        [method],
    ).fetchall():
        if seq is None:
            unknown.add(sha)
        by_file.setdefault(sha, []).append(check_number)
    for sha, numbers in by_file.items():
        if sha in unknown:
            continue
        outcome = check_order(numbers, rules)
        if outcome:
            results.append(("file", sha, None, *outcome))
    return results


def summarize(con: duckdb.DuckDBPyConnection, method: str | None = None) -> list[str]:
    """Plain lines for the terminal, one block per method."""
    where, params = ("WHERE extract_method = ?", [method]) if method else ("", [])
    counts = con.execute(
        "SELECT extract_method, scope, check_name, count(*), count(*) FILTER (WHERE passed) "
        f"FROM validation_results {where} GROUP BY ALL ORDER BY ALL",
        params,
    ).fetchall()
    methods = sorted({c[0] for c in counts})
    lines = []
    for m in methods:
        rows = con.execute(
            "SELECT count(*) FROM rows_extracted WHERE extract_method = ?", [m]
        ).fetchone()[0]
        lines.append(f"method={m} rows={rows}")
        for _, scope, check, total, passed in (c for c in counts if c[0] == m):
            flag = "" if passed == total else f"  <- {total - passed} flagged"
            lines.append(f"  {scope:<4} {check:<22} passed {passed}/{total}{flag}")
    if not methods:
        lines.append("nothing to validate: no staged rows")
    return lines
