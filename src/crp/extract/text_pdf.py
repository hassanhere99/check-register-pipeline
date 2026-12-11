"""Rule-based extraction from PDFs that have a text layer.

Each page is read as words with positions, grouped into lines. The layout of the file is found
from its header row (see layouts.py). A known layout reads each line by column. When no layout
matches, the `generic` fallback reads a line that starts with a date and holds exactly one
amount. Every rule is a regex or a few lines of Python, so a wrong row can be traced to the rule
that produced it.
"""

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

import pdfplumber

from crp.extract.layouts import (
    GENERIC,
    LAYOUTS,
    Layout,
    Line,
    Word,
    column_starts,
    find_header,
    header_here,
    split_cells,
)
from crp.extract.money import (
    DATE_AT_START,
    DATE_ONLY,
    MONEY,
    MONTH,
    MoneyError,
    parse_date,
    parse_money,
    parse_money_ex,
)
from crp.models import ExtractedRow, RejectedRow, make_row_id

__all__ = [
    "FileResult", "drafts_to_rows", "extract_lines", "extract_pdf", "is_scanned",
    "page_lines", "parse_money", "parse_page_text",
]  # fmt: skip

METHOD = "text"
VOID_REASON = "voided check (V suffix)"
MIN_CHARS = 20  # below this a page counts as scanned (an image page has 0)
DETECT_PAGES = 5  # the layout is looked for in the first pages only
LINE_TOLERANCE = 2.5  # points: words whose tops differ by less are on one line
MAX_WRAP_LINES = 2
HYPHENS = str.maketrans({"‐": "-", "‑": "-"})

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
# A report title or a date line is never part of a vendor name.
TITLE_LIKE = re.compile(
    r"\b(?:check|payment|payments|disbursement|expenditure|claims|accounts?\s+payable)\s+"
    r"(?:register|list|report|journal)\b"
    rf"|\b(?:register|report)\b.*\b(?:19|20)\d{{2}}\b|\b{MONTH}\.?\s+(?:\d{{1,2}},?\s+)?(?:19|20)\d{{2}}\b",
    re.I,
)
ANY_DATE = re.compile(
    rf"\b\d{{1,2}}/\d{{1,2}}/\d{{2,4}}\b|\b\d{{4}}-\d{{2}}-\d{{2}}\b|\b{MONTH}\.?\s+\d{{1,2}},?\s+\d{{4}}",
    re.I,
)
# A total line needs an amount too, so a wrapped vendor like "TOTAL WINE" is not mistaken for one.
ANY_TOTAL = re.compile(
    r"^\s*(?:(?:sub|grand|report|final|page|check|fund|vendor)[\s-]*)?totals?\b", re.I
)
GRAND_TOTAL = re.compile(r"^\s*(?:grand|report|final)\s+total\b", re.I)
EXPLICIT_TOTAL = re.compile(
    r"^\s*total\s+(?:check\s+amount|amount|checks?\s+(?:written|issued|paid))\b", re.I
)
PLAIN_TOTAL = re.compile(r"^\s*totals?:?\s+\S+\s*$", re.I)


def is_scanned(page) -> bool:
    return len(page.chars) < MIN_CHARS


def generic_total_rank(line: str) -> int | None:
    """None: not a total line. 0: a subtotal to skip. 1-3: a printed total, 3 the strongest."""
    if not ANY_TOTAL.match(line):
        return None
    if GRAND_TOTAL.match(line):
        return 3
    if EXPLICIT_TOTAL.match(line):
        return 2
    if PLAIN_TOTAL.match(line):
        return 1
    return 0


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
    account_number: str | None = None
    account_name: str | None = None
    fund: str | None = None
    department: str | None = None
    invoice_number: str | None = None
    flags: list[str] = field(default_factory=list)


@dataclass
class FileResult:
    rows: list[ExtractedRow] = field(default_factory=list)
    rejects: list[RejectedRow] = field(default_factory=list)
    pages: int = 0
    scanned_pages: list[int] = field(default_factory=list)
    printed_total: Decimal | None = None  # for the quality gate and the other methods
    total_rank: int = 0
    layout: str = GENERIC
    skip_reason: str | None = None  # set: recognised but deliberately not extracted
    text_sha256: str = ""  # hash of the normalised text, to find identical files
    void_lines: int = 0  # voided checks seen (kept in rows_rejected, not payments)
    void_total: Decimal = Decimal(0)
    printed_voids: Decimal | None = None  # the register's own "total checks voided"
    method: str = METHOD  # which extraction method produced this (text, ocr, llm)
    pages_extracted: int = 0  # pages that were read and parsed
    unread_pages: list[int] = field(default_factory=list)  # asked for, but could not be read
    unread_reason: str = ""  # one phrase for why (shown in files.*_reason)

    def offer_total(self, value: Decimal, rank: int) -> None:
        """Keep the strongest printed total. A plain 'Total' never replaces a grand total."""
        if rank >= self.total_rank:
            self.printed_total, self.total_rank = value, rank


def _reject(result: FileResult, agency_id: str, sha256: str, page_no: int, line: str, why: str):
    result.rejects.append(
        RejectedRow(
            agency_id=agency_id, source_sha256=sha256, page=page_no,
            raw_line=line.strip(), reason=why, extract_method=result.method,
        )
    )  # fmt: skip


# ---- generic layout: a line that starts with a date and holds one amount --------------------


def parse_page_text(text: str, page_no: int, result: FileResult, agency_id: str, sha256: str):
    """Generic layout. Turn one page of text into drafts. Rejects and totals go into result."""
    drafts: list[_Draft] = []
    prev: _Draft | None = None  # the row a wrapped line would belong to

    def reject(line: str, reason: str):
        _reject(result, agency_id, sha256, page_no, line, reason)

    for line in text.splitlines():
        tokens = line.split()
        if not tokens:
            continue
        money_at = [i for i, t in enumerate(tokens) if MONEY.match(t)]
        m = DATE_AT_START.match(line)

        rank = generic_total_rank(line)
        if money_at and rank is not None and not m:
            if rank:
                try:
                    result.offer_total(parse_money(tokens[money_at[-1]]), rank)
                except MoneyError:
                    reject(line, "total out of range")
            prev = None
            continue
        if all(t.lower() in HEADER_WORDS for t in tokens) or PAGE_FOOTER.match(line):
            prev = None
            continue

        if not m:
            if money_at:
                reject(line, "amount but no date")
                prev = None
            elif TITLE_LIKE.search(line) or ANY_DATE.search(line):
                prev = None  # a title or date line: never part of a vendor name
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
        if len(money_at) > 1:
            # No column info here, so we cannot tell the amount from a rate or a second amount.
            reject(line, "ambiguous amount")
            continue
        at = money_at[0]
        rest = tokens[len(m.group(1).split()) : at]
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
        try:
            amount, warnings = parse_money_ex(tokens[at])
        except MoneyError as e:
            reject(line, str(e))
            continue
        prev = _Draft(
            page=page_no, raw_line=line.strip(), payment_date=payment_date,
            check_number=check, vendor=vendor, amount=amount,
            description=" ".join(tokens[at + 1 :]) or None, flags=warnings,
        )  # fmt: skip
        drafts.append(prev)
    return drafts


# ---- profile layouts: columns located from the header row -----------------------------------


def _profile_row(layout: Layout, cells, line: Line, page_no: int, result, reject) -> _Draft | None:
    v = cells.values
    text = line.text
    raw_date = v.get("payment_date", "")
    try:
        payment_date = parse_date(raw_date)
    except ValueError:
        reject(text, f"unparseable date {raw_date!r}")
        return None
    amount_words = [t for t in v.get("amount", "").split() if t != "*"]
    flags: list[str] = []
    if "*" in v.get("amount", "").split():
        flags.append("fiduciary_star")  # Potter: paid from fiduciary funds, shown for recognition
    if not amount_words:
        reject(text, "no amount found")
        return None
    if len(amount_words) > 1:
        reject(text, "ambiguous amount")
        return None
    try:
        amount, warnings = parse_money_ex(amount_words[0])
    except MoneyError as e:
        reject(text, str(e))
        return None
    flags += warnings
    vendor = v.get("vendor_name", "").strip()
    if not vendor:
        reject(text, "no vendor found")
        return None
    check = v.get("check_number", "").strip()
    if layout.void_suffix and check.endswith(layout.void_suffix):
        # A voided check is not a payment. The register's net total leaves it out, so we do too,
        # but keep the line (rows_rejected) and add it up to compare with the printed void total.
        result.void_lines += 1
        result.void_total += amount
        reject(text, VOID_REASON)
        return None
    if layout.require_check and not check:
        reject(text, "no check number")
        return None
    if layout.vendor_max_len and len(vendor) >= layout.vendor_max_len:
        flags.append("vendor_truncated")
    account_number = account_name = None
    if "account" in v and layout.account_re:
        am = layout.account_re.match(v["account"].strip())
        if am:
            account_number, account_name = am["number"], am["name"] or None
        elif v["account"].strip():
            account_name = v["account"].strip()
    return _Draft(
        page=page_no, raw_line=text, payment_date=payment_date, check_number=check,
        vendor=vendor, amount=amount, description=v.get("description", "").strip() or None,
        account_number=account_number, account_name=account_name,
        fund=v.get("fund", "").strip() or None,
        department=v.get("department", "").strip() or None,
        invoice_number=v.get("invoice_number", "").strip() or None, flags=flags,
    )  # fmt: skip


def parse_profile_page(
    layout: Layout,
    lines: list[Line],
    page_no: int,
    result: FileResult,
    agency_id: str,
    sha256: str,
    carried: list | None = None,
) -> tuple[list[_Draft], list | None]:
    """Returns (drafts, column starts used). carried: starts from the last page that had a header.

    A page can start with a few continuation lines and no header row of its own (Cass County
    does this when a fund spills over), so those lines use the previous page's columns.
    """
    drafts: list[_Draft] = []

    def reject(line: str, reason: str):
        _reject(result, agency_id, sha256, page_no, line, reason)

    h = header_here(layout, lines)
    if h is not None:
        starts = column_starts(layout, lines[h])
    else:
        starts = carried
    for i, line in enumerate(lines):
        if i == h:
            continue  # the header row itself
        in_data = starts is not None and (h is None or i > h)
        text = line.text
        money = [w for w in line.words if MONEY.match(w.text)]
        if in_data:
            cells = split_cells(layout, starts, line)
            if layout.tail:
                detail = cells.tail_ok
            else:
                detail = bool(DATE_ONLY.match(cells.values.get("payment_date", "")))
            if detail:
                d = _profile_row(layout, cells, line, page_no, result, reject)
                if d:
                    drafts.append(d)
                continue
        if not money:
            continue  # titles, headings, rules ("-----"): not payments
        for rule in layout.totals:
            if rule.pattern.search(text):
                try:
                    if rule.name == "voided total":
                        result.printed_voids = parse_money(money[-1].text)
                    elif rule.rank:
                        result.offer_total(parse_money(money[-1].text), rule.rank)
                except MoneyError:
                    reject(text, "total out of range")
                break
        else:
            if in_data:
                reject(text, "unrecognised detail line" if ANY_DATE.search(text)
                       else "amount but no date")
            elif ANY_DATE.search(text):
                reject(text, "dated amount before any header row")
    return drafts, starts


# ---- reading the file -----------------------------------------------------------------------


LETTER_RUN_MIN = 4  # single letters in a row before they count as one letter-spaced word
LETTER_GAP_MAX_EM = 0.3  # a gap between letters at most this many font sizes wide
LETTER_GAP_SPREAD_EM = 0.1  # and all gaps of the run equal within this many font sizes


def _letter_run(words: list[tuple[Word, float]], start: int) -> int:
    """End (exclusive) of the run of tightly, evenly spaced single letters starting at start,
    or start itself when there is no such run."""
    size = words[start][1]
    gaps: list[float] = []
    end = start
    while end < len(words):
        w, s = words[end]
        if len(w.text) != 1 or not w.text.isalpha() or abs(s - size) >= 0.5:
            break
        if end > start:
            gap = w.x0 - words[end - 1][0].x1
            if gap > LETTER_GAP_MAX_EM * size:
                break
            gaps.append(gap)
        end += 1
    if end - start >= LETTER_RUN_MIN and max(gaps) - min(gaps) <= LETTER_GAP_SPREAD_EM * size:
        return end
    return start


def join_letter_spaced(words: list[tuple[Word, float]]) -> list[Word]:
    """Join a run of single letters set tightly and evenly apart ("T C S D U" to "TCSDU").

    Position rule, not a text rule: at least LETTER_RUN_MIN consecutive one-letter words whose
    gaps are all narrow (at most 0.3 em) and equal to each other (within 0.1 em). Shorter runs
    ("J K SMITH", "A B C SUPPLY") and runs with one wide gap are separate words and stay apart.
    Each word comes with its font size in points.
    """
    out: list[Word] = []
    i = 0
    while i < len(words):
        end = _letter_run(words, i)
        if end > i:
            out.append(
                Word("".join(w.text for w, _ in words[i:end]), words[i][0].x0, words[end - 1][0].x1)
            )
            i = end
        else:
            out.append(words[i][0])
            i += 1
    return out


def page_lines(page) -> list[Line]:
    """Words of one page grouped into lines, top to bottom, hyphen look-alikes made '-'."""
    words = page.extract_words(x_tolerance=3, y_tolerance=3, extra_attrs=["size"])
    words.sort(key=lambda w: (w["top"], w["x0"]))
    lines: list[tuple[float, list[tuple[Word, float]]]] = []
    for w in words:
        item = (Word(w["text"].translate(HYPHENS), w["x0"], w["x1"]), float(w["size"]))
        if lines and abs(w["top"] - lines[-1][0]) <= LINE_TOLERANCE:
            lines[-1][1].append(item)
        else:
            lines.append((w["top"], [item]))
    return [Line(join_letter_spaced(sorted(ws, key=lambda x: x[0].x0))) for _, ws in lines]


def _normalised(lines: list[Line]) -> str:
    return "\n".join(re.sub(r"\s+", " ", ln.text).strip().casefold() for ln in lines)


def drafts_to_rows(
    drafts: list[_Draft], agency_id: str, sha256: str, method: str, seen: dict[str, int]
) -> list[ExtractedRow]:
    """Drafts to rows. seen counts row ids already made in this file (occurrence, decision 23)."""
    rows = []
    for d in drafts:
        row = ExtractedRow(
            agency_id=agency_id, source_sha256=sha256, page=d.page,
            payment_date=d.payment_date, check_number=d.check_number,
            vendor_name=d.vendor, amount=d.amount, description=d.description,
            extract_method=method, wrap_lines=d.wrap_lines,
            account_number=d.account_number, account_name=d.account_name,
            fund=d.fund, department=d.department, invoice_number=d.invoice_number,
            flags=",".join(d.flags),
        )  # fmt: skip
        n = seen[row.row_id] = seen.get(row.row_id, 0) + 1
        if n > 1:  # same key again inside one file: a second payment, see decision 23
            row.row_id = make_row_id(
                agency_id, d.check_number, d.payment_date, d.amount,
                occurrence=n, vendor=d.vendor,
            )
        rows.append(row)
    return rows


def extract_lines(
    page_count: int,
    lines_for_page: Callable[[int], list[Line] | None],
    agency_id: str,
    sha256: str,
    layout: str | None = None,
    *,
    method: str = METHOD,
    pages: set[int] | None = None,
) -> FileResult:
    """Find the layout, then parse each page. Where the lines come from is the caller's business.

    lines_for_page(n) gives page n's lines, or None when the page has nothing to read (a scan,
    for the text method). pages restricts the run to those page numbers.
    """
    if layout and layout != GENERIC and layout not in LAYOUTS:
        raise ValueError(f"unknown layout {layout!r}")
    result = FileResult(method=method, pages=page_count)
    seen: dict[str, int] = {}  # row_id -> how many times this file has produced it
    cache: dict[int, list[Line] | None] = {}

    def get(page_no: int) -> list[Line] | None:
        if page_no not in cache:
            cache[page_no] = lines_for_page(page_no)
        return cache[page_no]

    chosen: Layout | None = LAYOUTS[layout] if layout in LAYOUTS else None
    if layout is None:
        for page_no in range(1, min(page_count, DETECT_PAGES) + 1):
            lines = get(page_no)
            if lines is None:
                continue
            hit = find_header(lines)
            if hit:
                chosen = hit[0]
                break
    if chosen:
        result.layout = chosen.name
        if chosen.skip_reason:
            result.skip_reason = chosen.skip_reason
            return result
    texts: list[str] = []
    carried = None
    for page_no in range(1, page_count + 1):
        if pages is not None and page_no not in pages:
            continue
        lines = get(page_no)
        if page_no > DETECT_PAGES:
            cache.pop(page_no, None)  # keep memory flat on long files
        if lines is None:
            result.scanned_pages.append(page_no)
            continue
        result.pages_extracted += 1
        texts.append(_normalised(lines))
        if chosen:
            drafts, carried = parse_profile_page(
                chosen, lines, page_no, result, agency_id, sha256, carried
            )
        else:
            text = "\n".join(ln.text for ln in lines)
            drafts = parse_page_text(text, page_no, result, agency_id, sha256)
        result.rows += drafts_to_rows(drafts, agency_id, sha256, method, seen)
    result.text_sha256 = hashlib.sha256("\n\f".join(texts).encode()).hexdigest()
    return result


def extract_pdf(
    path: Path, agency_id: str, sha256: str, layout: str | None = None
) -> FileResult:
    """layout: a name from LAYOUTS or 'generic' to force one. None detects it from the header."""
    if layout and layout != GENERIC and layout not in LAYOUTS:
        raise ValueError(f"unknown layout {layout!r}")
    with pdfplumber.open(path) as pdf:

        def lines_for_page(page_no: int) -> list[Line] | None:
            page = pdf.pages[page_no - 1]
            return None if is_scanned(page) else page_lines(page)

        return extract_lines(len(pdf.pages), lines_for_page, agency_id, sha256, layout)
