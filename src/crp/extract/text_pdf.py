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

DATE_AT_START = re.compile(r"^\s*(\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})(?=\s|$)")
MONEY = re.compile(r"^[(-]*\$?-?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}\)?-?$")
CHECK_NUMBER = re.compile(r"^\d{4,}$")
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
    if "-" in text:
        return datetime.strptime(text, "%Y-%m-%d").date()
    year = text.rsplit("/", 1)[1]
    return datetime.strptime(text, "%m/%d/%Y" if len(year) == 4 else "%m/%d/%y").date()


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


@dataclass
class FileResult:
    rows: list[ExtractedRow] = field(default_factory=list)
    rejects: list[RejectedRow] = field(default_factory=list)
    pages: int = 0
    scanned_pages: list[int] = field(default_factory=list)
    printed_total: Decimal | None = None  # for PR 3 to check the row sum against


def parse_page_text(text: str, page_no: int, result: FileResult, agency_id: str, sha256: str):
    """Turn one page of text into drafts. Rejects and the grand total go into result."""
    drafts: list[_Draft] = []
    prev: _Draft | None = None  # the row a wrapped line would belong to

    def reject(line: str, reason: str):
        result.rejects.append(
            RejectedRow(
                agency_id=agency_id, source_sha256=sha256, page=page_no,
                raw_line=line.strip(), reason=reason, extract_method=METHOD,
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
            elif prev:
                prev.vendor += " " + line.strip()  # wrapped vendor name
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
        rest = tokens[1:last]
        check = ""
        if rest and CHECK_NUMBER.match(rest[0]):
            check, rest = rest[0], rest[1:]
        vendor = " ".join(rest).rstrip(" $")
        if not vendor:
            reject(line, "no vendor found")
            continue
        prev = _Draft(
            page=page_no, raw_line=line.strip(), payment_date=payment_date,
            check_number=check, vendor=vendor, amount=parse_money(tokens[last]),
            description=" ".join(tokens[last + 1 :]) or None,
        )  # fmt: skip
        drafts.append(prev)
    return drafts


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
            for d in parse_page_text(text, page_no, result, agency_id, sha256):
                row = ExtractedRow(
                    agency_id=agency_id, source_sha256=sha256, page=d.page,
                    payment_date=d.payment_date, check_number=d.check_number,
                    vendor_name=d.vendor, amount=d.amount, description=d.description,
                    extract_method=METHOD,
                )  # fmt: skip
                n = seen[row.row_id] = seen.get(row.row_id, 0) + 1
                if n > 1:  # same key again inside one file: a second payment, see decision 18
                    row.row_id = make_row_id(
                        agency_id, d.check_number, d.payment_date, d.amount, occurrence=n
                    )
                result.rows.append(row)
    return result
