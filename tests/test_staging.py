from datetime import date
from decimal import Decimal

import duckdb

from crp.models import ExtractedRow
from crp.staging import Staging


def row(check, method="ocr"):
    return ExtractedRow(
        agency_id="a1", source_sha256="s", page=1, payment_date=date(2024, 1, 5),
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


def test_seq_keeps_extraction_order_and_pages_extracted_defaults_to_non_scanned():
    con = duckdb.connect(":memory:")
    staging = Staging(con)
    staging.replace_file(
        "s", "text", [row("10002"), row("10001")], [],
        pages=3, scanned_pages=1, printed_total=None,
    )  # fmt: skip
    assert con.execute("SELECT check_number FROM rows_extracted ORDER BY seq").fetchall() == [
        ("10002",),
        ("10001",),
    ]
    assert con.execute("SELECT pages_extracted FROM file_extracts").fetchone() == (2,)


def test_old_database_without_the_new_columns_is_migrated():
    con = duckdb.connect(":memory:")
    con.execute(
        "CREATE TABLE file_extracts (source_sha256 VARCHAR NOT NULL,"
        " extract_method VARCHAR NOT NULL, pages INTEGER NOT NULL,"
        " scanned_pages INTEGER NOT NULL, printed_total DECIMAL(18, 2),"
        " PRIMARY KEY (source_sha256, extract_method))"
    )
    Staging(con)
    cols = {r[0] for r in con.execute("DESCRIBE file_extracts").fetchall()}
    assert "pages_extracted" in cols


def test_file_rows_records_every_file_a_row_appeared_in_and_is_idempotent():
    con = duckdb.connect(":memory:")
    staging = Staging(con)
    for sha in ("old", "new", "new"):  # "new" twice: a re-run must not duplicate
        staging.replace_file(
            sha, "text", [row("10001"), row("10002")], [], pages=1, scanned_pages=0,
            printed_total=None,
        )  # fmt: skip
    assert con.execute("SELECT count(*) FROM rows_extracted").fetchone() == (2,)
    assert con.execute(
        "SELECT source_sha256, count(*) FROM file_rows GROUP BY 1 ORDER BY 1"
    ).fetchall() == [("new", 2), ("old", 2)]
