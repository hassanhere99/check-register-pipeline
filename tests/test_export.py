import csv
from decimal import Decimal

import duckdb
import pytest
from test_finalize import stage
from typer.testing import CliRunner

from crp.cli import app
from crp.export import TABLES, ExportError, check_ready, export_all
from crp.finalize import finalize
from crp.manifest import Manifest
from crp.match import match_vendors
from crp.staging import Staging

NAMES = {"a1": "Agency One"}


def build(manifest, matched=True):
    """Two files of one agency: f1 has checks 1-3, f2 (a later register) repeats 2 and 3, adds 4."""
    stage(manifest, "f1", "text", [1, 2, 3], vendor="ACME PAVING")
    stage(manifest, "f2", "text", [2, 3, 4], vendor="ACME PAVING")
    finalize(manifest.con)
    if matched:
        match_vendors(manifest.con, 92, 80, "agency")
    return manifest


def read(path):
    return duckdb.sql(f"SELECT * FROM '{path}'")


def test_payments_are_rows_final_with_no_further_dedupe(manifest, tmp_path):
    build(manifest)
    files = export_all(manifest.con, tmp_path, NAMES)
    assert files["payments"][1] == 4  # checks 1-4, each once; 2 and 3 are not collapsed again
    rows = read(files["payments"][0]).fetchall()
    cols = [d[0] for d in read(files["payments"][0]).description]
    by_check = {r[cols.index("check_number")]: r for r in rows}
    n = cols.index("n_sources")
    assert [by_check[c][n] for c in "1234"] == [1, 2, 2, 1]
    assert {r[cols.index("agency_name")] for r in rows} == {"Agency One"}
    assert {r[cols.index("vendor_canonical")] for r in rows} == {"ACME PAVING"}
    assert {r[cols.index("payee_kind")] for r in rows} == {"vendor"}
    assert {r[cols.index("final_status")] for r in rows} == {"verified"}
    assert sum(r[cols.index("amount")] for r in rows) == Decimal("40.00")


def test_payments_columns_come_from_rows_final(manifest):
    Staging(manifest.con)
    rows_final = {r[0] for r in manifest.con.execute("DESCRIBE rows_final").fetchall()}
    # (the export adds agency_name, vendor_canonical and vendor_scope, and drops nothing)
    payments = {c for c, _ in TABLES["payments"]}
    assert rows_final <= payments
    assert payments - rows_final == {"agency_name", "vendor_canonical", "vendor_scope"}


def test_flags_and_the_match_scope_reach_the_payments_file(manifest, tmp_path):
    stage(manifest, "f1", "text", [10001], vendor="ACME PAVING")
    stage(manifest, "f2", "text", [10002], vendor="ACME PAVING", flags="fiduciary_star")
    manifest.con.execute("UPDATE rows_extracted SET payment_date = DATE '2999-01-01' "
                         "WHERE check_number = '10002'")  # a date in the future
    finalize(manifest.con)
    match_vendors(manifest.con, 92, 80, "global")
    files = export_all(manifest.con, tmp_path, NAMES)
    got = duckdb.sql(
        f"SELECT check_number, flags, vendor_scope FROM '{files['payments'][0]}' ORDER BY 1"
    ).fetchall()
    assert got == [("10001", "", "global"), ("10002", "fiduciary_star,date_plausible", "global")]


def test_finalize_forgets_the_scope_and_export_wants_match_again(manifest, tmp_path):
    build(manifest)
    finalize(manifest.con)  # rows_final is rebuilt, the vendor tables are empty again
    manifest.con.execute("UPDATE rows_final SET vendor_id = 'v1'")  # as if only the ids survived
    with pytest.raises(ExportError, match="not recorded its scope"):
        export_all(manifest.con, tmp_path, NAMES)


def test_payment_sources_trace_each_payment_to_its_files(manifest, tmp_path):
    build(manifest)
    files = export_all(manifest.con, tmp_path, NAMES)
    assert files["payment_sources"][1] == 6  # 3 + 3 links
    got = duckdb.sql(
        f"SELECT p.check_number, count(*), min(s.url), min(s.page) "
        f"FROM '{files['payments'][0]}' p JOIN '{files['payment_sources'][0]}' s "
        f"ON s.row_id = p.row_id AND s.extract_method = p.extract_method "
        f"GROUP BY p.check_number ORDER BY 1"
    ).fetchall()
    assert got == [
        ("1", 1, "https://x/f1.pdf", 1),
        ("2", 2, "https://x/f1.pdf", 1),
        ("3", 2, "https://x/f1.pdf", 1),
        ("4", 1, "https://x/f2.pdf", 1),
    ]


def test_vendor_tables_are_exported(manifest, tmp_path):
    build(manifest)
    files = export_all(manifest.con, tmp_path, NAMES)
    assert {n: c for n, (_, c) in files.items()} == {
        "payments": 4, "payment_sources": 6, "vendors": 1, "vendor_aliases": 1,
        "vendor_review_pairs": 0,
    }  # fmt: skip
    v = read(files["vendors"][0]).fetchall()[0]
    assert v[2] == "ACME PAVING" and v[5] == Decimal("40.00")


def test_unmatched_rows_stop_the_export(manifest, tmp_path):
    build(manifest, matched=False)
    with pytest.raises(ExportError, match="4 of 4 rows.*crp match"):
        export_all(manifest.con, tmp_path, NAMES)
    assert not list(tmp_path.glob("*"))  # nothing half written
    with pytest.raises(ExportError, match="crp match"):
        check_ready(manifest.con)


def test_empty_rows_final_stops_the_export(manifest, tmp_path):
    with pytest.raises(ExportError, match="crp finalize"):
        export_all(manifest.con, tmp_path, NAMES)


def test_parquet_files_have_the_declared_types(manifest, tmp_path):
    build(manifest)
    files = export_all(manifest.con, tmp_path, NAMES)
    expected = {
        "STRING": "VARCHAR", "DATE": "DATE", "NUMERIC": "DECIMAL(18,2)",
        "INT64": "BIGINT", "FLOAT64": "DOUBLE",
    }  # fmt: skip
    for name, columns in TABLES.items():
        got = duckdb.sql(f"DESCRIBE SELECT * FROM '{files[name][0]}'").fetchall()
        assert [(r[0], r[1]) for r in got] == [(c, expected[t]) for c, t in columns]


def test_csv_format_writes_csv_and_removes_stale_parquet(manifest, tmp_path):
    build(manifest)
    export_all(manifest.con, tmp_path, NAMES)
    assert (tmp_path / "payments.parquet").exists()
    files = export_all(manifest.con, tmp_path, NAMES, "csv")
    assert not list(tmp_path.glob("*.parquet"))
    assert sorted(p.name for p in tmp_path.glob("*.csv")) == sorted(f"{n}.csv" for n in TABLES)
    with files["payments"][0].open() as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 4 and files["payments"][1] == 4
    assert list(rows[0]) == [c for c, _ in TABLES["payments"]]
    assert sorted(r["amount"] for r in rows) == ["10.00"] * 4


def test_unknown_format_is_refused(manifest, tmp_path):
    build(manifest)
    with pytest.raises(ExportError, match="parquet or csv"):
        export_all(manifest.con, tmp_path, NAMES, "xlsx")


def test_export_is_deterministic(manifest, tmp_path):
    build(manifest)
    export_all(manifest.con, tmp_path / "a", NAMES)
    export_all(manifest.con, tmp_path / "b", NAMES)
    for n in TABLES:
        assert (tmp_path / "a" / f"{n}.parquet").read_bytes() == (
            tmp_path / "b" / f"{n}.parquet"
        ).read_bytes()


# ---- the commands -----------------------------------------------------------------------------


def seed_db(tmp_path, monkeypatch, matched=True):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CONTACT_EMAIL", raising=False)
    (tmp_path / "agencies.csv").write_text("agency_id,name,aliases\na1,Agency One,\n")
    (tmp_path / "data").mkdir()
    m = Manifest("data/state.duckdb")
    build(m, matched)
    m.close()


def test_cli_export_defaults_to_parquet(tmp_path, monkeypatch):
    seed_db(tmp_path, monkeypatch)
    out = CliRunner().invoke(app, ["export"])
    assert out.exit_code == 0, out.output
    assert "payments.parquet: 4 rows" in out.output
    assert "vendor_scope=agency" in out.output
    assert (tmp_path / "data/export/vendor_review_pairs.parquet").exists()


def test_cli_export_csv(tmp_path, monkeypatch):
    seed_db(tmp_path, monkeypatch)
    out = CliRunner().invoke(app, ["export", "--format", "csv"])
    assert out.exit_code == 0, out.output
    assert "payments.csv: 4 rows" in out.output
    assert not list((tmp_path / "data/export").glob("*.parquet"))
    assert CliRunner().invoke(app, ["export", "--format", "xlsx"]).exit_code == 2


def test_cli_export_stops_when_vendors_are_not_matched(tmp_path, monkeypatch):
    seed_db(tmp_path, monkeypatch, matched=False)
    out = CliRunner().invoke(app, ["export"])
    assert out.exit_code == 2 and "crp match" in out.output
