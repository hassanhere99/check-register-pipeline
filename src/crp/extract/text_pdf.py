"""Rule-based extraction from PDFs that have a text layer.

The register is read as lines of text. A payment line starts with a date and ends with an
amount, with the check number and vendor in between. Every rule is a regex or a few lines of
Python, so a wrong row can be traced to the rule that produced it.
"""

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pdfplumber

from crp.models import ExtractedRow, RejectedRow, make_row_id

METHOD = "text"
MIN_CHARS = 20  # below this a page counts as scanned (an image page has 0)

MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
# 01/05/2024, 1/5/24, 2024-01-05, 01-05-2024, 5-Jan-2024, Jan 5, 2024, January 5, 2024.
# The month-name form spans several tokens, so callers must count the tokens of the match.
DATE_AT_START = re.compile(
    r"^\s*(\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}-\d{1,2}-\d{2,4}"
    rf"|\d{{1,2}}-{MONTH}-\d{{2,4}}|{MONTH}\.?\s+\d{{1,2}},?\s+\d{{4}})(?=\s|$)",
    re.I,
)
DATE_FORMATS = (
    "%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d", "%m-%d-%Y", "%m-%d-%y",
    "%d-%b-%Y", "%d-%b-%y", "%b %d %Y",
)  # fmt: skip
MAX_WRAP_LINES = 2
MONEY = re.compile(r"^[(-]*\$?-?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}\)?-?$")
# 3+ digits, or 1-4 letters then 3+ digits with an optional dash: 10234, ACH12345, EFT-0042.
CHECK_NUMBER = re.compile(r"^(?:\d{3,}|[A-Za-z]{1,4}-?\d{3,})$")
# Header lines are made only of these words. A vendor name never is.
HEADER_WORDS = {
    "date", "check", "number", "no", "no.", "num", "#", "vendor", "payee", "name", "amount",
    "description", "payment", "paid", "to", "invoice", "fund", "type", "status",
}  # fmt: skip
PAGE_FOOTER = re.compile(
    r"^\s*page\s+\d+(\s+of\s+\d+)?\s*$|^\s*(run date|printed|generated)\b", re.I
)
# A total line needs an amount too, so a wrapped vendor like "TOTAL WINE" is not mistaken for one.
ANY_TOTAL = re.compile(
    r"^\s*(?:(?:sub|grand|report|final|page|check|fund|vendor)[\s-]*)?totals?\b", re.I
)
GRAND_TOTAL = re.compile(r"^\s*(?:(?:grand|report|final)\s+total\b|totals?:?\s+\S+\s*$)", re.I)


def is_scanned(page) -> bool:
    return len(page.chars) < MIN_CHARS


def parse_date(text: str) -> date:
    """Raises ValueError for anything that is not a real calendar date."""
    # Month names are cut to three letters ("January" -> "Jan") so one %b format covers them.
    text = re.sub(r"([A-Za-z]{3})[A-Za-z]*\.?", lambda m: m.group(1).title(), text)
    text = text.replace(",", "")
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(text)


def parse_money(token: str) -> Decimal:
    """'$1,234.56', '(1,234.56)', '1,234.56-' and '-1,234.56' all parse. Negatives are voids."""
    negative = token.startswith(("(", "-")) or token.endswith("-") or "$-" in token
    value = Decimal(re.sub(r"[^\d.]", "", token))
    return -value if negative else value


@dataclass
class _Draft:
    """A row being built. The vendor can still grow if the next line is a wrap."""

    page: int
    raw_line: str
    payment_date: date
    check_number: str
    vendor: str
    amount: Decimal
    description: str | None
    wrap_lines: int = 0


@dataclass
class FileResult:
    rows: list[ExtractedRow] = field(default_factory=list)
    rejects: list[RejectedRow] = field(default_factory=list)
    pages: int = 0
    scanned_pages: list[int] = field(default_factory=list)
    printed_total: Decimal | None = None  # validate.py checks the row sum against it


def parse_page_text(
    text: str, page_no: int, result: FileResult, agency_id: str, sha256: str, method: str = METHOD
):
    """Turn one page of text into drafts. Rejects and the grand total go into result.

    The OCR method calls this too, with method="ocr", so both read lines by the same rules.
    """
    drafts: list[_Draft] = []
    prev: _Draft | None = None  # the row a wrapped line would belong to

    def reject(line: str, reason: str):
        result.rejects.append(
            RejectedRow(
                agency_id=agency_id, source_sha256=sha256, page=page_no,
                raw_line=line.strip(), reason=reason, extract_method=method,
            )
        )  # fmt: skip

    for line in text.splitlines():
        tokens = line.split()
        if not tokens:
            continue
        money_at = [i for i, t in enumerate(tokens) if MONEY.match(t)]

        if money_at and ANY_TOTAL.match(line) and not DATE_AT_START.match(line):
            if GRAND_TOTAL.match(line):
                result.printed_total = parse_money(tokens[money_at[-1]])
            prev = None
            continue
        if all(t.lower() in HEADER_WORDS for t in tokens) or PAGE_FOOTER.match(line):
            prev = None
            continue

        m = DATE_AT_START.match(line)
        if not m:
            if money_at:
                reject(line, "amount but no date")
                prev = None
            elif prev and prev.wrap_lines < MAX_WRAP_LINES:
                prev.vendor += " " + line.strip()  # wrapped vendor name
                prev.wrap_lines += 1
            elif prev:  # past the cap: more likely a heading than part of the vendor
                reject(line, "unattached text after row")
            continue

        prev = None
        try:
            payment_date = parse_date(m.group(1))
        except ValueError:
            reject(line, f"unparseable date {m.group(1)!r}")
            continue
        if not money_at:
            reject(line, "no amount found")
            continue
        last = money_at[-1]
        rest = tokens[len(m.group(1).split()) : last]
        check = ""
        # The id must be followed by a vendor token, so "3M" or a lone number is not an id.
        if len(rest) >= 2 and CHECK_NUMBER.match(rest[0]):
            check, rest = rest[0], rest[1:]
        vendor = " ".join(rest).rstrip(" $")
        if not vendor:
            reject(line, "no vendor found")
            continue
        if re.fullmatch(r"[\d\s]+", vendor):  # e.g. "10234": an id with no name after it
            reject(line, "vendor looks like an id, no vendor name")
            continue
        prev = _Draft(
            page=page_no, raw_line=line.strip(), payment_date=payment_date,
            check_number=check, vendor=vendor, amount=parse_money(tokens[last]),
            description=" ".join(tokens[last + 1 :]) or None,
        )  # fmt: skip
        drafts.append(prev)
    return drafts


def count_occurrence(row: ExtractedRow, seen: dict[str, int]) -> None:
    """Same key again inside one file: a second payment, see decision 18."""
    n = seen[row.row_id] = seen.get(row.row_id, 0) + 1
    if n > 1:
        row.row_id = make_row_id(
            row.agency_id, row.check_number, row.payment_date, row.amount, occurrence=n
        )


def drafts_to_rows(
    drafts: list[_Draft], agency_id: str, sha256: str, method: str, seen: dict[str, int]
) -> list[ExtractedRow]:
    rows = []
    for d in drafts:
        row = ExtractedRow(
            agency_id=agency_id, source_sha256=sha256, page=d.page,
            payment_date=d.payment_date, check_number=d.check_number,
            vendor_name=d.vendor, amount=d.amount, description=d.description,
            extract_method=method, wrap_lines=d.wrap_lines,
        )  # fmt: skip
        count_occurrence(row, seen)
        rows.append(row)
    return rows


def extract_pdf(path: Path, agency_id: str, sha256: str) -> FileResult:
    result = FileResult()
    seen: dict[str, int] = {}  # row_id -> how many times this file has produced it
    with pdfplumber.open(path) as pdf:
        for page_no, page in enumerate(pdf.pages, start=1):
            result.pages += 1
            if is_scanned(page):
                result.scanned_pages.append(page_no)
                continue
            text = page.extract_text() or ""
            drafts = parse_page_text(text, page_no, result, agency_id, sha256)
            result.rows += drafts_to_rows(drafts, agency_id, sha256, METHOD, seen)
    return result
