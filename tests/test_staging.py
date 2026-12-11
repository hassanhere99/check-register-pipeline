from datetime import date
from decimal import Decimal

import duckdb

from crp.models import ExtractedRow
from crp.staging import LlmCall, Staging


def row(check, method="ocr", page=1):
    return ExtractedRow(
        agency_id="a1", source_sha256="s", page=page, payment_date=date(2024, 1, 5),
        check_number=check, vendor_name="V", amount=Decimal("1.00"), extract_method=method,
    )  # fmt: skip


def test_same_payment_can_be_staged_by_two_methods():
    con = duckdb.connect(":memory:")
    staging = Staging(con)
    for method in ("text", "ocr", "llm"):
        staging.replace_file(
            "s", method, [row("10001", method)], [], pages=1, scanned_pages=0, printed_total=None
        )
    assert con.execute("SELECT count(*) FROM rows_extracted").fetchone() == (3,)


def test_row_sources_keeps_page_and_seq_in_extraction_order():
    con = duckdb.connect(":memory:")
    staging = Staging(con)
    staging.replace_file(
        "s", "text", [row("10002", "text", 1), row("10001", "text", 2)], [],
        pages=3, scanned_pages=1, printed_total=None,
    )  # fmt: skip
    assert con.execute(
        "SELECT r.check_number, s.page, s.seq FROM row_sources s JOIN rows_extracted r "
        "USING (row_id, extract_method) ORDER BY s.seq"
    ).fetchall() == [("10002", 1, 0), ("10001", 2, 1)]
    assert con.execute("SELECT pages_extracted FROM file_extracts").fetchone() == (2,)


def test_a_shared_row_has_its_own_page_and_seq_in_each_file():
    con = duckdb.connect(":memory:")
    staging = Staging(con)
    staging.replace_file("old", "text", [row("1", "text", 1)], [], pages=1, scanned_pages=0,
                         printed_total=None)  # fmt: skip
    staging.replace_file("new", "text", [row("2", "text", 1), row("1", "text", 3)], [],
                         pages=3, scanned_pages=0, printed_total=None)  # fmt: skip
    assert con.execute("SELECT count(*) FROM rows_extracted").fetchone() == (2,)
    assert con.execute(
        "SELECT source_sha256, page, seq FROM row_sources ORDER BY source_sha256, seq"
    ).fetchall() == [("new", 1, 0), ("new", 3, 1), ("old", 1, 0)]


def test_no_file_rows_table_and_no_seq_on_rows_extracted():
    con = duckdb.connect(":memory:")
    Staging(con)
    tables = {t for (t,) in con.execute("SHOW TABLES").fetchall()}
    assert "file_rows" not in tables
    assert {"ocr_pages", "llm_calls", "validation_results", "row_sources"} <= tables
    cols = {c[0] for c in con.execute("DESCRIBE rows_extracted").fetchall()}
    assert "seq" not in cols


def test_old_database_without_the_new_columns_is_migrated():
    con = duckdb.connect(":memory:")
    con.execute(
        "CREATE TABLE file_extracts (source_sha256 VARCHAR NOT NULL,"
        " extract_method VARCHAR NOT NULL, pages INTEGER NOT NULL,"
        " scanned_pages INTEGER NOT NULL, printed_total DECIMAL(18, 2),"
        " PRIMARY KEY (source_sha256, extract_method))"
    )
    con.execute(
        "CREATE TABLE row_sources (row_id VARCHAR NOT NULL, extract_method VARCHAR NOT NULL,"
        " source_sha256 VARCHAR NOT NULL, PRIMARY KEY (row_id, extract_method, source_sha256))"
    )
    Staging(con)
    assert "pages_extracted" in {r[0] for r in con.execute("DESCRIBE file_extracts").fetchall()}
    assert {"page", "seq"} <= {r[0] for r in con.execute("DESCRIBE row_sources").fetchall()}


def test_links_made_before_seq_existed_get_their_page_and_no_seq():
    con = duckdb.connect(":memory:")
    Staging(con)
    con.execute("DELETE FROM row_sources")
    con.execute(
        "INSERT INTO rows_extracted (row_id, extract_method, agency_id, source_sha256, page, "
        "payment_date, check_number, vendor_name, amount) VALUES "
        "('r', 'text', 'a1', 's', 4, DATE '2024-01-05', '1', 'V', 1.00)"
    )
    Staging(con)  # reopen: the backfill links the row
    assert con.execute("SELECT page, seq FROM row_sources").fetchall() == [(4, None)]


def call(page, chunk=1):
    from datetime import UTC, datetime

    return LlmCall(
        run_id="run-1", provider="p", model="m", page=page, chunk=chunk, input_tokens=10,
        output_tokens=2, latency_seconds=0.5, truncated=False, error=None, cost_usd=None,
        created_at=datetime.now(UTC),
    )  # fmt: skip


def test_llm_calls_are_appended_and_survive_a_rerun():
    con = duckdb.connect(":memory:")
    staging = Staging(con)
    for _ in range(2):
        staging.replace_file(
            "s", "llm", [row("1", "llm")], [], pages=1, scanned_pages=0, printed_total=None,
            llm_calls=[call(1), call(1, 2)],
        )  # fmt: skip
    assert con.execute("SELECT count(*) FROM llm_calls").fetchone() == (4,)
    assert con.execute("SELECT count(*) FROM rows_extracted").fetchone() == (1,)


def test_llm_calls_roll_back_with_the_rows():
    con = duckdb.connect(":memory:")
    staging = Staging(con)
    bad = call(1)
    bad.latency_seconds = None  # NOT NULL: the insert fails after the rows went in
    try:
        staging.replace_file(
            "s", "llm", [row("1", "llm")], [], pages=1, scanned_pages=0, printed_total=None,
            llm_calls=[bad],
        )  # fmt: skip
    except Exception:
        pass
    assert con.execute("SELECT count(*) FROM rows_extracted").fetchone() == (0,)
    assert con.execute("SELECT count(*) FROM llm_calls").fetchone() == (0,)


def test_ocr_pages_are_replaced_per_file():
    con = duckdb.connect(":memory:")
    staging = Staging(con)
    for pages in ([(1, 300, 2.0), (2, 300, 2.5)], [(1, 200, 1.0)]):
        staging.replace_file(
            "s", "ocr", [], [], pages=2, scanned_pages=0, printed_total=None, ocr_pages=pages
        )
    assert con.execute("SELECT page, dpi FROM ocr_pages").fetchall() == [(1, 200)]
