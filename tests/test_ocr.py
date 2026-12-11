"""OCR: tesseract word boxes become lines, and the text method's layout code reads them."""

import shutil
from decimal import Decimal
from pathlib import Path

import pytest
from fixtures import make_pdfs as fx
from fixtures.helpers import add_file, count, status

from crp.extract.ocr import extract_pdf_ocr, ocr_lines
from crp.extract.quality import assess
from crp.extract.runner import run_ocr, run_text
from crp.extract.text_pdf import extract_pdf
from crp.manifest import Manifest

pytestmark = pytest.mark.skipif(
    not (shutil.which("tesseract") and shutil.which("pdftoppm")),
    reason="needs tesseract and poppler (pdftoppm)",
)
D = Decimal
REAL = Path(__file__).parent / "fixtures" / "real"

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


def ocr(tmp_path, doc, **kwargs):
    path = fx.write_pdf(tmp_path / "scan.pdf", doc)
    return extract_pdf_ocr(path, "a1", "sha-scan", **kwargs)


def test_clean_scan_is_read_back_exactly(tmp_path):
    result = ocr(tmp_path, fx.SCAN_CLEAN)
    assert triples(result) == TRUTH
    assert {r.extract_method for r in result.rows} == {"ocr"}
    assert result.method == "ocr" and result.rejects == []
    assert result.printed_total == D(fx.SCAN_TOTAL)
    assert (result.pages, result.pages_extracted, result.scanned_pages) == (1, 1, [])
    assert assess(result) == ("done", None)


def test_records_dpi_and_seconds_per_page(tmp_path):
    result = ocr(tmp_path, fx.SCAN_CLEAN, dpi=200)
    [(page, dpi, seconds)] = result.page_stats
    assert (page, dpi) == (1, 200)
    assert seconds > 0


def test_slightly_rotated_scan_is_still_read(tmp_path):
    result = ocr(tmp_path, [fx.ScanPage(fx.SCAN_LINES, rotate=1.5)])
    assert triples(result) == TRUTH


def test_word_boxes_are_in_points_and_grouped_into_lines(tmp_path):
    from pdf2image import convert_from_path

    path = fx.write_pdf(tmp_path / "scan.pdf", fx.SCAN_CLEAN)
    image = convert_from_path(path, dpi=300)[0]
    lines = ocr_lines(image, 300)
    first = next(ln for ln in lines if "60001" in ln.text)
    assert first.text.split()[:2] == ["06/03/2024", "60001"]
    # The picture starts 150 px (36 pt) from the left; the page is 595 pt wide.
    assert 30 < first.words[0].x0 < 45
    assert all(0 <= w.x0 < w.x1 < 600 for ln in lines for w in ln.words)
    assert [w.x0 for w in first.words] == sorted(w.x0 for w in first.words)


def test_text_pages_are_read_too_so_the_methods_can_be_compared(tmp_path):
    pages = [*fx.SCANNED[:1], fx.ScanPage(fx.SCAN_LINES)]  # page 1 has text, page 2 is a scan
    result = ocr(tmp_path, pages)
    assert result.pages_extracted == 2
    assert {r.page for r in result.rows} == {1, 2}


MIXED_HEAD = [
    "COUNTY OF EXAMPLE CHECK REGISTER",
    fx.HEADER,
    ("06/03/2024", "60001", "ALPHA PLUMBING", "$500.00"),
    ("06/04/2024", "60002", "BETA ELECTRIC", "$1,200.00"),
]
MIXED_SCAN = [
    "COUNTY OF EXAMPLE CHECK REGISTER",
    fx.HEADER,
    "06/05/2024 60003 GAMMA PAVING $2,000.00",
    "06/06/2024 60004 DELTA SUPPLY COMPANY $75.50",
]


@pytest.mark.parametrize("total_on", ["scanned page", "text page"])
def test_a_text_plus_scan_file_is_verified_by_the_ocr_read(manifest, tmp_path, total_on):
    """Page 1 has a text layer, page 2 is a picture. Text reads page 1 only and is partial; OCR
    reads both pages and reconciles with the printed total, so finalize takes it, verified
    (decision 37), with no per-page mixing of methods."""
    from crp.finalize import finalize

    total = "Grand Total $3,775.50"
    head = [*MIXED_HEAD, total] if total_on == "text page" else MIXED_HEAD
    scan = fx.ScanPage([*MIXED_SCAN, total] if total_on == "scanned page" else MIXED_SCAN)
    sha = add_file(manifest, tmp_path, "mixed.pdf", [head, scan])
    run_text(manifest)
    assert status(manifest, sha) == "partial"
    assert count(manifest, "rows_extracted") == 2  # the two text rows
    run_ocr(manifest)
    assert status(manifest, sha, "ocr_status") == "done"
    finalize(manifest.con)
    got = manifest.con.execute(
        "SELECT check_number, extract_method, final_status FROM rows_final ORDER BY 1"
    ).fetchall()
    assert got == [(c, "ocr", "verified") for c in ("60001", "60002", "60003", "60004")]


def test_pages_option_reads_a_sample(tmp_path):
    result = ocr(tmp_path, [fx.ScanPage(fx.SCAN_LINES)] * 3, pages={2})
    assert {r.page for r in result.rows} == {2} and result.pages_extracted == 1
    assert assess(result) == ("partial", "sampled 1 of 3 pages")


def test_potter_detail_page_rendered_and_ocrd_reads_through_the_layout_profile(tmp_path):
    """A rendered vector page (not a true scan): the page is rasterised and OCR'd."""
    from pdf2image import convert_from_path

    src = REAL / "potter_p7_detail.pdf"
    text = extract_pdf(src, "a1", "sha")
    assert text.layout == "potter_check_register" and text.rows
    # Re-wrap the picture as a PDF with no text layer.
    from PIL import Image  # noqa: F401

    image = convert_from_path(src, dpi=300)[0].convert("L")
    pic = tmp_path / "potter.png"
    image.save(pic, dpi=(300, 300))
    from reportlab.pdfgen import canvas

    out = tmp_path / "potter_scan.pdf"
    w, h = image.size
    c = canvas.Canvas(str(out), pagesize=(w * 72 / 300, h * 72 / 300))
    c.drawImage(str(pic), 0, 0, width=w * 72 / 300, height=h * 72 / 300)
    c.save()
    result = extract_pdf_ocr(out, "a1", "sha-ocr")
    assert result.layout == "potter_check_register"  # found from the OCR'd header row
    assert len(result.rows) >= 0.95 * len(text.rows)
    want = {(r.check_number, r.payment_date, r.amount) for r in text.rows}
    got = {(r.check_number, r.payment_date, r.amount) for r in result.rows}
    assert len(want & got) >= 0.95 * len(want)
    assert {r.account_name for r in result.rows} <= {r.account_name for r in text.rows} | {None}


def test_run_ocr_stages_rows_page_stats_and_status(manifest, tmp_path):
    sha = add_file(manifest, tmp_path, "scan.pdf", fx.SCAN_CLEAN)
    run_text(manifest)  # nothing to read: the page is a scan
    assert status(manifest, sha) == "partial"
    summary = run_ocr(manifest, dpi=200)
    assert (summary.files, summary.pages, summary.rows) == (1, 1, 5)
    assert status(manifest, sha, "ocr_status") == "done"
    assert status(manifest, sha) == "partial"  # the text status is untouched
    assert manifest.con.execute("SELECT dpi FROM ocr_pages").fetchall() == [(200,)]
    method, pages_extracted, total = manifest.con.execute(
        "SELECT extract_method, pages_extracted, printed_total FROM file_extracts "
        "WHERE extract_method = 'ocr'"
    ).fetchone()
    assert (method, pages_extracted, total) == ("ocr", 1, D(fx.SCAN_TOTAL))
    assert manifest.con.execute(
        "SELECT page, seq FROM row_sources WHERE extract_method = 'ocr' ORDER BY seq"
    ).fetchall() == [(1, i) for i in range(5)]


def test_run_ocr_only_takes_files_the_text_method_doubted_unless_forced(manifest, tmp_path):
    clean = add_file(manifest, tmp_path, "clean.pdf", fx.CLEAN, url="http://x/c.pdf")
    scan = add_file(manifest, tmp_path, "scan.pdf", fx.SCANNED, url="http://x/s.pdf")
    run_text(manifest)
    assert status(manifest, clean) == "done" and status(manifest, scan) == "partial"
    assert run_ocr(manifest).files == 1
    assert status(manifest, clean, "ocr_status") is None
    assert status(manifest, scan, "ocr_status") is not None
    assert run_ocr(manifest).files == 0  # its ocr_status is set
    run_ocr(manifest, force=True)
    assert status(manifest, clean, "ocr_status") == "done"


def test_run_ocr_skips_skipped_and_duplicate_files_even_when_forced(manifest, tmp_path):
    sha = add_file(manifest, tmp_path, "scan.pdf", fx.SCAN_CLEAN)
    manifest.set_status("http://x/register.pdf", sha, "extract_status", "skipped", "why")
    assert run_ocr(manifest, force=True).files == 0
    manifest.set_status("http://x/register.pdf", sha, "extract_status", "duplicate", "why")
    assert run_ocr(manifest, force=True).files == 0


def test_run_ocr_is_idempotent_and_does_not_touch_text_rows(manifest, tmp_path):
    add_file(manifest, tmp_path, "scan.pdf", fx.SCANNED)  # page 1 text, page 2 a picture
    run_text(manifest)
    text_rows = count(manifest, "rows_extracted")
    run_ocr(manifest)
    after_first = count(manifest, "rows_extracted")
    run_ocr(manifest, force=True)
    assert count(manifest, "rows_extracted") == after_first
    assert after_first > text_rows
    methods = manifest.con.execute(
        "SELECT extract_method FROM rows_extracted GROUP BY 1 ORDER BY 1"
    ).fetchall()
    assert methods == [("ocr",), ("text",)]
    assert count(manifest, "ocr_pages") == 2


def test_ocr_without_the_extra_names_it(monkeypatch):
    import sys

    from crp.extract import ocr as ocr_module

    monkeypatch.setitem(sys.modules, "pytesseract", None)
    with pytest.raises(SystemExit, match="--extra ocr"):
        ocr_module.require_ocr()


def test_cli_extract_ocr(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from crp.cli import app

    monkeypatch.chdir(tmp_path)
    m = Manifest("data/state.duckdb")
    add_file(m, tmp_path, "scan.pdf", fx.SCAN_CLEAN)
    m.close()
    assert CliRunner().invoke(app, ["extract", "--method", "text"]).exit_code == 0
    out = CliRunner().invoke(app, ["extract", "--method", "ocr", "--dpi", "200"])
    assert out.exit_code == 0, out.output
    assert "method=ocr" in out.output and "rows=5" in out.output
