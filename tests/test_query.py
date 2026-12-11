from pathlib import Path

import pytest
from test_export import NAMES, build, seed_db
from typer.testing import CliRunner

from crp.cli import app
from crp.export import export_all
from crp.query import QueryError, connect, run_file

SQL = Path(__file__).parent.parent / "sql"


@pytest.fixture
def export_dir(manifest, tmp_path):
    build(manifest)
    export_all(manifest.con, tmp_path / "export", NAMES)
    return tmp_path / "export"


def sql(tmp_path, text):
    p = tmp_path / "q.sql"
    p.write_text(text)
    return p


def test_tables_are_views_named_like_bigquery(export_dir, tmp_path):
    con = connect(export_dir)
    out = run_file(
        con,
        sql(tmp_path, "SELECT agency_id, COUNT(*) AS payments, SUM(amount) AS total FROM payments "
                      "GROUP BY agency_id;"),
    )  # fmt: skip
    assert out[0].split() == ["agency_id", "payments", "total"]
    assert out[2].split() == ["a1", "4", "40.00"]
    assert out[-1] == "(1 rows)"


def test_the_example_files_run_on_a_tiny_export(export_dir):
    con = connect(export_dir)
    files = sorted(SQL.glob("*.sql"))
    assert len(files) >= 5
    for f in files:
        run_file(con, f)  # raises QueryError on any error
    several = run_file(con, SQL / "payments_printed_in_several_files.sql")
    assert several[-1] == "(2 rows)"  # checks 2 and 3
    by_vendor = run_file(con, SQL / "spend_by_vendor.sql")
    assert by_vendor[2].split()[-4:] == ["ACME", "PAVING", "4", "40.00"]
    # no review pairs in this data: the header still prints
    assert run_file(con, SQL / "vendor_review_pairs.sql")[-1] == "(0 rows)"


def test_csv_export_reads_back_with_types(manifest, tmp_path):
    build(manifest)
    export_all(manifest.con, tmp_path, NAMES, "csv")
    con = connect(tmp_path)
    total, first = con.execute("SELECT SUM(amount), MIN(payment_date) FROM payments").fetchone()
    assert str(total) == "40.00" and str(first) == "2024-03-01"
    # a check number that looks like a number keeps its text
    types = con.execute("SELECT typeof(check_number), typeof(n_sources) FROM payments").fetchone()
    assert types == ("VARCHAR", "BIGINT")


def test_limit_truncates_and_says_so(export_dir, tmp_path):
    out = run_file(connect(export_dir), sql(tmp_path, "SELECT row_id FROM payments"), limit=2)
    assert len(out) == 5 and out[-1] == "(4 rows, first 2 shown)"


def test_missing_export_and_bad_sql_are_clear_errors(export_dir, tmp_path):
    with pytest.raises(QueryError, match="crp export"):
        connect(tmp_path / "nothing")
    with pytest.raises(QueryError, match="q.sql"):
        run_file(connect(export_dir), sql(tmp_path, "SELECT nope FROM payments"))
    with pytest.raises(QueryError, match="No such file"):
        run_file(connect(export_dir), tmp_path / "missing.sql")


def test_cli_query(tmp_path, monkeypatch):
    seed_db(tmp_path, monkeypatch)
    assert CliRunner().invoke(app, ["export"]).exit_code == 0
    (tmp_path / "q.sql").write_text("SELECT vendor_canonical, SUM(amount) AS t FROM payments "
                                    "GROUP BY 1")
    out = CliRunner().invoke(app, ["query", "q.sql"])
    assert out.exit_code == 0, out.output
    assert "ACME PAVING" in out.output and "40.00" in out.output
    assert CliRunner().invoke(app, ["query", "nope.sql"]).exit_code == 2


def test_cli_query_before_export_says_to_export(tmp_path, monkeypatch):
    seed_db(tmp_path, monkeypatch)
    (tmp_path / "q.sql").write_text("SELECT 1")
    out = CliRunner().invoke(app, ["query", "q.sql"])
    assert out.exit_code == 2 and "crp export" in out.output
