"""Layout profiles: where the columns of a known register layout are, and what its lines mean.

A profile is plain data. It names the header words that identify the layout (the signature),
says how each column starts, and lists the line rules (totals to read, and which lines to skip).
Columns are located from the header row of each page, so a page whose columns sit a few points
to the side still works.
"""

import re
from dataclasses import dataclass, field

from crp.extract.money import MONEY

HYPHENS = str.maketrans({"‐": "-", "‑": "-"})


@dataclass(frozen=True)
class Word:
    text: str
    x0: float
    x1: float


@dataclass
class Line:
    words: list[Word]

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)


@dataclass(frozen=True)
class Column:
    """A column that starts at a header word's x-position plus an offset (points).

    anchor None means "from the left edge of the page". edge picks the header word's left (x0)
    or right (x1) side, for right-aligned columns.
    """

    field: str
    anchor: str | None = None  # lower-case header word, first occurrence in the header row
    edge: str = "x0"
    offset: float = 0.0


@dataclass(frozen=True)
class TotalRule:
    """A line (no date) that holds a total. rank 0 = a subtotal to skip, 3 = the grand total."""

    pattern: re.Pattern
    rank: int
    name: str


def _t(pattern: str, rank: int, name: str) -> TotalRule:
    return TotalRule(re.compile(pattern, re.I), rank, name)


@dataclass(frozen=True)
class Layout:
    name: str
    signature: frozenset[str]  # lower-case header words that must all be on one header line
    columns: tuple[Column, ...] = ()
    # Right-hand fields found by content, last words of the line: ((field, regex), ...).
    # Used where the header does not line up with the data (Cass County).
    tail: tuple[tuple[str, re.Pattern], ...] = ()
    totals: tuple[TotalRule, ...] = ()
    skip_reason: str | None = None  # set: the file is recognised but deliberately not extracted
    require_check: bool = True
    void_suffix: str | None = None  # a check number ending like this is a voided check
    vendor_max_len: int | None = None  # the source cuts vendor names at this many characters
    account_re: re.Pattern | None = None  # splits "05 2026 010-576-250 WASTE MGMT"
    description: str = ""


GLUED_DATE = re.compile(r"^(?P<head>.+?)(?P<date>\d{1,2}/\d{1,2}/\d{4})$")
DATE_WORD = re.compile(r"^\d{1,2}/\d{1,2}/\d{2,4}$")

CASS_CLAIMS = Layout(
    name="cass_claims_list",
    signature=frozenset(
        {"vendor", "name", "pp", "account", "#", "item/reason", "date", "check", "amount"}
    ),
    columns=(
        Column("vendor_name"),
        Column("account", "pp", "x0", -2),
        Column("description", "item/reason", "x0", -2),
    ),
    tail=(
        ("payment_date", DATE_WORD),
        ("check_number", re.compile(r"^\d{3,}V?$")),
        ("amount", MONEY),
    ),
    totals=(
        _t(r"^grand total amount\b", 3, "grand total"),
        _t(r"^total checks voided\b", 0, "voided total"),
        _t(r"^total (?:checks written|void checks|check amount)\b", 0, "fund total"),
    ),
    void_suffix="V",
    vendor_max_len=23,
    account_re=re.compile(r"^\d{2}\s+\d{4}\s+(?P<number>\S+)\s*(?P<name>.*)$"),
    description="Cass County 'CHECKS CLAIMS LIST' (CHK101): one line per claim, by fund",
)

CASS_RAW = Layout(
    name="cass_raw_register",
    signature=frozenset({"vendor", "pp", "account", "number", "item/reason", "date", "po", "no"}),
    skip_reason="cass raw register: payments come from the Claims List (decision 30)",
    description="Cass County 'CHECK REGISTER' (CHK100) with PO NO and CODE columns",
)

POTTER = Layout(
    name="potter_check_register",
    signature=frozenset(
        {"wire/check", "#", "date", "vendor", "amount", "description", "fund", "department",
         "invoice"}
    ),
    columns=(
        Column("check_number"),
        Column("payment_date", "date", "x0", -15),
        Column("vendor_name", "vendor", "x0", -3),
        Column("amount", "amount", "x1", -65),
        Column("description", "description", "x0", -3),
        Column("fund", "fund", "x0", -10),
        Column("department", "department", "x0", -15),
        Column("invoice_number", "invoice", "x0", -5),
    ),
    totals=(
        _t(r"^grand total\b", 3, "grand total"),
        _t(r"^total for checks\b", 2, "total for checks"),
        _t(r"^total\b", 0, "subtotal"),
    ),
    description="Potter County 'Check Register': Wire/Check # | Date | Vendor | Amount | ...",
)

# Order matters only when two signatures could both match; none of these can.
LAYOUTS: dict[str, Layout] = {lay.name: lay for lay in (CASS_CLAIMS, CASS_RAW, POTTER)}
GENERIC = "generic"


def find_header(lines: list[Line]) -> tuple[Layout, int] | None:
    """The first (layout, line index) whose signature is contained in one line of the page."""
    for i, line in enumerate(lines):
        have = {w.text.lower() for w in line.words}
        for layout in LAYOUTS.values():
            if layout.signature <= have:
                return layout, i
    return None


def header_here(layout: Layout, lines: list[Line]) -> int | None:
    for i, line in enumerate(lines):
        if layout.signature <= {w.text.lower() for w in line.words}:
            return i
    return None


def column_starts(layout: Layout, header: Line) -> list[tuple[Column, float]]:
    """x-position where each column starts on this page, from the page's own header row."""
    first = {}
    for w in header.words:
        first.setdefault(w.text.lower(), w)
    out = []
    for col in layout.columns:
        if col.anchor is None:
            out.append((col, float("-inf")))
        else:
            word = first[col.anchor]
            out.append((col, getattr(word, col.edge) + col.offset))
    return out


@dataclass
class Cells:
    values: dict[str, str] = field(default_factory=dict)
    tail_ok: bool = True


def split_cells(layout: Layout, starts: list[tuple[Column, float]], line: Line) -> Cells:
    """Cut one data line into named cells. Tail words (date, check, amount) are matched by shape."""
    words = list(line.words)
    cells = Cells()
    if layout.tail:
        n = len(layout.tail)
        # A full-width description runs into the date ("...TECHNOLOG04/14/2026"): split them.
        if len(words) >= n and layout.tail[0][0] == "payment_date":
            w = words[-n]
            m = GLUED_DATE.match(w.text)
            if m and not layout.tail[0][1].match(w.text):
                words[-n : -n + 1] = [Word(m["head"], w.x0, w.x0), Word(m["date"], w.x1, w.x1)]
        if len(words) < n or not all(
            rx.match(w.text) for (_, rx), w in zip(layout.tail, words[-n:], strict=True)
        ):
            cells.tail_ok = False
            n = 0
        for (name, _), w in zip(layout.tail, words[len(words) - n :], strict=False):
            cells.values[name] = w.text
        words = words[: len(words) - n]
    buckets: dict[str, list[str]] = {col.field: [] for col, _ in starts}
    for w in words:
        idx = 0
        for i, (_, x) in enumerate(starts):
            if w.x0 >= x:
                idx = i
        buckets[starts[idx][0].field].append(w.text)
    for name, parts in buckets.items():
        cells.values[name] = " ".join(parts)
    return cells
