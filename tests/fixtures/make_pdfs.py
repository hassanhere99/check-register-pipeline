"""Synthetic check registers, built at test time. They copy the layouts the parser has to
handle, not any real agency's. A row is (date, check, vendor, amount). A plain string is drawn
at the left margin (titles, headers, totals). An ImagePage is a page with no text layer."""

import random
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

X_DATE, X_CHECK, X_VENDOR, X_AMOUNT_RIGHT = 40, 110, 175, 550
HEADER = "Date Check Number Vendor Name Amount"


@dataclass
class ImagePage:
    lines: list[str]


@dataclass
class ScanPage:
    """A full A4 page that is only a picture, like a scanner makes. The picture is 300 dpi.

    Lines are drawn as plain text, the way OCR will be asked to read them. noise is the share of
    pixels flipped to black or white, rotate is degrees (a crooked scan).
    """

    lines: list[str]
    noise: float = 0.0
    rotate: float = 0.0


SCAN_DPI = 300


def _draw_text_page(c, items):
    y = A4[1] - 50
    for item in items:
        if isinstance(item, str):
            c.drawString(X_DATE, y, item)
        else:
            date, check, vendor, amount = item
            c.drawString(X_DATE, y, date)
            c.drawString(X_CHECK, y, check)
            c.drawString(X_VENDOR, y, vendor)
            c.drawRightString(X_AMOUNT_RIGHT, y, amount)
        y -= 14


def _draw_image_page(c, page, tmp_png):
    img = Image.new("L", (900, 400), 255)
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=28)
    for i, line in enumerate(page.lines):
        draw.text((20, 20 + i * 40), line, fill=0, font=font)
    img.save(tmp_png)
    c.drawImage(str(tmp_png), 40, A4[1] - 300, width=500, height=222)


def _draw_scan_page(c, page, tmp_png):
    w, h = round(8.27 * SCAN_DPI), round(11.69 * SCAN_DPI)  # A4
    img = Image.new("L", (w, h), 255)
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=44)  # about 10.5 pt at 300 dpi
    for i, line in enumerate(page.lines):
        draw.text((150, 150 + i * 70), line, fill=0, font=font)
    if page.rotate:
        img = img.rotate(page.rotate, fillcolor=255, resample=Image.BICUBIC)
    if page.noise:
        rng = random.Random(7)  # fixed seed: the same speckles on every run
        draw = ImageDraw.Draw(img)
        for _ in range(int(w * h * page.noise)):
            draw.point((rng.randrange(w), rng.randrange(h)), fill=rng.choice((0, 255)))
    img.save(tmp_png, dpi=(SCAN_DPI, SCAN_DPI))
    c.drawImage(str(tmp_png), 0, 0, width=A4[0], height=A4[1])


def write_pdf(path: Path, pages: list) -> Path:
    c = canvas.Canvas(str(path), pagesize=A4)
    for i, page in enumerate(pages):
        if isinstance(page, ImagePage):
            _draw_image_page(c, page, path.with_suffix(f".{i}.png"))
        elif isinstance(page, ScanPage):
            _draw_scan_page(c, page, path.with_suffix(f".{i}.png"))
        else:
            _draw_text_page(c, page)
        c.showPage()
    c.save()
    return path


# (a) clean columns, no check number on one ACH row, $ and thousands separators
CLEAN_ROWS = [
    ("01/05/2024", "10234", "ACME OFFICE SUPPLY", "$1,234.56"),
    ("01/05/2024", "10235", "CITY WATER DEPARTMENT", "$89.10"),
    ("01/08/2024", "10236", "SMITH & SONS CONSTRUCTION LLC", "$125,000.00"),
    ("01/09/2024", "", "TEXAS COMPTROLLER OF PUBLIC ACCOUNTS", "$4,310.00"),
    ("01/10/2024", "10237", "J. DOE", "$50.00"),
]
CLEAN = [["COUNTY OF EXAMPLE", "CHECK REGISTER", HEADER, *CLEAN_ROWS]]

# (b) wrapped vendor names, header repeated on page 2, footers
WRAPPED = [
    [
        "EXAMPLE ISD CHECK REGISTER",
        HEADER,
        ("02/01/2024", "20001", "NORTHEAST REGIONAL EDUCATION", "$2,500.00"),
        ("", "", "SERVICE CENTER", ""),
        ("02/01/2024", "20002", "BAKER & TAYLOR", "$310.25"),
        ("02/02/2024", "20003", "INTERNATIONAL BUSINESS", "$1,000.00"),
        ("", "", "MACHINES CORPORATION", ""),
        "Page 1 of 2",
    ],
    [
        "EXAMPLE ISD CHECK REGISTER",
        HEADER,
        ("02/05/2024", "20004", "TOTAL WINE SUPPLY CO", "$75.00"),
        ("02/06/2024", "20005", "LONG ISLAND LIGHTING AND POWER", "$960.40"),
        ("", "", "COMPANY", ""),
        "Page 2 of 2",
    ],
]

# (c) voids in parentheses and with a trailing minus, subtotal, printed grand total
VOIDS = [
    [
        "CITY OF EXAMPLE PAYMENT REGISTER",
        HEADER,
        ("03/01/2024", "30001", "ALPHA PLUMBING", "$500.00"),
        ("03/02/2024", "30002", "BETA ELECTRIC", "$1,200.00"),
        ("03/04/2024", "30002", "BETA ELECTRIC VOID", "($1,200.00)"),
        ("03/05/2024", "30003", "GAMMA PAVING", "$2,000.00"),
        ("03/06/2024", "30004", "DELTA SUPPLY", "$75.50-"),
        "Subtotal  $2,500.00",
        "Grand Total  $2,500.00",
    ]
]
VOIDS_TOTAL = "2500.00"

# (d) page 1 has text, page 2 is a picture of text (a scan)
SCANNED = [
    [
        "COUNTY OF EXAMPLE CHECK REGISTER",
        HEADER,
        ("04/01/2024", "40001", "ALPHA PLUMBING", "$500.00"),
        ("04/02/2024", "40002", "BETA ELECTRIC", "$1,200.00"),
    ],
    ImagePage(["04/03/2024 40003 GAMMA PAVING $2,000.00", "04/04/2024 40004 DELTA SUPPLY $75.50"]),
]

# (e) lines that look like payments but cannot be parsed
BAD_LINES = [
    [
        "COUNTY OF EXAMPLE CHECK REGISTER",
        HEADER,
        ("05/01/2024", "50001", "ALPHA PLUMBING", "$500.00"),
        ("13/45/2024", "50002", "BAD DATE INC", "$10.00"),
        ("05/03/2024", "50003", "NO AMOUNT LLC", ""),
        ("", "", "ORPHAN VENDOR LINE", "$20.00"),
        ("05/04/2024", "50004", "DELTA SUPPLY", "$75.00"),
    ]
]

# (f) year-to-date register: the later file repeats every row of the earlier one
YTD_V1 = [["COUNTY OF EXAMPLE YTD", HEADER, *CLEAN_ROWS[:3]]]
YTD_V2 = [["COUNTY OF EXAMPLE YTD", HEADER, *CLEAN_ROWS[:3], *CLEAN_ROWS[3:]]]

# (g) a fully scanned register with a printed total. The rows add up to the total.
SCAN_LINES = [
    "COUNTY OF EXAMPLE CHECK REGISTER",
    "Date Check Number Vendor Name Amount",
    "06/03/2024 60001 ALPHA PLUMBING $500.00",
    "06/04/2024 60002 BETA ELECTRIC $1,200.00",
    "06/05/2024 60003 GAMMA PAVING $2,000.00",
    "06/06/2024 60004 DELTA SUPPLY COMPANY $75.50",
    "06/07/2024 60005 SMITH & SONS CONSTRUCTION LLC $12,345.67",
    "Grand Total $16,121.17",
]
SCAN_TOTAL = "16121.17"
SCAN_CLEAN = [ScanPage(SCAN_LINES)]
