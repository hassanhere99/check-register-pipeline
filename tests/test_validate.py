"""Validation flags rows and files. It never changes a row (decision 42)."""

from datetime import date
from decimal import Decimal

import duckdb
from fixtures import make_pdfs as fx
from fixtures.helpers import add_file, count
from typer.testing import CliRunner

from crp.cli import app
from crp.extract.runner import run_text
from crp.manifest import Manifest
from crp.models import ExtractedRow
from crp.staging import Staging
from crp.validate import Rules, check_order, check_row, validate_all

D = Decimal
TODAY = date(2026, 6, 1)


def r(**kw):
    base = {
        "amount": D("10.00"), "payment_date": date(2024, 1, 5), "check_number": "10234",
        "vendor_name": "ACME", "description": None,
    }  # fmt: skip
    return {**base, **kw}


def failed(row):
    return {name for name, ok, _ in check_row(row, Rules(), TODAY) if not ok}


def test_a_clean_row_passes_everything():
    assert failed(r()) == set()


def test_each_row_check_flags_its_own_problem():
    assert failed(r(amount=D("0.00"))) == {"amount_nonzero"}
    assert failed(r(payment_date=date(1999, 12, 31))) == {"date_plausible"}
    assert failed(r(payment_date=date(2030, 1, 1))) == {"date_plausible"}
    assert failed(r(check_number="1")) == {"check_number_pattern"}
    assert failed(r(vendor_name="12345")) == {"vendor_present"}
    assert failed(r(check_number="", vendor_name="ACME")) == set()  # ACH rows have no check


def test_zero_amount_is_allowed_only_for_a_void():
    assert failed(r(amount=D("0.00"), vendor_name="ACME VOID")) == set()
    assert failed(r(amount=D("0.00"), description="Voided check")) == set()


def test_void_is_a_word_not_a_substring():
    for vendor in ("AVOIDANCE CONSULTING", "VOIDLESS INC", "ANDROID SUPPLY"):
        assert failed(r(amount=D("0.00"), vendor_name=vendor)) == {"amount_nonzero"}, vendor


def test_check_order_flags_a_file_that_goes_down_a_lot():
    rules = Rules()
    ok = check_order(["100", "101", "102", "103", "104", "105"], rules)
    assert ok[:2] == ("check_order", True)
    bad = check_order(["105", "104", "103", "102", "101", "100"], rules)
    assert bad[1] is False and "5 of 5 steps" in bad[2]
    # A few resets are normal (several funds on one register).
    assert check_order(["1000", "1001", "1002", "1003", "1004", "900", "901", "902", "903",
                        "904"], rules)[1] is True  # fmt: skip


def test_check_order_ignores_non_numbers_and_short_files():
    rules = Rules()
    assert check_order(["ACH123", "", "EFT-1", "100"], rules) is None
    assert check_order(["1", "2", "3", "4"], rules) is None  # fewer than min_numeric_checks
    assert check_order(["9", "x", "8", "7", "6", "5"], rules)[1] is False


# ---- over the staging tables ----------------------------------------------------------------


def staged(check, page=1, method="text"):
    return ExtractedRow(
        agency_id="a1", source_sha256="s", page=page, payment_date=date(2024, 1, 5),
        check_number=check, vendor_name="V" + check, amount=D("1.00"), extract_method=method,
    )  # fmt: skip


def results(con, method="text"):
    return con.execute(
        "SELECT scope, check_name, passed FROM validation_results WHERE extract_method = ? "
        "ORDER BY scope, check_name, passed",
        [method],
    ).fetchall()


def test_order_comes_from_row_sources_page_and_seq():
    con = duckdb.connect(":memory:")
    staging = Staging(con)
    rows = [staged(str(n), page=p) for p, n in [(1, 105), (1, 104), (2, 103), (2, 102), (3, 101),
                                                (3, 100)]]  # fmt: skip
    staging.replace_file("s", "text", rows, [], pages=3, scanned_pages=0, printed_total=None)
    validate_all(con)
    assert ("file", "check_order", False) in results(con)


def test_files_whose_order_is_unknown_are_skipped():
    con = duckdb.connect(":memory:")
    staging = Staging(con)
    staging.replace_file(
        "s", "text", [staged(str(n)) for n in (105, 104, 103, 102, 101, 100)], [],
        pages=1, scanned_pages=0, printed_total=None,
    )  # fmt: skip
    con.execute("UPDATE row_sources SET seq = NULL")  # linked before seq existed
    validate_all(con)
    assert [r for r in results(con) if r[0] == "file"] == []
    assert len([r for r in results(con) if r[0] == "row"]) == 24  # row checks still run


def test_no_sum_or_duplicate_key_checks_exist():
    con = duckdb.connect(":memory:")
    staging = Staging(con)
    same = [staged("10001"), staged("10001")]  # a second payment the same day: legitimate
    same[1].row_id = "other"
    staging.replace_file("s", "text", same, [], pages=1, scanned_pages=0, printed_total=D("99"))
    validate_all(con)
    names = {name for _, name, _ in results(con)}
    assert names == {"amount_nonzero", "date_plausible", "check_number_pattern", "vendor_present"}


def test_rerun_replaces_only_that_methods_results_and_changes_no_row():
    con = duckdb.connect(":memory:")
    staging = Staging(con)
    for method in ("text", "ocr"):
        staging.replace_file(
            "s", method, [staged("10001", method=method)], [], pages=1, scanned_pages=0,
            printed_total=None,
        )  # fmt: skip
    before = con.execute("SELECT * FROM rows_extracted ORDER BY ALL").fetchall()
    validate_all(con)
    first = results(con, "ocr")
    validate_all(con, method="text")
    validate_all(con, method="text")
    assert results(con, "ocr") == first and len(results(con, "text")) == 4
    assert con.execute("SELECT * FROM rows_extracted ORDER BY ALL").fetchall() == before


def test_real_text_rows_pass_and_order_is_checked_per_file(manifest, tmp_path):
    add_file(manifest, tmp_path, "clean.pdf", fx.CLEAN)
    run_text(manifest)
    validate_all(manifest.con)
    assert all(ok for *_, ok in results(manifest.con))
    assert count(manifest, "validation_results") == 20


def test_cli_validate(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    m = Manifest("data/state.duckdb")
    add_file(m, tmp_path, "clean.pdf", fx.CLEAN)
    run_text(m)
    m.close()
    runner = CliRunner()
    out = runner.invoke(app, ["validate", "--method", "text"])
    assert out.exit_code == 0, out.output
    assert "method=text rows=5" in out.output and "passed 5/5" in out.output
    assert runner.invoke(app, ["validate", "--method", "magic"]).exit_code == 2
    assert runner.invoke(app, ["validate", "--min-date", "nope"]).exit_code == 2
    assert "--tolerance" not in runner.invoke(app, ["validate", "--help"]).output
