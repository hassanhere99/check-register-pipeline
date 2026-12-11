"""rows_final: one row per distinct payment, from one method per file (decision 55).

A row's `flags` are the extractor's flags followed by the names of the row checks it fails
(amount_nonzero, date_plausible, check_number_pattern, vendor_present; decision 73). The row is
kept either way.

Nothing is recomputed here. The status of each (file, method) comes from the quality gate
(files.extract_status, ocr_status, llm_status), the printed total from file_extracts, and which
file holds which payment from row_sources.
"""

from datetime import date

import duckdb

from crp import staging
from crp.payee_kinds import Rule, payee_kind
from crp.staging import Staging
from crp.standardize import normalize_vendor
from crp.validate import Rules, failed_row_checks

# Also the preference order: text is free and exact, ocr is local, llm costs money per page.
METHODS = ("text", "ocr", "llm")
STATUS_COLUMN = {"text": "extract_status", "ocr": "ocr_status", "llm": "llm_status"}
# A status that contributes rows, best first. failed, skipped and duplicate contribute nothing.
USABLE = ("done", "suspect", "partial")


def choose_method(statuses: dict[str, str | None]) -> str | None:
    """The one method whose rows a file contributes, or None.

    statuses maps a method to its gate status. The first of text, ocr, llm that is done wins.
    Otherwise the best of the rest, done > suspect > partial, and in that order text, ocr, llm.
    """
    for wanted in USABLE:
        for m in METHODS:
            if statuses.get(m) == wanted:
                return m
    return None


def add_check_flags(flags: str | None, failed: list[str]) -> str | None:
    """The row's own flags followed by the names of the row checks it failed (decision 73)."""
    if not failed:
        return flags
    return ",".join([*(f for f in (flags or "").split(",") if f), *failed])


def finalize(con: duckdb.DuckDBPyConnection, rules: list[Rule] | None = None) -> dict:
    """Rebuild rows_final (and empty the tables derived from it). One transaction.

    Returns {"rows", "multi_source", "files": {method: n}, "unused_files", "groups"}, where
    groups is a list of (agency_id, final_status, payee_kind, n_rows, total_amount).
    """
    Staging(con)
    rules = rules or []
    row_rules, today = Rules(), date.today()
    files = con.execute(
        "SELECT sha256, arg_max(agency_id, fetched_at), arg_max(extract_status, fetched_at), "
        "arg_max(ocr_status, fetched_at), arg_max(llm_status, fetched_at) "
        "FROM files GROUP BY sha256 ORDER BY sha256"
    ).fetchall()
    printed = {
        (sha, m): total
        for sha, m, total in con.execute(
            "SELECT source_sha256, extract_method, printed_total FROM file_extracts"
        ).fetchall()
    }
    chosen: list[tuple[str, str, str]] = []  # sha, method, final_status of that file
    unused = 0
    by_method = dict.fromkeys(METHODS, 0)
    for sha, _agency, *stat in files:
        method = choose_method(dict(zip(METHODS, stat, strict=True)))
        if method is None:
            unused += 1
            continue
        by_method[method] += 1
        ok = stat[METHODS.index(method)] == "done" and printed.get((sha, method)) is not None
        chosen.append((sha, method, "verified" if ok else "unverified"))

    con.execute("BEGIN")
    try:
        staging.recreate(con, "rows_final", "vendors", "vendor_aliases", "vendor_review_pairs")
        con.execute("DELETE FROM pipeline_meta WHERE key = 'vendor_scope'")  # it described them
        con.execute("CREATE TEMP TABLE _chosen (sha VARCHAR, method VARCHAR, status VARCHAR)")
        if chosen:
            con.executemany("INSERT INTO _chosen VALUES (?,?,?)", [list(c) for c in chosen])
        found = con.execute(
            "SELECT r.row_id, r.extract_method, r.agency_id, r.payment_date, r.check_number, "
            "r.vendor_name, r.amount, r.description, r.flags, r.account_number, r.account_name, "
            "r.fund, r.department, r.invoice_number, count(DISTINCT s.source_sha256), "
            "min(s.source_sha256), max(CASE c.status WHEN 'verified' THEN 2 ELSE 1 END) "
            "FROM row_sources s JOIN _chosen c ON c.sha = s.source_sha256 "
            "AND c.method = s.extract_method "
            "JOIN rows_extracted r ON r.row_id = s.row_id AND r.extract_method = s.extract_method "
            "GROUP BY ALL ORDER BY r.agency_id, r.row_id"
        ).fetchall()
        out = []
        for r in found:
            (rid, method, agency, date_, check, vendor, amount, desc, flags, acct_no, acct_name,
             fund, dept, invoice, n_src, first_sha, rank) = r  # fmt: skip
            norm = normalize_vendor(vendor, flags)
            failed = failed_row_checks(
                {"amount": amount, "payment_date": date_, "check_number": check,
                 "vendor_name": vendor, "description": desc},
                row_rules, today,
            )  # fmt: skip
            flags = add_check_flags(flags, failed)
            status = "verified" if rank == 2 else "unverified"
            out.append([rid, method, agency, date_, check, vendor, norm, amount, desc, flags,
                        acct_no, acct_name, fund, dept, invoice, n_src, first_sha, status,
                        payee_kind(rules, agency, norm)])  # fmt: skip
        if out:
            con.executemany(
                "INSERT INTO rows_final (row_id, extract_method, agency_id, payment_date, "
                "check_number, vendor_name_raw, vendor_name_norm, amount, description, flags, "
                "account_number, account_name, fund, department, invoice_number, n_sources, "
                "first_source_sha256, final_status, payee_kind) "
                f"VALUES ({','.join('?' * 19)})",
                out,
            )
        con.execute("DROP TABLE _chosen")
        groups = con.execute(
            "SELECT agency_id, final_status, payee_kind, count(*), sum(amount) FROM rows_final "
            "GROUP BY ALL ORDER BY ALL"
        ).fetchall()
        multi = con.execute("SELECT count(*) FROM rows_final WHERE n_sources > 1").fetchone()[0]
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return {
        "rows": len(out),
        "multi_source": multi,
        "files": by_method,
        "unused_files": unused,
        "groups": groups,
    }
