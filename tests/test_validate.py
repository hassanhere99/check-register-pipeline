import shutil
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fixtures import make_pdfs as fx
from fixtures.helpers import add_file

from crp.extract.runner import run_ocr
from crp.models import ExtractedRow, make_row_id
from crp.staging import Staging
from crp.validate import Rules, summarize, validate_all

D = Decimal


def mk(check="10001", amount="100.00", vendor="ACME", when=date(2024, 3, 1), method="text", **kw):
    return ExtractedRow(
        agency_id="a1", source_sha256="f1", page=1, payment_date=when, check_number=check,
        vendor_name=vendor, amount=D(amount), extract_method=method, **kw,
    )  # fmt: skip


def stage(manifest, rows, *, total=None, method="text", pages=1, extracted=None, sha="f1"):
    for r in rows:
        r.source_sha256 = sha
    Staging(manifest.con).replace_file(
        sha, method, rows, [], pages=pages, scanned_pages=0, printed_total=total,
        pages_extracted=extracted,
    )  # fmt: skip


def results(manifest, scope=None, method="text"):
    sql = (
        "SELECT check_name, passed, detail, row_id FROM validation_results WHERE extract_method = ?"
    )
    params = [method]
    if scope:
        sql += " AND scope = ?"
        params.append(scope)
    return manifest.con.execute(sql + " ORDER BY check_name", params).fetchall()


def file_check(manifest, name, method="text"):
    [hit] = [r for r in results(manifest, "file", method) if r[0] == name]
    return hit


def numbered(checks):
    return [mk(check=str(c), amount=f"{i + 1}.00") for i, c in enumerate(checks)]


# ---- total check ------------------------------------------------------------------------------


def test_sum_matches_printed_total(manifest):
    stage(
        manifest,
        [mk("10001", "100.00"), mk("10002", "50.25"), mk("10003", "-20.00")],
        total=D("130.25"),
    )
    validate_all(manifest.con)
    name, passed, detail, _ = file_check(manifest, "sum_vs_printed_total")
    assert passed and "diff=0.00" in detail


def test_sum_off_by_one_row_fails_and_records_the_difference(manifest):
    # The register printed 4 rows' worth of total, the extractor found only 3.
    stage(
        manifest,
        [mk("10001", "100.00"), mk("10002", "50.25"), mk("10003", "20.00")],
        total=D("245.25"),
    )
    validate_all(manifest.con)
    _, passed, detail, _ = file_check(manifest, "sum_vs_printed_total")
    assert not passed
    assert "sum=170.25" in detail and "diff=-75.00" in detail


def test_tolerance_is_configurable(manifest):
    stage(manifest, [mk("10001", "100.00")], total=D("100.03"))
    validate_all(manifest.con)
    assert not file_check(manifest, "sum_vs_printed_total")[1]
    validate_all(manifest.con, Rules(total_tolerance=D("0.05")))
    assert file_check(manifest, "sum_vs_printed_total")[1]


def test_total_is_not_compared_when_not_every_page_was_read(manifest):
    stage(manifest, [mk("10001", "100.00")], total=D("999.00"), pages=2, extracted=1)
    validate_all(manifest.con)
    assert "sum_vs_printed_total" not in [r[0] for r in results(manifest, "file")]
    assert any("not compared" in line for line in summarize(manifest.con))


def test_file_with_total_but_no_rows_fails(manifest):
    stage(manifest, [], total=D("500.00"))
    validate_all(manifest.con)
    assert not file_check(manifest, "sum_vs_printed_total")[1]


def test_no_printed_total_means_no_total_check(manifest):
    stage(manifest, [mk()])
    validate_all(manifest.con)
    assert "sum_vs_printed_total" not in [r[0] for r in results(manifest, "file")]


# ---- check number order -----------------------------------------------------------------------


def test_increasing_check_numbers_pass(manifest):
    stage(manifest, numbered([101, 102, 103, 105, 110, 111]))
    validate_all(manifest.con)
    _, passed, detail, _ = file_check(manifest, "check_order")
    assert passed and detail.startswith("0 of 5")


def test_shuffled_check_numbers_fail_with_the_share(manifest):
    stage(manifest, numbered([105, 101, 106, 102, 107, 103]))
    validate_all(manifest.con)
    _, passed, detail, _ = file_check(manifest, "check_order")
    assert not passed
    assert detail.startswith("3 of 5 steps go down (60.0%)")


def test_one_misread_digit_is_within_the_limit_but_visible(manifest):
    stage(manifest, numbered([101, 102, 103, 14, 105, 106, 107, 108, 109, 110, 111]))
    validate_all(manifest.con)
    _, passed, detail, _ = file_check(manifest, "check_order")
    assert passed and detail.startswith("1 of 10")


def test_check_order_ignores_ach_ids_and_small_files(manifest):
    stage(manifest, [mk("ACH9001"), mk("ACH100"), mk(""), mk("20"), mk("10")])
    validate_all(manifest.con)
    assert "check_order" not in [r[0] for r in results(manifest, "file")]


# ---- row checks -------------------------------------------------------------------------------


def row_check(manifest, row_id, name):
    [hit] = [r for r in results(manifest, "row") if r[3] == row_id and r[0] == name]
    return hit[1], hit[2]


def test_zero_amount_fails_unless_voided(manifest):
    zero, voided = mk("10001", "0.00"), mk("10002", "0.00", vendor="ACME VOID")
    stage(manifest, [zero, voided, mk("10003", "-5.00")])
    validate_all(manifest.con)
    assert row_check(manifest, zero.row_id, "amount_nonzero") == (
        False,
        "zero amount, not marked void",
    )
    assert row_check(manifest, voided.row_id, "amount_nonzero")[0]
    assert all(
        r[1]
        for r in results(manifest, "row")
        if r[0] == "amount_nonzero" and r[3] not in {zero.row_id}
    )


def test_dates_in_the_future_or_before_2000_fail(manifest):
    future = mk("10001", when=date.today() + timedelta(days=1))
    old = mk("10002", when=date(1999, 12, 31))
    edge, today = mk("10003", when=date(2000, 1, 1)), mk("10004", when=date.today())
    stage(manifest, [future, old, edge, today])
    validate_all(manifest.con)
    assert not row_check(manifest, future.row_id, "date_plausible")[0]
    assert not row_check(manifest, old.row_id, "date_plausible")[0]
    assert row_check(manifest, edge.row_id, "date_plausible")[0]
    assert row_check(manifest, today.row_id, "date_plausible")[0]


def test_date_range_is_configurable(manifest):
    r = mk("10001", when=date(2024, 6, 1))
    stage(manifest, [r])
    validate_all(manifest.con, Rules(max_date=date(2024, 5, 31)))
    assert not row_check(manifest, r.row_id, "date_plausible")[0]


def test_odd_check_number_and_digit_only_vendor_fail(manifest):
    odd, numeric_vendor, fine, ach = (
        mk("1", vendor="ACME"), mk("10002", vendor="40123"), mk("10003"), mk("ACH-0042"),
    )  # fmt: skip
    stage(manifest, [odd, numeric_vendor, fine, ach])
    validate_all(manifest.con)
    assert not row_check(manifest, odd.row_id, "check_number_pattern")[0]
    assert not row_check(manifest, numeric_vendor.row_id, "vendor_present")[0]
    assert row_check(manifest, fine.row_id, "check_number_pattern")[0]
    assert row_check(manifest, ach.row_id, "check_number_pattern")[0]


def test_identical_payments_are_flagged_as_possible_duplicates(manifest):
    first, second = mk("", "100.00", vendor="A"), mk("", "100.00", vendor="B")
    second.row_id = make_row_id("a1", "", second.payment_date, second.amount, occurrence=2)
    stage(manifest, [first, second, mk("10005")])
    validate_all(manifest.con)
    _, passed, detail, _ = file_check(manifest, "duplicate_payment_key")
    assert not passed and detail.startswith("1 rows repeat")


# ---- behaviour --------------------------------------------------------------------------------


def snapshot(manifest):
    return manifest.con.execute(
        "SELECT * FROM rows_extracted ORDER BY row_id, extract_method"
    ).fetchall()


def test_validation_never_changes_or_deletes_rows(manifest):
    bad = [mk("1", "0.00", vendor="123", when=date(1990, 1, 1)), mk("2", "5.00")]
    stage(manifest, bad, total=D("999.00"))
    before = snapshot(manifest)
    validate_all(manifest.con)
    assert snapshot(manifest) == before
    assert any(not r[1] for r in results(manifest))  # and it did flag things


def test_rerun_replaces_results_and_method_filter_leaves_other_methods(manifest):
    stage(manifest, [mk("10001")], method="text", sha="f1")
    stage(manifest, [mk("10001", method="ocr")], method="ocr", sha="f2")
    validate_all(manifest.con)
    n = len(results(manifest, method="text"))
    n_ocr = len(results(manifest, method="ocr"))
    assert n > 0 and n_ocr > 0
    validate_all(manifest.con, method="ocr")
    validate_all(manifest.con, method="ocr")
    assert (len(results(manifest, method="text")), len(results(manifest, method="ocr"))) == (
        n,
        n_ocr,
    )


def test_row_results_carry_the_row_id_and_file_results_do_not(manifest):
    r = mk("10001")
    stage(manifest, [r])
    validate_all(manifest.con)
    assert {x[3] for x in results(manifest, "row")} == {r.row_id}
    assert {x[3] for x in results(manifest, "file")} == {None}


def test_summary_is_per_method(manifest):
    stage(manifest, [mk("10001", "0.00")], method="text", sha="f1")
    stage(manifest, [mk("10001", method="ocr")], method="ocr", sha="f2")
    validate_all(manifest.con)
    text = "\n".join(summarize(manifest.con))
    assert "method=text rows=1" in text and "method=ocr rows=1" in text
    assert "amount_nonzero" in text and "passed 0/1  <- 1 flagged" in text
    assert "method=ocr" not in "\n".join(summarize(manifest.con, "text"))


@pytest.mark.skipif(not shutil.which("tesseract"), reason="needs tesseract")
def test_a_bad_ocr_render_fails_the_total_check_end_to_end(manifest, tmp_path):
    add_file(manifest, tmp_path, "scan.pdf", fx.SCAN_CLEAN)
    run_ocr(manifest, dpi=300)
    validate_all(manifest.con)
    assert file_check(manifest, "sum_vs_printed_total", "ocr")[1]  # clean scan adds up
    run_ocr(manifest, dpi=70, force=True)
    validate_all(manifest.con)
    assert not file_check(manifest, "sum_vs_printed_total", "ocr")[1]


def test_cli_validate(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from crp.cli import app
    from crp.manifest import Manifest

    monkeypatch.chdir(tmp_path)
    m = Manifest("data/state.duckdb")
    stage(m, [mk("10001", "0.00")])
    m.close()
    out = CliRunner().invoke(app, ["validate", "--method", "text"])
    assert out.exit_code == 0, out.output
    assert "method=text rows=1" in out.output and "<- 1 flagged" in out.output
    assert CliRunner().invoke(app, ["validate", "--method", "magic"]).exit_code == 2
    assert CliRunner().invoke(app, ["validate", "--min-date", "not-a-date"]).exit_code == 2


# ---- year-to-date files: each file is checked against its own rows ----------------------------


def ytd_page(rows, total):
    return [["COUNTY OF EXAMPLE YTD", fx.HEADER, *rows, f"Grand Total  {total}"]]


YTD1 = ytd_page(fx.CLEAN_ROWS[:3], "$126,323.66")
YTD2 = ytd_page(fx.CLEAN_ROWS, "$130,683.66")


def ytd_sum_results(manifest):
    return {
        sha: passed
        for sha, passed in manifest.con.execute(
            "SELECT source_sha256, passed FROM validation_results "
            "WHERE check_name = 'sum_vs_printed_total'"
        ).fetchall()
    }


def test_ytd_files_each_match_their_own_total(manifest, tmp_path):
    from crp.extract.runner import run_text

    v1 = add_file(manifest, tmp_path, "v1.pdf", YTD1, url="http://x/1.pdf")
    v2 = add_file(manifest, tmp_path, "v2.pdf", YTD2, url="http://x/2.pdf")
    run_text(manifest)
    # rows_extracted keeps the 3 shared payments once, pointing at the newer file...
    assert manifest.con.execute(
        "SELECT count(*) FROM rows_extracted WHERE source_sha256 = ?", [v1]
    ).fetchone() == (0,)
    validate_all(manifest.con)
    # ...but the older file is still checked against the rows it contained.
    assert ytd_sum_results(manifest) == {v1: True, v2: True}


def test_ytd_missing_row_in_the_newer_file_fails_only_the_newer_file(manifest, tmp_path):
    from crp.extract.runner import run_text

    v1 = add_file(manifest, tmp_path, "v1.pdf", YTD1, url="http://x/1.pdf")
    short = ytd_page([*fx.CLEAN_ROWS[:3], fx.CLEAN_ROWS[3]], "$130,683.66")  # 50.00 row gone
    v2 = add_file(manifest, tmp_path, "v2.pdf", short, url="http://x/2.pdf")
    run_text(manifest)
    validate_all(manifest.con)
    assert ytd_sum_results(manifest) == {v1: True, v2: False}
    detail = manifest.con.execute(
        "SELECT detail FROM validation_results WHERE source_sha256 = ? "
        "AND check_name = 'sum_vs_printed_total'",
        [v2],
    ).fetchone()[0]
    assert "diff=-50.00" in detail


def test_check_order_uses_the_files_own_row_order(manifest):
    stage(manifest, numbered([101, 102, 103, 104, 105, 106]), sha="old")
    # The newer file re-lists the first three rows, then goes out of order.
    stage(manifest, numbered([101, 102, 103, 99, 98, 97, 96]), sha="new")
    validate_all(manifest.con)
    detail = dict(
        manifest.con.execute(
            "SELECT source_sha256, detail FROM validation_results WHERE check_name = 'check_order'"
        ).fetchall()
    )
    assert detail["old"].startswith("0 of 5")
    assert detail["new"].startswith("4 of 6")
