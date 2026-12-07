"""Checks on staged rows. Validation only flags: it never edits or deletes a row.

Every check writes one line to validation_results, passed or not, so a later stage can count
pass rates per method. Rerunning replaces that method's lines.
"""

import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import duckdb

from crp.extract.text_pdf import CHECK_NUMBER
from crp.staging import Staging


@dataclass(frozen=True)
class Rules:
    min_date: date = date(2000, 1, 1)
    max_date: date | None = None  # None means today
    # Amounts are exact cents, so a total that is off by a cent is a missing or misread row.
    total_tolerance: Decimal = Decimal("0.00")
    # Registers are usually in check number order, but some sort by vendor or fund per page.
    max_out_of_order: float = 0.20
    min_numeric_checks: int = 5  # fewer than this and "share out of order" means nothing


ROW_CHECKS = ("amount_nonzero", "date_plausible", "check_number_pattern", "vendor_present")
FILE_CHECKS = ("sum_vs_printed_total", "check_order", "duplicate_payment_key")

Result = tuple[str, str, str | None, str, bool, str]  # scope, sha, row_id, check, passed, detail


def _check(name: str, ok: bool, problem: str) -> tuple[str, bool, str]:
    return (name, ok, "ok" if ok else problem)


def check_row(r: dict, rules: Rules, today: date) -> list[tuple[str, bool, str]]:
    """r has amount, payment_date, check_number, vendor_name, description."""
    # The amount already parsed (it is a Decimal in the table), so what is left to check is zero.
    voided = "void" in f"{r['vendor_name']} {r['description'] or ''}".casefold()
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


def failed_row_checks(r: dict, rules: Rules, today: date) -> str:
    """Names of the failed row checks, comma-separated, "" if none. finalize.py stores this."""
    return ",".join(name for name, ok, _ in check_row(r, rules, today) if not ok)


def check_total(
    amounts: list[Decimal], printed_total: Decimal | None, rules: Rules
) -> tuple[str, bool, str] | None:
    """The row sum against the printed total. None when the register printed no total.

    finalize.py calls this too, so both stages apply the same rule and the same tolerance.
    """
    if printed_total is None:
        return None
    total = sum(amounts, Decimal("0.00"))
    diff = total - printed_total
    return (
        "sum_vs_printed_total",
        abs(diff) <= rules.total_tolerance,
        f"sum={total} printed={printed_total} diff={diff} ({len(amounts)} rows)",
    )


def check_file(
    rows: list[dict], printed_total: Decimal | None, complete: bool, rules: Rules
) -> list[tuple[str, bool, str]]:
    """rows are in extraction order. complete means every page of the file was read."""
    out = []
    if complete:
        total_check = check_total([r["amount"] for r in rows], printed_total, rules)
        if total_check:
            out.append(total_check)

    numbers = [int(r["check_number"]) for r in rows if r["check_number"].isdigit()]
    if len(numbers) >= rules.min_numeric_checks:
        steps = len(numbers) - 1
        down = sum(1 for a, b in zip(numbers, numbers[1:], strict=False) if b < a)
        share = down / steps
        out.append(
            (
                "check_order",
                share <= rules.max_out_of_order,
                f"{down} of {steps} steps go down ({share:.1%}), "
                f"limit {rules.max_out_of_order:.0%}",
            )
        )

    # Row ids are unique by construction (the table key), so look at what they are built from.
    keys = Counter((r["check_number"], r["payment_date"], r["amount"]) for r in rows)
    repeats = sum(n - 1 for n in keys.values() if n > 1)
    out.append(
        (
            "duplicate_payment_key",
            repeats == 0,
            f"{repeats} rows repeat another row's check number, date and amount"
            if repeats
            else "ok",
        )
    )
    return out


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
                    "INSERT INTO validation_results VALUES (?,?,?,?,?,?,?)",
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
        "ORDER BY source_sha256, seq",
        [method],
    ).fetchall()
    results: list[Result] = []
    for values in stored:
        r = dict(zip(cols, values, strict=True))
        for check, passed, detail in check_row(r, rules, today):
            results.append(("row", r["source_sha256"], r["row_id"], check, passed, detail))

    # File checks use file_rows: the rows this file contained, even those a later file now owns
    # in rows_extracted (year-to-date registers repeat old rows).
    by_file: dict[str, list[dict]] = {}
    for sha, check_number, payment_date, amount in con.execute(
        "SELECT f.source_sha256, r.check_number, r.payment_date, r.amount FROM file_rows f "
        "JOIN rows_extracted r ON r.row_id = f.row_id AND r.extract_method = f.extract_method "
        "WHERE f.extract_method = ? ORDER BY f.source_sha256, f.seq",
        [method],
    ).fetchall():
        by_file.setdefault(sha, []).append(
            {"check_number": check_number, "payment_date": payment_date, "amount": amount}
        )

    files = con.execute(
        "SELECT source_sha256, printed_total, pages, "
        "COALESCE(pages_extracted, pages - scanned_pages) FROM file_extracts "
        "WHERE extract_method = ? ORDER BY source_sha256",
        [method],
    ).fetchall()
    for sha, printed_total, pages, pages_extracted in files:
        complete = pages_extracted >= pages
        for check, passed, detail in check_file(
            by_file.get(sha, []), printed_total, complete, rules
        ):
            results.append(("file", sha, None, check, passed, detail))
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
        skipped = con.execute(
            "SELECT count(*) FROM file_extracts WHERE extract_method = ? "
            "AND printed_total IS NOT NULL "
            "AND COALESCE(pages_extracted, pages - scanned_pages) < pages",
            [m],
        ).fetchone()[0]
        lines.append(f"method={m} rows={rows}")
        for _, scope, check, total, passed in (c for c in counts if c[0] == m):
            flag = "" if passed == total else f"  <- {total - passed} flagged"
            lines.append(f"  {scope:<4} {check:<22} passed {passed}/{total}{flag}")
        if skipped:
            lines.append(
                f"  {skipped} file(s) with a printed total not compared: pages not all read"
            )
    if not methods:
        lines.append("nothing to validate: no staged rows")
    return lines
