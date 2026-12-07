"""Choose each page's rows from one method and write them to rows_final (decision 37)."""

from collections import defaultdict
from datetime import date
from decimal import Decimal

import duckdb

from crp.models import make_row_id
from crp.staging import Staging
from crp.standardize import normalize_vendor
from crp.validate import Rules, check_total, failed_row_checks

# Also the preference order: text is free and exact, ocr is local, llm costs money per page.
METHOD_ORDER = ("text", "ocr", "llm")


def pick_pages(read: dict[str, set[int]], n_pages: int) -> tuple[dict[int, str], list[int]]:
    """Per page, the first method in METHOD_ORDER that read it. Returns (page -> method, missing).

    read maps a method to the pages it really read. A page nobody read is in missing.
    """
    chosen: dict[int, str] = {}
    missing = []
    for page in range(1, n_pages + 1):
        method = next((m for m in METHOD_ORDER if page in read.get(m, ())), None)
        if method:
            chosen[page] = method
        else:
            missing.append(page)
    return chosen, missing


def _rows_for(plan: dict[int, str], rows: dict[str, list[tuple]]) -> list[tuple[str, tuple]]:
    """(method, row) for the rows on each page from the method the plan names, in page order.

    A row is (page, seq, row_id, agency_id, payment_date, check_number, vendor_name, amount,
    description). Two methods number repeated payments separately (decision 18), so a row_id
    that is already taken in this file gets the next free occurrence number.
    """
    picked = [
        (r[0], r[1], m, r)
        for m, method_rows in rows.items()
        for r in method_rows
        if plan.get(r[0]) == m
    ]
    out, used = [], set()
    for _, _, m, r in sorted(picked, key=lambda x: x[:3]):
        rid = r[2]
        n = 1
        while rid in used:
            n += 1
            rid = make_row_id(r[3], r[5], r[4], r[7], occurrence=n)
        used.add(rid)
        out.append((m, (rid, *r[3:])))
    return out


def _flags(d, cn, v, a, desc, rules: Rules, today: date) -> str:
    row = {
        "payment_date": d,
        "check_number": cn,
        "vendor_name": v,
        "amount": a,
        "description": desc,
    }
    return failed_row_checks(row, rules, today)


def finalize(
    con: duckdb.DuckDBPyConnection, rules: Rules | None = None
) -> dict[str, int | dict[str, list[int]]]:
    """Rebuild rows_final from scratch, with the row checks of crp validate as `validation_flags`.

    Returns file counts by final_status, "rows", and "missing": file sha -> pages no method read.
    """
    Staging(con)
    rules = rules or Rules()
    today = date.today()
    extracts = defaultdict(dict)  # sha -> method -> (pages, printed_total)
    for sha, method, pages, total in con.execute(
        "SELECT source_sha256, extract_method, pages, printed_total FROM file_extracts"
    ).fetchall():
        extracts[sha][method] = (pages, total)
    read = defaultdict(lambda: defaultdict(set))  # sha -> method -> pages read
    for sha, method, page in con.execute(
        "SELECT source_sha256, extract_method, page FROM file_pages"
    ).fetchall():
        read[sha][method].add(page)
    rows = defaultdict(lambda: defaultdict(list))  # sha -> method -> rows
    for sha, method, *rest in con.execute(
        "SELECT f.source_sha256, f.extract_method, f.page, f.seq, r.row_id, r.agency_id, "
        "r.payment_date, r.check_number, r.vendor_name, r.amount, r.description "
        "FROM file_rows f JOIN rows_extracted r ON r.row_id = f.row_id "
        "AND r.extract_method = f.extract_method"
    ).fetchall():
        rows[sha][method].append(tuple(rest))
        read[sha][method].add(rest[0])  # a page that gave a row was read

    summary: dict = {"verified": 0, "unverified": 0, "no_rows": 0, "rows": 0, "missing": {}}
    con.execute("BEGIN")
    try:
        con.execute("DELETE FROM rows_final")  # vendor_id goes too, so run `crp match` after
        for sha in sorted(set(extracts) | set(rows)):
            chosen = _choose(extracts[sha], read[sha], rows[sha], rules)
            if chosen is None:
                summary["no_rows"] += 1
                continue
            picked, status, missing = chosen
            if missing:
                summary["missing"][sha] = missing
            summary[status] += 1
            con.executemany(
                "INSERT INTO rows_final (row_id, agency_id, source_sha256, payment_date, "
                "check_number, vendor_name_raw, vendor_name_norm, amount, description, "
                "chosen_method, final_status, validation_flags) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    [
                        rid,
                        ag,
                        sha,
                        d,
                        cn,
                        v,
                        normalize_vendor(v),
                        a,
                        desc,
                        method,
                        status,
                        _flags(d, cn, v, a, desc, rules, today),
                    ]
                    for method, (rid, ag, d, cn, v, a, desc) in picked
                ],  # fmt: skip
            )
            summary["rows"] += len(picked)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return summary


def _choose(
    extracts: dict[str, tuple[int, Decimal | None]],
    read: dict[str, set[int]],
    rows: dict[str, list[tuple]],
    rules: Rules,
) -> tuple[list[tuple[str, tuple]], str, list[int]] | None:
    """(rows with their method, final_status, pages nobody read), or None if there are no rows.

    The first candidate whose rows sum to the printed total wins. Candidates, in order: the
    per-page mix, then each method that read every page by itself (so a text read that misses
    the total can still lose to an LLM read that matches it, as before). If none matches, the
    per-page mix is kept as unverified.
    """
    n_pages = max(
        [p for p, _ in extracts.values()] + [p for pages in read.values() for p in pages],
        default=0,
    )
    mix, missing = pick_pages(read, n_pages)
    total_of = {m: t for m, (_, t) in extracts.items()}
    mix_total = next((total_of[m] for m in METHOD_ORDER if total_of.get(m) is not None), None)
    candidates = [(mix, mix_total)]
    for m in METHOD_ORDER:
        if len(read.get(m, ())) >= n_pages > 0 and m in rows:
            candidates.append(({p: m for p in range(1, n_pages + 1)}, total_of.get(m)))

    first = None
    for plan, total in candidates:
        picked = _rows_for(plan, rows)
        first = first or picked
        if not picked or len(plan) < n_pages:
            continue  # no rows is never trusted, and a page nobody read cannot be verified
        result = check_total([r[1][5] for r in picked], total, rules)
        if result and result[1]:
            return picked, "verified", missing
    return (first, "unverified", missing) if first else None
