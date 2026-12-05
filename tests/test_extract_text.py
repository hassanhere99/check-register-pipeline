from datetime import date
from decimal import Decimal

import pdfplumber
import pytest
from fixtures import make_pdfs as fx

from crp.extract.runner import run_text
from crp.extract.text_pdf import extract_pdf, is_scanned, parse_money
from crp.manifest import Manifest
from crp.models import ExtractedRow, make_row_id

D = Decimal


def extract(tmp_path, pages, name="f.pdf"):
    path = fx.write_pdf(tmp_path / name, pages)
    return extract_pdf(path, "a1", "sha-" + name)


def simple(result):
    """(date, check, vendor, amount) of each row, for readable comparisons."""
    return [(r.payment_date, r.check_number, r.vendor_name, r.amount) for r in result.rows]


def test_clean_columns(tmp_path):
    result = extract(tmp_path, fx.CLEAN)
    assert simple(result) == [
        (date(2024, 1, 5), "10234", "ACME OFFICE SUPPLY", D("1234.56")),
        (date(2024, 1, 5), "10235", "CITY WATER DEPARTMENT", D("89.10")),
        (date(2024, 1, 8), "10236", "SMITH & SONS CONSTRUCTION LLC", D("125000.00")),
        (date(2024, 1, 9), "", "TEXAS COMPTROLLER OF PUBLIC ACCOUNTS", D("4310.00")),
        (date(2024, 1, 10), "10237", "J. DOE", D("50.00")),
    ]
    assert result.rejects == []
    assert result.pages == 1
    assert all(isinstance(r.amount, Decimal) for r in result.rows)
    assert {r.page for r in result.rows} == {1}


def test_wrapped_vendors_and_repeated_header(tmp_path):
    result = extract(tmp_path, fx.WRAPPED)
    assert simple(result) == [
        (date(2024, 2, 1), "20001", "NORTHEAST REGIONAL EDUCATION SERVICE CENTER", D("2500.00")),
        (date(2024, 2, 1), "20002", "BAKER & TAYLOR", D("310.25")),
        (date(2024, 2, 2), "20003", "INTERNATIONAL BUSINESS MACHINES CORPORATION", D("1000.00")),
        (date(2024, 2, 5), "20004", "TOTAL WINE SUPPLY CO", D("75.00")),
        (date(2024, 2, 6), "20005", "LONG ISLAND LIGHTING AND POWER COMPANY", D("960.40")),
    ]
    assert [r.page for r in result.rows] == [1, 1, 1, 2, 2]
    assert result.rejects == []


def test_voids_and_printed_total(tmp_path):
    result = extract(tmp_path, fx.VOIDS)
    assert [r.amount for r in result.rows] == [
        D("500.00"), D("1200.00"), D("-1200.00"), D("2000.00"), D("-75.50"),
    ]  # fmt: skip
    assert len(result.rows) == 5  # subtotal and grand total lines are not rows
    assert result.printed_total == D(fx.VOIDS_TOTAL)
    assert result.rejects == []


def test_scanned_page_is_skipped_and_counted(tmp_path):
    path = fx.write_pdf(tmp_path / "s.pdf", fx.SCANNED)
    with pdfplumber.open(path) as pdf:
        assert [is_scanned(p) for p in pdf.pages] == [False, True]
    result = extract_pdf(path, "a1", "s")
    assert result.scanned_pages == [2]
    assert result.pages == 2
    assert [r.check_number for r in result.rows] == ["40001", "40002"]


def test_unparseable_lines_become_rejects_with_reasons(tmp_path):
    result = extract(tmp_path, fx.BAD_LINES)
    assert [r.check_number for r in result.rows] == ["50001", "50004"]
    assert [(r.reason, r.raw_line) for r in result.rejects] == [
        ("unparseable date '13/45/2024'", "13/45/2024 50002 BAD DATE INC $10.00"),
        ("no amount found", "05/03/2024 50003 NO AMOUNT LLC"),
        ("amount but no date", "ORPHAN VENDOR LINE $20.00"),
    ]
    assert {r.page for r in result.rejects} == {1}


def test_reject_does_not_glue_next_line_onto_previous_row(tmp_path):
    pages = [[
        ("01/01/2024", "10001", "GOOD CO", "$1.00"),
        ("13/45/2024", "10002", "BAD DATE INC", "$2.00"),
        ("", "", "WRAPPED PART", ""),
    ]]  # fmt: skip
    result = extract(tmp_path, pages)
    assert result.rows[0].vendor_name == "GOOD CO"


@pytest.mark.parametrize(
    "token,expected",
    [
        ("$1,234.56", "1234.56"), ("1234.56", "1234.56"), ("(1,234.56)", "-1234.56"),
        ("($5.00)", "-5.00"), ("75.50-", "-75.50"), ("-75.50", "-75.50"), ("$-3.00", "-3.00"),
    ],
)  # fmt: skip
def test_parse_money(token, expected):
    assert parse_money(token) == D(expected)


def test_amount_cannot_be_a_float():
    with pytest.raises(ValueError):
        ExtractedRow(
            agency_id="a", source_sha256="s", page=1, payment_date=date(2024, 1, 1),
            vendor_name="X", amount=1.1, extract_method="text",
        )  # fmt: skip


def test_row_id_is_stable_and_depends_on_the_key():
    a = make_row_id("a1", "100", date(2024, 1, 5), D("10.5"))
    assert a == make_row_id("a1", "100", date(2024, 1, 5), D("10.50"))
    assert a != make_row_id("a1", "101", date(2024, 1, 5), D("10.50"))
    assert a != make_row_id("a2", "100", date(2024, 1, 5), D("10.50"))
    assert a != make_row_id("a1", "100", date(2024, 1, 5), D("10.50"), occurrence=2)


def test_row_ids_are_the_same_on_every_run(tmp_path):
    first = extract(tmp_path, fx.CLEAN)
    second = extract(tmp_path, fx.CLEAN)
    assert [r.row_id for r in first.rows] == [r.row_id for r in second.rows]
    assert len({r.row_id for r in first.rows}) == 5


def test_identical_payments_in_one_file_are_both_kept(tmp_path):
    same = ("06/01/2024", "", "ACH VENDOR", "$100.00")
    result = extract(tmp_path, [[same, same]])
    assert len(result.rows) == 2
    assert len({r.row_id for r in result.rows}) == 2


# ---- staging, manifest status, overlap -----------------------------------------------------


def add_file(manifest, tmp_path, name, pages, url="http://x/register.pdf", agency="a1"):
    path = fx.write_pdf(tmp_path / name, pages)
    manifest.add(
        url=url, agency_id=agency, sha256="sha-" + name, content_type="pdf",
        size_bytes=1, etag=None, last_modified=None, raw_path=path,
    )  # fmt: skip
    return "sha-" + name


def count(manifest, table):
    return manifest.con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def status(manifest, sha):
    sql = "SELECT extract_status FROM files WHERE sha256 = ?"
    return manifest.con.execute(sql, [sha]).fetchone()[0]


def test_run_stages_rows_and_sets_status(manifest, tmp_path):
    clean = add_file(manifest, tmp_path, "clean.pdf", fx.CLEAN, url="http://x/1.pdf")
    scanned = add_file(manifest, tmp_path, "scan.pdf", fx.SCANNED, url="http://x/2.pdf")
    summary = run_text(manifest)
    assert (summary.files, summary.pages, summary.scanned_skipped) == (2, 3, 1)
    assert (summary.rows, summary.rejects, summary.failed) == (7, 0, 0)
    assert status(manifest, clean) == "done"
    assert status(manifest, scanned) == "partial"
    amount = manifest.con.execute(
        "SELECT amount FROM rows_extracted WHERE check_number = '10236'"
    ).fetchone()[0]
    assert amount == D("125000.00")


def test_printed_total_is_kept_per_file(manifest, tmp_path):
    sha = add_file(manifest, tmp_path, "v.pdf", fx.VOIDS)
    run_text(manifest)
    row = manifest.con.execute(
        "SELECT printed_total, pages, scanned_pages FROM file_extracts WHERE source_sha256 = ?",
        [sha],
    ).fetchone()
    assert row == (D(fx.VOIDS_TOTAL), 1, 0)


def test_rejects_are_staged_with_reason(manifest, tmp_path):
    add_file(manifest, tmp_path, "bad.pdf", fx.BAD_LINES)
    run_text(manifest)
    reasons = [r[0] for r in manifest.con.execute("SELECT reason FROM rows_rejected").fetchall()]
    assert len(reasons) == 3
    assert "no amount found" in reasons


def test_rerun_with_force_replaces_and_never_duplicates(manifest, tmp_path):
    add_file(manifest, tmp_path, "bad.pdf", fx.BAD_LINES)
    run_text(manifest)
    before = (count(manifest, "rows_extracted"), count(manifest, "rows_rejected"))
    assert run_text(manifest).files == 0  # status is set, nothing to do
    assert run_text(manifest, force=True).files == 1
    assert (count(manifest, "rows_extracted"), count(manifest, "rows_rejected")) == before
    assert count(manifest, "file_extracts") == 1


def test_agency_filter(manifest, tmp_path):
    add_file(manifest, tmp_path, "one.pdf", fx.CLEAN, url="http://x/1.pdf", agency="a1")
    add_file(manifest, tmp_path, "two.pdf", fx.VOIDS, url="http://x/2.pdf", agency="a2")
    assert run_text(manifest, agency="a2").files == 1
    agencies = manifest.con.execute("SELECT DISTINCT agency_id FROM rows_extracted").fetchall()
    assert agencies == [("a2",)]


def test_ytd_overlap_is_not_double_counted(manifest, tmp_path):
    url = "http://x/dallas-ytd.pdf"  # same URL, new bytes: the manifest keeps both versions
    add_file(manifest, tmp_path, "v1.pdf", fx.YTD_V1, url=url)
    add_file(manifest, tmp_path, "v2.pdf", fx.YTD_V2, url=url)
    summary = run_text(manifest)
    assert summary.rows == 3 + 5  # both files produced rows ...
    assert count(manifest, "rows_extracted") == 5  # ... but each payment is staged once
    # and re-running either file changes nothing
    run_text(manifest, force=True)
    assert count(manifest, "rows_extracted") == 5


def test_corrupt_pdf_is_marked_failed(manifest, tmp_path):
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"%PDF-1.4 this is not a pdf")
    manifest.add(
        url="http://x/bad.pdf", agency_id="a1", sha256="shabad", content_type="pdf",
        size_bytes=1, etag=None, last_modified=None, raw_path=bad,
    )  # fmt: skip
    summary = run_text(manifest)
    assert summary.failed == 1
    assert status(manifest, "shabad") == "failed"


def test_cli_extract(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from crp.cli import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CONTACT_EMAIL", "test@example.com")
    m = Manifest("data/state.duckdb")
    add_file(m, tmp_path, "clean.pdf", fx.CLEAN)
    m.close()
    out = CliRunner().invoke(app, ["extract", "--method", "text"])
    assert out.exit_code == 0
    assert "files=1" in out.output and "rows=5" in out.output
    assert CliRunner().invoke(app, ["extract", "--method", "ocr"]).exit_code == 2
