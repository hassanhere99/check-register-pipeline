"""Helpers for building the gold set: `crp gold draft` and `crp gold check` (decision 53).

A draft is typed out of raw `pdftotext -layout` output with a deliberately simple regex of its
own. It must never use the extractor under test (crp.extract), or the gold set would measure
whether the extractor agrees with itself. Every drafted row is marked UNVERIFIED and the
evaluation refuses such rows until a person has checked each field against the PDF.
"""

import csv
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

import duckdb

from crp.evaluate import GOLD_COLUMNS, Row

DATE = re.compile(r"(?<![\w/])(\d{1,2})/(\d{1,2})/(\d{4}|\d{2})(?![\w/])")
MONEY = re.compile(r"(?<![\w.,/-])-?\d[\d,]*\.\d{2}-?(?![\w/.])")
CHECK = re.compile(r"^\d{4,8}V?$")
TOTAL_LINE = re.compile(r"\btotal\b", re.IGNORECASE)
# Potter prints a total under each check: "Total - Wire / Check # 192287 (5 detail records) 265.93"
CHECK_TOTAL = re.compile(
    r"Total\s*[-‐‑–]\s*Wire\s*/\s*Check\s*#\s*(\S+)\s*\((\d+)\s+detail\s+records?\)"
    r"\s*(-?[\d,]+\.\d{2})"
)
PERIOD_SUFFIX = re.compile(r"\s+\d{2}\s+\d{4}\b.*$")  # Cass prints "PP YEAR" after the vendor


class GoldError(SystemExit):
    pass


@dataclass(frozen=True)
class PdfFile:
    sha: str
    agency_id: str
    path: Path
    status: str | None


def resolve_file(con: duckdb.DuckDBPyConnection, prefix: str, raw_dir: Path) -> PdfFile:
    """A file of the manifest by full sha256 or unique prefix."""
    prefix = prefix.strip().lower()
    hits = con.execute(
        "SELECT sha256, any_value(agency_id), any_value(raw_path), max(extract_status) "
        "FROM files WHERE sha256 LIKE ? GROUP BY sha256",
        [prefix + "%"],
    ).fetchall()
    if not prefix or not hits:
        raise GoldError(f"No file in the manifest starts with {prefix!r}.")
    if len(hits) > 1:
        raise GoldError(f"{prefix!r} matches {len(hits)} files; type more characters.")
    sha, agency, raw_path, status = hits[0]
    path = Path(raw_path)
    if not path.exists():
        path = raw_dir / agency / f"{sha}.pdf"
    return PdfFile(sha, agency, path, status)


PDFTOTEXT_HINT = (
    "pdftotext is not installed. Install poppler (macOS: `brew install poppler`; "
    "Debian/Ubuntu: `apt install poppler-utils`) or run through Docker "
    "(`docker compose run --rm crp ...`)."
)


def pdftotext_available() -> bool:
    return shutil.which("pdftotext") is not None


def pdftotext_page(path: Path, page: int) -> str:
    """Raw layout text of one page (1-based), straight from poppler."""
    if not pdftotext_available():
        raise GoldError(PDFTOTEXT_HINT)
    out = subprocess.run(
        ["pdftotext", "-layout", "-f", str(page), "-l", str(page), str(path), "-"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    if out.returncode != 0:
        raise GoldError(f"pdftotext failed on {path} page {page}: {out.stderr.strip()}")
    return out.stdout


def _to_date(m: re.Match) -> date | None:
    month, day, year = int(m[1]), int(m[2]), int(m[3])
    year += 2000 if year < 100 else 0
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _to_amount(token: str) -> Decimal:
    t = token.replace(",", "")
    return -Decimal(t[:-1]) if t.endswith("-") else Decimal(t)


def _vendor(line: str) -> str:
    for seg in re.split(r"\s{2,}", line.strip()):
        if re.search(r"[A-Za-z]", seg) and not DATE.search(seg) and not MONEY.fullmatch(seg):
            return PERIOD_SUFFIX.sub("", seg).strip()
    return ""


def draft_line(line: str) -> dict | None:
    """One drafted gold row from a printed line, or None when the line is not a payment.

    A line is a drafted row when it has a date and an amount. Date + no amount, or an amount
    next to a check-like number with no date, "look like payments but do not fit": they come
    back with blank fields and the raw line in notes. Total lines and everything else are None.
    """
    if not line.strip() or TOTAL_LINE.search(line):
        return None
    dates = list(DATE.finditer(line))
    money = list(MONEY.finditer(line))
    first = line.split()[0] if line.split() else ""
    has_check = any(CHECK.match(t) for t in line.split())
    looks = (bool(dates) and has_check) or (bool(money) and bool(CHECK.match(first)))
    if dates and money:
        looks = True
    if not looks:
        return None
    blank = {"payment_date": "", "check_number": "", "vendor_name": "", "amount": "",
             "notes": f"UNVERIFIED unparsed:{line.strip()}"}  # fmt: skip
    if not dates or not money:
        return blank
    d = _to_date(dates[0])
    if d is None:
        return blank
    tokens = line.split()
    check, void = "", False
    if CHECK.match(first):
        check = first
    else:
        after = line[dates[0].end():].split()
        if after and CHECK.match(after[0]):
            check = after[0]
    if check.endswith("V"):
        check, void = check[:-1], True
    return {
        "payment_date": d.isoformat(), "check_number": check, "vendor_name": _vendor(line),
        "amount": f"{_to_amount(money[-1].group()):.2f}",
        "notes": "UNVERIFIED void" if void else "UNVERIFIED",
    } if tokens else blank  # fmt: skip


def printed_check_totals(text: str) -> dict[str, tuple[int, Decimal]]:
    """check number -> (detail records, amount) from the Potter per-check total lines."""
    return {
        m[1]: (int(m[2]), _to_amount(m[3])) for m in CHECK_TOTAL.finditer(text.replace("‐", "-"))
    }


def draft_page(pdf: PdfFile, page: int) -> tuple[list[dict], int]:
    """(rows in gold_rows.csv format, number of printed per-check total lines seen)."""
    text = pdftotext_page(pdf.path, page)
    rows = []
    for line in text.splitlines():
        d = draft_line(line)
        if d is not None:
            rows.append({"agency_id": pdf.agency_id, "source_sha256": pdf.sha, "page": page, **d})
    return rows, len(printed_check_totals(text))


def write_draft(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=GOLD_COLUMNS)
        w.writeheader()
        w.writerows(rows)


def check_gold(
    con: duckdb.DuckDBPyConnection, gold: list[Row], raw_dir: Path, compare_totals: bool = True
) -> tuple[list[str], int]:
    """Per gold page: rows, sum, voids and, where the page prints a total under each check,
    whether the gold rows of that check add up to it. Returns (lines, number of problems).
    With compare_totals=False, or without pdftotext, the printed totals are not compared."""
    lines: list[str] = []
    bad = 0
    pages = sorted({(g.sha, g.page) for g in gold})
    for sha, page in pages:
        rows = [g for g in gold if (g.sha, g.page) == (sha, page) and not g.is_void]
        voids = sum(1 for g in gold if (g.sha, g.page) == (sha, page) and g.is_void)
        total = sum((g.amount for g in rows), Decimal(0))
        line = f"{sha[:8]} p{page}: {len(rows)} rows, sum {total:,.2f}"
        if voids:
            line += f", {voids} voids"
        notes, agree = [], 0
        try:
            pdf = resolve_file(con, sha, raw_dir)
            printed = {}
            if compare_totals and pdf.path.exists():
                printed = printed_check_totals(pdftotext_page(pdf.path, page))
        except GoldError:
            printed = {}
        for check, (records, amount) in printed.items():
            mine = [g for g in rows if g.check_number == check]
            mine_sum = sum((g.amount for g in mine), Decimal(0))
            if not mine:
                notes.append(f"check {check}: printed total {amount:,.2f}, NO gold rows")
                bad += 1
            elif len(mine) != records:
                notes.append(
                    f"check {check}: {len(mine)} of {records} records on this page "
                    "(spans pages, not compared)"
                )
            elif mine_sum != amount:
                notes.append(f"check {check}: gold sum {mine_sum:,.2f} != printed {amount:,.2f}")
                bad += 1
            else:
                agree += 1
        if printed:
            line += f"; check totals: {agree} of {len(printed)} agree"
        lines.append(line)
        lines.extend(f"    {n}" for n in notes)
    return lines, bad
