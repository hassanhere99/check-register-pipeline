"""OCR: render a page, let tesseract find the words and their boxes, then parse as usual.

Tesseract's word boxes are turned into the same `Line`s that pdfplumber gives for a text page
(decision 37). Everything after that is the text method's code: layout detection from the
header row, column splitting, the money and date rules. A difference between the two methods
is then a difference in what was read, not in the rules.

pdf2image and pytesseract belong to the `ocr` extra and are imported only when OCR runs.
"""

import time
from dataclasses import dataclass, field
from pathlib import Path

import pdfplumber

from crp.extract.layouts import Line, Word
from crp.extract.text_pdf import (
    HYPHENS,
    LINE_TOLERANCE,
    FileResult,
    extract_lines,
)

METHOD = "ocr"
DEFAULT_DPI = 300
# --psm 6 = "one uniform block of text". The default (3) tries to find columns and can read a
# register's columns one after another instead of line by line.
TESSERACT_CONFIG = "--psm 6"
EXTRA_HINT = "OCR needs the 'ocr' extra and the tesseract program: uv sync --extra ocr"


@dataclass
class OcrResult(FileResult):
    page_stats: list[tuple[int, int, float]] = field(default_factory=list)  # page, dpi, seconds


def _imports():
    """The optional modules, or a clear stop that names the extra."""
    try:
        import pytesseract
        from pdf2image import convert_from_path
    except ImportError as e:
        raise SystemExit(f"{EXTRA_HINT} ({e})") from None
    return pytesseract, convert_from_path


def require_ocr() -> None:
    """Fail before any file is touched when OCR cannot run."""
    pytesseract, _ = _imports()
    try:
        pytesseract.get_tesseract_version()
    except pytesseract.TesseractNotFoundError:
        raise SystemExit(f"{EXTRA_HINT} (tesseract was not found on PATH)") from None


def ocr_lines(image, dpi: int) -> list[Line]:
    """One page image to lines. Positions are in PDF points (pixels * 72 / dpi).

    Words are grouped by the line numbers tesseract gives them, not by their height alone: on a
    crooked scan the two ends of one line differ by more than any fixed tolerance. Groups that
    tesseract split but that sit on the same row (within LINE_TOLERANCE, no overlap in x) are
    then joined, as the text method does for words on one baseline.
    """
    pytesseract, _ = _imports()
    data = pytesseract.image_to_data(
        image, config=TESSERACT_CONFIG, output_type=pytesseract.Output.DICT
    )
    scale = 72 / dpi
    groups: dict[tuple[int, int, int], list[tuple[float, Word]]] = {}
    for i, text in enumerate(data["text"]):
        text = str(text).strip()
        if not text or float(data["conf"][i]) < 0:  # conf -1 marks a layout block, not a word
            continue
        x0 = data["left"][i] * scale
        word = Word(text.translate(HYPHENS), x0, x0 + data["width"][i] * scale)
        key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
        groups.setdefault(key, []).append((data["top"][i] * scale, word))
    rows: list[tuple[float, list[Word]]] = []
    for members in groups.values():
        tops = sorted(t for t, _ in members)
        rows.append((tops[len(tops) // 2], [w for _, w in members]))
    rows.sort(key=lambda r: r[0])
    merged: list[tuple[float, list[Word]]] = []
    for top, words in rows:
        if merged and abs(top - merged[-1][0]) <= LINE_TOLERANCE and not _overlap(
            merged[-1][1], words
        ):
            merged[-1][1].extend(words)
        else:
            merged.append((top, list(words)))
    return [Line(sorted(ws, key=lambda w: w.x0)) for _, ws in merged]


def _overlap(a: list[Word], b: list[Word]) -> bool:
    return any(x.x0 < y.x1 and y.x0 < x.x1 for x in a for y in b)


def extract_pdf_ocr(
    path: Path,
    agency_id: str,
    sha256: str,
    layout: str | None = None,
    dpi: int = DEFAULT_DPI,
    pages: set[int] | None = None,
) -> OcrResult:
    """OCR the whole file (or just `pages`) and parse it with the layout profiles."""
    _, convert_from_path = _imports()
    with pdfplumber.open(path) as pdf:
        page_count = len(pdf.pages)
    stats: list[tuple[int, int, float]] = []

    def lines_for_page(page_no: int) -> list[Line]:
        # One page at a time: a 300 dpi A4 image is about 26 MB as RGB.
        image = convert_from_path(path, dpi=dpi, first_page=page_no, last_page=page_no)[0]
        started = time.perf_counter()
        lines = ocr_lines(image, dpi)
        stats.append((page_no, dpi, time.perf_counter() - started))
        return lines

    base = extract_lines(
        page_count, lines_for_page, agency_id, sha256, layout, method=METHOD, pages=pages
    )
    result = OcrResult(**base.__dict__)
    result.page_stats = sorted(stats)  # each page is read once: extract_lines caches it
    return result
