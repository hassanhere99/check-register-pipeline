"""OCR for scanned pages: render the page, let tesseract read it, parse the text like any other.

OCR only produces text. The rows come from the same line parser the text method uses, so a
difference between the two methods in PR 4 is a difference in the text, not in the rules.
"""

import time
from dataclasses import dataclass, field
from pathlib import Path

import pdfplumber
import pytesseract
from pdf2image import convert_from_path

from crp.extract.text_pdf import FileResult, drafts_to_rows, is_scanned, parse_page_text

METHOD = "ocr"
DEFAULT_DPI = 300
# --psm 6 = "one uniform block of text". The default (3) tries to find columns and can read a
# register's columns one after another instead of line by line.
TESSERACT_CONFIG = "--psm 6"


@dataclass
class OcrResult(FileResult):
    ocr_pages: list[int] = field(default_factory=list)
    page_stats: list[tuple[int, int, float]] = field(default_factory=list)  # page, dpi, seconds


def extract_pdf_ocr(
    path: Path,
    agency_id: str,
    sha256: str,
    *,
    dpi: int = DEFAULT_DPI,
    all_pages: bool = False,
) -> OcrResult:
    """OCR the scanned pages, or every page with all_pages (to compare with the text method)."""
    result = OcrResult()
    seen: dict[str, int] = {}
    with pdfplumber.open(path) as pdf:
        for page_no, page in enumerate(pdf.pages, start=1):
            result.pages += 1
            scanned = is_scanned(page)
            if scanned:
                result.scanned_pages.append(page_no)
            if not (scanned or all_pages):
                continue
            # One page at a time: a 300 dpi A4 image is about 35 MB uncompressed.
            image = convert_from_path(path, dpi=dpi, first_page=page_no, last_page=page_no)[0]
            started = time.perf_counter()
            text = pytesseract.image_to_string(image, config=TESSERACT_CONFIG)
            result.page_stats.append((page_no, dpi, time.perf_counter() - started))
            result.ocr_pages.append(page_no)
            drafts = parse_page_text(text, page_no, result, agency_id, sha256, METHOD)
            result.rows += drafts_to_rows(drafts, agency_id, sha256, METHOD, seen)
    return result
