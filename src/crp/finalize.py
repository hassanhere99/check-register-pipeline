"""Pick one extraction method per file and write its rows to rows_final (decision 37)."""

import duckdb

from crp.staging import Staging
from crp.standardize import normalize_vendor

# Also the preference order: text is free and exact, ocr is local, llm costs money per page.
METHOD_ORDER = ("text", "ocr", "llm")


def choose_method(
    row_counts: dict[str, int], total_passed: dict[str, bool]
) -> tuple[str, str] | None:
    """Return (method, final_status) for one file, or None if no method found any row.

    row_counts: rows each method found in this file. total_passed: methods whose rows sum to the
    printed total. A method that passed with no rows is not trusted.
    """
    for m in METHOD_ORDER:
        if row_counts.get(m, 0) > 0 and total_passed.get(m):
            return m, "verified"
    for m in METHOD_ORDER:
        if row_counts.get(m, 0) > 0:
            return m, "unverified"
    return None


def finalize(con: duckdb.DuckDBPyConnection) -> dict[str, int]:
    """Rebuild rows_final from scratch. Returns file counts by final_status, plus "rows"."""
    Staging(con)
    counts: dict[str, dict[str, int]] = {}
    for sha, method, n in con.execute(
        "SELECT source_sha256, extract_method, count(*) FROM file_rows GROUP BY ALL"
    ).fetchall():
        counts.setdefault(sha, {})[method] = n
    passed: dict[str, dict[str, bool]] = {}
    for sha, method, ok in con.execute(
        "SELECT source_sha256, extract_method, passed FROM validation_results "
        "WHERE scope = 'file' AND check_name = 'sum_vs_printed_total'"
    ).fetchall():
        passed.setdefault(sha, {})[method] = ok

    summary = {"verified": 0, "unverified": 0, "no_rows": 0, "rows": 0}
    con.execute("BEGIN")
    try:
        con.execute("DELETE FROM rows_final")  # vendor_id goes too, so run `crp match` after
        for sha in sorted(counts):
            choice = choose_method(counts[sha], passed.get(sha, {}))
            if choice is None:
                summary["no_rows"] += 1
                continue
            method, status = choice
            summary[status] += 1
            found = con.execute(
                "SELECT r.row_id, r.agency_id, f.source_sha256, r.payment_date, r.check_number, "
                "r.vendor_name, r.amount, r.description FROM file_rows f "
                "JOIN rows_extracted r ON r.row_id = f.row_id "
                "AND r.extract_method = f.extract_method "
                "WHERE f.source_sha256 = ? AND f.extract_method = ? ORDER BY f.seq",
                [sha, method],
            ).fetchall()
            con.executemany(
                "INSERT INTO rows_final (row_id, agency_id, source_sha256, payment_date, "
                "check_number, vendor_name_raw, vendor_name_norm, amount, description, "
                "chosen_method, final_status) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [
                    [rid, ag, s, d, cn, v, normalize_vendor(v), a, desc, method, status]
                    for rid, ag, s, d, cn, v, a, desc in found
                ],
            )
            summary["rows"] += len(found)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return summary
