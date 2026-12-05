import shutil
from decimal import Decimal

import pytest
from fixtures import make_pdfs as fx
from fixtures.helpers import add_file, count, status

from crp.extract.ocr import extract_pdf_ocr
from crp.extract.runner import run_ocr, run_text
from crp.manifest import Manifest

pytestmark = pytest.mark.skipif(
    not (shutil.which("tesseract") and shutil.which("pdftoppm")),
    reason="needs tesseract and poppler (pdftoppm)",
)
D = Decimal

# What fx.SCAN_LINES says, as (check, vendor, amount).
TRUTH = [
    ("60001", "ALPHA PLUMBING", D("500.00")),
    ("60002", "BETA ELECTRIC", D("1200.00")),
    ("60003", "GAMMA PAVING", D("2000.00")),
    ("60004", "DELTA SUPPLY COMPANY", D("75.50")),
    ("60005", "SMITH & SONS CONSTRUCTION LLC", D("12345.67")),
]


def triples(result):
    return [(r.check_number, r.vendor_name, r.amount) for r in result.rows]


def ocr(tmp_path, pages, **kwargs):
    path = fx.write_pdf(tmp_path / "scan.pdf", pages)
    return extract_pdf_ocr(path, "a1", "sha-scan", **kwargs)


def test_clean_scan_is_read_back_exactly(tmp_path):
    result = ocr(tmp_path, fx.SCAN_CLEAN)
    assert triples(result) == TRUTH
    assert {r.extract_method for r in result.rows} == {"ocr"}
    assert result.rejects == []
    assert result.printed_total == D(fx.SCAN_TOTAL)
    assert result.ocr_pages == [1] and result.scanned_pages == [1]


def test_records_dpi_and_seconds_per_page(tmp_path):
    result = ocr(tmp_path, fx.SCAN_CLEAN, dpi=200)
    [(page, dpi, seconds)] = result.page_stats
    assert (page, dpi) == (1, 200)
    assert seconds > 0


def test_slightly_rotated_scan_is_still_read(tmp_path):
    result = ocr(tmp_path, [fx.ScanPage(fx.SCAN_LINES, rotate=1.5)])
    assert triples(result) == TRUTH


def test_speckle_noise_may_add_junk_to_the_description_but_not_change_the_money(tmp_path):
    result = ocr(tmp_path, [fx.ScanPage(fx.SCAN_LINES, noise=0.01)], dpi=150)
    assert triples(result) == TRUTH


def test_text_pages_are_not_ocrd_unless_asked(tmp_path):
    pages = [*fx.SCANNED[:1], fx.ScanPage(fx.SCAN_LINES)]  # page 1 has text, page 2 is a scan
    assert ocr(tmp_path, pages).ocr_pages == [2]
    both = ocr(tmp_path, pages, all_pages=True)
    assert both.ocr_pages == [1, 2]
    # The text page goes through the same parser, so its rows are there too.
    assert [r.check_number for r in both.rows if r.page == 1] == ["40001", "40002"]


def test_bad_render_is_flagged_not_silently_wrong(tmp_path):
    bad = ocr(tmp_path, fx.SCAN_CLEAN, dpi=70)  # text is ~10 px tall: tesseract starts guessing
    assert triples(bad) != TRUTH
    # A misread line must land in rejects, or the rows must stop adding up to the printed total
    # (that is the check validate.py runs). Both missing would be a silent wrong answer.
    total_off = sum(r.amount for r in bad.rows) != bad.printed_total
    assert bad.rejects or total_off
    # Every row it did keep must match the truth, or the total gives it away.
    wrong_rows = [t for t in triples(bad) if t not in TRUTH]
    assert not wrong_rows or total_off


def test_run_ocr_stages_rows_page_stats_and_status(manifest, tmp_path):
    sha = add_file(manifest, tmp_path, "scan.pdf", fx.SCAN_CLEAN)
    summary = run_ocr(manifest, dpi=200)
    assert (summary.files, summary.pages_read, summary.rows) == (1, 1, 5)
    assert status(manifest, sha, "ocr_status") == "done"
    assert status(manifest, sha) is None  # the text status is untouched
    assert manifest.con.execute("SELECT dpi FROM ocr_pages").fetchall() == [(200,)]
    method, pages_extracted, total = manifest.con.execute(
        "SELECT extract_method, pages_extracted, printed_total FROM file_extracts"
    ).fetchone()
    assert (method, pages_extracted, total) == ("ocr", 1, D(fx.SCAN_TOTAL))


def test_run_ocr_is_idempotent_and_does_not_touch_text_rows(manifest, tmp_path):
    add_file(manifest, tmp_path, "scan.pdf", fx.SCANNED)  # page 1 text, page 2 scan
    run_text(manifest)
    text_rows = count(manifest, "rows_extracted")
    run_ocr(manifest)
    after_first = count(manifest, "rows_extracted")
    assert run_ocr(manifest).files == 0  # status is set, nothing to do
    run_ocr(manifest, force=True)
    assert count(manifest, "rows_extracted") == after_first
    assert after_first > text_rows
    methods = manifest.con.execute(
        "SELECT extract_method, count(*) FROM rows_extracted GROUP BY 1 ORDER BY 1"
    ).fetchall()
    assert [m for m, _ in methods] == ["ocr", "text"]
    assert count(manifest, "ocr_pages") == 1


def test_file_without_scanned_pages_is_skipped_unless_all_pages(manifest, tmp_path):
    sha = add_file(manifest, tmp_path, "clean.pdf", fx.CLEAN)
    run_ocr(manifest)
    assert status(manifest, sha, "ocr_status") == "skipped"
    assert count(manifest, "rows_extracted") == 0
    summary = run_ocr(manifest, force=True, all_pages=True)
    assert status(manifest, sha, "ocr_status") == "done"
    assert summary.pages_read == 1 and summary.rows == 5


def test_cli_extract_ocr(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from crp.cli import app

    monkeypatch.chdir(tmp_path)
    m = Manifest("data/state.duckdb")
    add_file(m, tmp_path, "scan.pdf", fx.SCAN_CLEAN)
    m.close()
    out = CliRunner().invoke(app, ["extract", "--method", "ocr", "--dpi", "200"])
    assert out.exit_code == 0, out.output
    assert "rows=5" in out.output and "pages_read=1" in out.output
