from datetime import UTC, datetime, timedelta
from decimal import Decimal

import duckdb
import pytest

from crp.export import TABLES, ExportError, build_load_set, export_all
from crp.staging import Staging

T0 = datetime(2024, 5, 1, tzinfo=UTC)


def add_file(m, sha, fetched_at, url=None):
    m.con.execute(
        "INSERT INTO files (url, agency_id, sha256, content_type_detected, size_bytes, "
        "fetched_at, raw_path) VALUES (?, 'a1', ?, 'pdf', 1, ?, 'x')",
        [url or f"http://x/{sha}", sha, fetched_at],
    )


def add_row(m, row_id, sha, vendor_name="ACME", vendor_id="v1", amount="10.00", agency="a1"):
    m.con.execute(
        "INSERT INTO rows_final (row_id, agency_id, source_sha256, payment_date, check_number, "
        "vendor_name_raw, vendor_name_norm, amount, description, chosen_method, final_status, "
        "vendor_id) VALUES (?, ?, ?, '2024-03-01', '100', ?, ?, ?, ?, 'text', 'verified', ?)",
        [row_id, agency, sha, vendor_name, vendor_name.upper(), amount, f"from {sha}", vendor_id],
    )


@pytest.fixture
def m(manifest):
    Staging(manifest.con)
    manifest.con.execute("INSERT INTO vendors VALUES ('v1', 'ACME', 'a1', 1, 3)")
    manifest.con.execute("INSERT INTO vendor_aliases VALUES ('v1', 'ACME', 3)")
    manifest.con.execute("INSERT INTO pipeline_meta VALUES ('vendor_scope', 'agency')")
    return manifest


def load_set(m, names=None):
    build_load_set(m.con, names or {"a1": "Agency One"}, T0)
    return m.con.execute(
        "SELECT row_id, source_sha256, n_source_files FROM load_payments ORDER BY row_id"
    ).fetchall()


def test_one_row_per_row_id_from_the_newest_file(m):
    add_file(m, "old", T0)
    add_file(m, "new", T0 + timedelta(days=30))
    add_row(m, "r1", "old")
    add_row(m, "r1", "new")
    add_row(m, "r2", "old")
    assert load_set(m) == [("r1", "new", 2), ("r2", "old", 1)]


def test_newest_means_fetched_at_not_the_hash_order(m):
    add_file(m, "zzz", T0)  # larger hash, fetched earlier
    add_file(m, "aaa", T0 + timedelta(days=1))
    add_row(m, "r1", "zzz")
    add_row(m, "r1", "aaa")
    assert load_set(m) == [("r1", "aaa", 2)]


def test_same_fetch_time_takes_the_larger_hash(m):
    add_file(m, "aaa", T0)
    add_file(m, "bbb", T0)
    add_row(m, "r1", "aaa")
    add_row(m, "r1", "bbb")
    assert load_set(m) == [("r1", "bbb", 2)]


def test_one_file_fetched_from_two_urls_counts_once(m):
    add_file(m, "f1", T0, url="http://x/a")
    add_file(m, "f1", T0 + timedelta(days=1), url="http://x/b")
    add_row(m, "r1", "f1")
    assert load_set(m) == [("r1", "f1", 1)]


def test_the_kept_copy_is_the_newest_files_version(m):
    add_file(m, "old", T0)
    add_file(m, "new", T0 + timedelta(days=1))
    add_row(m, "r1", "old", vendor_name="ACME PAVNG")
    add_row(m, "r1", "new", vendor_name="ACME PAVING")
    build_load_set(m.con, {}, T0)
    assert m.con.execute("SELECT vendor_name_raw, description FROM load_payments").fetchall() == [
        ("ACME PAVING", "from new")
    ]


def test_file_missing_from_manifest_loses_to_a_known_file(m):
    add_file(m, "known", T0)
    add_row(m, "r1", "unknown")
    add_row(m, "r1", "known")
    assert load_set(m) == [("r1", "known", 2)]


def test_unmatched_rows_stop_the_export(m):
    add_row(m, "r1", "f1", vendor_id=None)
    with pytest.raises(ExportError, match="crp match"):
        build_load_set(m.con, {}, T0)


def test_agency_and_vendor_names_are_joined(m):
    add_file(m, "f1", T0)
    add_row(m, "r1", "f1")
    add_row(m, "r2", "f1", agency="a2")
    build_load_set(m.con, {"a1": "Agency One"}, T0)
    assert m.con.execute(
        "SELECT agency_name, vendor_canonical FROM load_payments ORDER BY row_id"
    ).fetchall() == [("Agency One", "ACME"), (None, "ACME")]


def test_parquet_files_have_the_declared_types(m, tmp_path):
    add_file(m, "f1", T0)
    add_row(m, "r1", "f1", amount="1234.50")
    files = export_all(m.con, tmp_path / "out", {"a1": "Agency One"}, T0)
    assert {n: c for n, (_, c) in files.items()} == {
        "payments": 1, "vendors": 1, "vendor_aliases": 1,
    }  # fmt: skip
    expected = {
        "STRING": "VARCHAR", "BOOL": "BOOLEAN", "DATE": "DATE", "NUMERIC": "DECIMAL(18,2)",
        "INT64": "BIGINT", "TIMESTAMP": "TIMESTAMP WITH TIME ZONE",
    }  # fmt: skip
    for name, columns in TABLES.items():
        got = duckdb.sql(f"DESCRIBE SELECT * FROM '{files[name][0]}'").fetchall()
        assert [(r[0], r[1]) for r in got] == [(c, expected[t]) for c, t in columns]
    row = duckdb.sql(f"SELECT amount, n_source_files, loaded_at FROM '{files['payments'][0]}'")
    amount, n, loaded_at = row.fetchall()[0]
    assert (amount, n, loaded_at) == (Decimal("1234.50"), 1, T0)


def test_validation_flags_reach_the_parquet_file(m, tmp_path):
    from datetime import date

    from crp.finalize import finalize
    from crp.models import ExtractedRow

    def staged(check, d, amount):
        return ExtractedRow(
            agency_id="a1", source_sha256="f1", page=1, payment_date=d, check_number=check,
            vendor_name="ACME", amount=Decimal(amount), extract_method="text",
        )  # fmt: skip

    rows = [
        staged("101", date(2024, 3, 1), "10.00"),
        staged("102", date(2999, 1, 1), "10.00"),
        staged("103", date(2024, 3, 1), "0.00"),
    ]
    Staging(m.con).replace_file(
        "f1", "text", rows, [], pages=1, scanned_pages=0, printed_total=None, pages_extracted=1
    )
    finalize(m.con)
    m.con.execute("UPDATE rows_final SET vendor_id = 'v1'")
    files = export_all(m.con, tmp_path / "out", {"a1": "Agency One"}, T0)
    got = duckdb.sql(
        f"SELECT check_number, validation_flags FROM '{files['payments'][0]}' ORDER BY 1"
    ).fetchall()
    assert got == [("101", ""), ("102", "date_plausible"), ("103", "amount_nonzero")]


def test_a_row_with_no_flag_value_exports_an_empty_string(m):
    add_file(m, "f1", T0)
    add_row(m, "r1", "f1")
    m.con.execute("UPDATE rows_final SET validation_flags = NULL")
    build_load_set(m.con, {}, T0)
    assert m.con.execute("SELECT validation_flags FROM load_payments").fetchall() == [("",)]


def test_the_match_scope_is_a_column_on_every_payment(m):
    add_file(m, "f1", T0)
    add_row(m, "r1", "f1")
    m.con.execute("UPDATE pipeline_meta SET value = 'global'")
    build_load_set(m.con, {}, T0)
    assert m.con.execute("SELECT vendor_scope FROM load_payments").fetchall() == [("global",)]


def test_export_stops_when_the_match_scope_was_never_recorded(m):
    add_file(m, "f1", T0)
    add_row(m, "r1", "f1")
    m.con.execute("DELETE FROM pipeline_meta")
    with pytest.raises(ExportError, match="crp match"):
        build_load_set(m.con, {}, T0)
