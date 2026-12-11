"""Score each extraction method against the hand-typed gold set (decisions 44-52).

Only the (file, page) pairs that appear in the gold set are compared, so a page nobody labelled
cannot count as a false positive. Nothing here writes to the staging tables. This module and
gold.py never import the extractor: the gold set must not be built from, or checked with, the
code it judges (decision 53).
"""

import csv
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

import duckdb
from rapidfuzz import fuzz

GOLD_COLUMNS = (
    "agency_id", "source_sha256", "page", "payment_date", "check_number", "vendor_name",
    "amount", "notes",
)  # fmt: skip
FIELDS = ("payment_date", "check_number", "amount", "vendor_name")
MIN_VENDOR_SIMILARITY = 80  # rapidfuzz ratio, 0-100, for the fallback match
ROUTED_STATUSES = ("partial", "suspect", "failed")  # what the quality gate sends to the LLM
NOT_PROCESSED = ("skipped", "duplicate")

Page = tuple[str, int]  # (source_sha256, page)

_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VOID = re.compile(r"\bvoid", re.IGNORECASE)
_UNVERIFIED = re.compile(r"unverified", re.IGNORECASE)


@dataclass(frozen=True)
class Row:
    """A payment as compared: the same shape for a gold row and an extracted row."""

    sha: str
    page: int
    payment_date: date
    check_number: str
    vendor_name: str
    amount: Decimal
    notes: str = ""  # gold only
    flags: str = ""  # extracted only, comma separated (vendor_truncated, ...)
    line: int = 0  # gold only: line in the CSV

    @property
    def is_void(self) -> bool:
        return bool(_VOID.search(self.notes))

    @property
    def truncated(self) -> bool:
        return "vendor_truncated" in self.flags.split(",")


def norm_vendor(s: str) -> str:
    """Whitespace and case only. Punctuation and spelling differences count as errors."""
    return " ".join(s.split()).casefold()


# ---- gold file ----------------------------------------------------------------------------------


def _parse_amount(text: str) -> Decimal:
    t = text.strip()
    if not t:
        raise ValueError("amount is empty")
    if "$" in t:
        raise ValueError(f"amount {t!r} has a $ sign: write 1234.50")
    if "," in t:
        raise ValueError(f"amount {t!r} has a comma: write 1234.50, no thousands separator")
    if "(" in t or ")" in t:
        raise ValueError(
            f"amount {t!r} has parentheses: copy the amount as printed, positive "
            "(a void is the printed amount with notes=void)"
        )
    if t.endswith("-"):
        raise ValueError(f"amount {t!r} has a trailing minus: write -{t[:-1]}")
    try:
        d = Decimal(t)
    except InvalidOperation:
        raise ValueError(f"amount {t!r} is not a number: write 1234.50") from None
    if not d.is_finite():
        raise ValueError(f"amount {t!r} is not a finite number")
    if d.as_tuple().exponent < -2:
        raise ValueError(f"amount {t!r} has more than 2 decimals")
    return d


def _parse_date(text: str) -> date:
    t = text.strip()
    if not _ISO_DATE.match(t):
        hint = "write YYYY-MM-DD, for example 2026-04-21"
        if re.match(r"^\d{1,2}/\d{1,2}/\d{2,4}$", t):
            hint += " (not the printed 04/21/2026; spreadsheets also rewrite dates, so format "
            hint += "the column as Text)"
        raise ValueError(f"payment_date {t!r}: {hint}")
    return date.fromisoformat(t)


def expand_sha(text: str, shas: set[str]) -> str:
    """A full sha256, or a unique prefix of one, to the full sha. ValueError otherwise."""
    t = text.strip().lower()
    if not t:
        raise ValueError("source_sha256 is empty")
    if t in shas:
        return t
    hits = sorted(s for s in shas if s.startswith(t))
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise ValueError(f"source_sha256 {t!r} is not a file in the manifest (crp crawl first)")
    raise ValueError(f"source_sha256 prefix {t!r} matches {len(hits)} files; type more characters")


def load_gold(path: Path, shas: set[str] | None = None) -> list[Row]:
    """Read the gold CSV. Every bad line is listed (line number and a hint) in one SystemExit.

    shas: the files in the manifest. When given, a sha prefix is expanded to the full sha and an
    unknown sha is an error. Rows whose notes say UNVERIFIED (drafts) are refused.
    """
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        missing = set(GOLD_COLUMNS) - set(reader.fieldnames or [])
        if missing:
            raise SystemExit(f"{path}: missing columns {sorted(missing)}")
        rows: list[Row] = []
        errors: list[str] = []
        unverified: list[int] = []
        for rec in reader:
            line = reader.line_num
            get = {k: (rec.get(k) or "") for k in GOLD_COLUMNS}
            if not any(v.strip() for v in get.values()):
                continue  # a blank line a spreadsheet left behind
            try:
                page_text = get["page"].strip()
                if not page_text.isdigit() or int(page_text) < 1:
                    raise ValueError(
                        f"page {page_text!r}: the PDF page number, 1 or more (not the printed one)"
                    )
                sha = get["source_sha256"].strip().lower()
                if shas is not None:
                    sha = expand_sha(sha, shas)
                elif not sha:
                    raise ValueError("source_sha256 is empty")
                row = Row(
                    sha=sha,
                    page=int(page_text),
                    payment_date=_parse_date(get["payment_date"]),
                    check_number=get["check_number"].strip(),
                    vendor_name=get["vendor_name"].strip(),
                    amount=_parse_amount(get["amount"]),
                    notes=get["notes"].strip(),
                    line=line,
                )
            except ValueError as e:
                errors.append(f"{path} line {line}: {e}")
                continue
            if _UNVERIFIED.search(row.notes):
                unverified.append(line)
            rows.append(row)
    if unverified:
        shown = ", ".join(map(str, unverified[:20])) + (" ..." if len(unverified) > 20 else "")
        errors.append(
            f"{path}: {len(unverified)} rows are still marked UNVERIFIED (lines {shown}). "
            "Check each field against the PDF, then remove UNVERIFIED from notes."
        )
    if errors:
        raise SystemExit("\n".join(errors))
    return rows


# ---- matching ---------------------------------------------------------------------------------


def _key(r: Row) -> tuple:
    return (r.payment_date, r.check_number, r.amount)


def vendor_texts(g: Row, f: Row) -> tuple[str, str]:
    """Normalised (gold, found) vendor names. Truncation-aware: a register that cuts names at a
    fixed width (Cass, 23 characters) is compared with the start of the gold name (decision 51)."""
    gv = g.vendor_name
    if f.truncated:
        gv = gv[: len(f.vendor_name.rstrip())]
    return norm_vendor(gv), norm_vendor(f.vendor_name)


def _vendor_sim(g: Row, f: Row) -> float:
    a, b = vendor_texts(g, f)
    return fuzz.ratio(a, b)


def match_page(gold: list[Row], found: list[Row]) -> list[tuple[int, int, str]]:
    """Pair gold rows with extracted rows of one page. Returns (gold idx, found idx, how).

    Step 1: same date, check number and amount. Candidate pairs are taken most similar vendor
    first, so two printed lines with the same key but different vendors cannot swap vendors.
    Step 2: for what is left, a pair needs the date or the amount to agree, and also the check
    number to agree (when printed) or the vendors to look alike. Date plus amount alone never
    pairs two rows. Best pairs first, one to one.
    """
    pairs: list[tuple[int, int, str]] = []
    used_g: set[int] = set()
    used_f: set[int] = set()

    exact = [
        (-_vendor_sim(g, f), gi, fi)
        for gi, g in enumerate(gold)
        for fi, f in enumerate(found)
        if _key(f) == _key(g)
    ]
    for _, gi, fi in sorted(exact):
        if gi not in used_g and fi not in used_f:
            pairs.append((gi, fi, "exact"))
            used_g.add(gi)
            used_f.add(fi)

    scored = []
    for gi, g in enumerate(gold):
        if gi in used_g:
            continue
        for fi, f in enumerate(found):
            if fi in used_f:
                continue
            same_date = f.payment_date == g.payment_date
            same_amount = f.amount == g.amount
            same_check = bool(g.check_number) and g.check_number == f.check_number
            sim = _vendor_sim(g, f)
            if (same_date or same_amount) and (same_check or sim >= MIN_VENDOR_SIMILARITY):
                scored.append((same_date + same_amount + same_check, sim, gi, fi))
    for _, _, gi, fi in sorted(scored, key=lambda s: (-s[0], -s[1], s[2], s[3])):
        if gi not in used_g and fi not in used_f:
            pairs.append((gi, fi, "fallback"))
            used_g.add(gi)
            used_f.add(fi)
    return pairs


def _only_leading_zeros(g: Row, f: Row) -> bool:
    a, b = g.check_number, f.check_number
    return bool(a) and bool(b) and a != b and a.lstrip("0") == b.lstrip("0")


def field_equal(name: str, g: Row, f: Row) -> bool:
    if name == "vendor_name":
        a, b = vendor_texts(g, f)
        return a == b
    return getattr(g, name) == getattr(f, name)  # Decimal compared exactly, no tolerance


# ---- reading staging ----------------------------------------------------------------------------


@dataclass(frozen=True)
class FileInfo:
    sha: str
    agency_id: str
    status: str | None  # files.extract_status
    pages: int | None  # file_extracts.pages of the text run
    canonical: str  # the file whose rows stand for this one (itself unless a duplicate)


def file_infos(con: duckdb.DuckDBPyConnection) -> dict[str, FileInfo]:
    """Every file in the manifest, with its text status and duplicate target (decision 52)."""
    texts = {
        sha: (pages, dup)
        for sha, pages, dup in con.execute(
            "SELECT source_sha256, pages, duplicate_of FROM file_extracts "
            "WHERE extract_method = 'text'"
        ).fetchall()
    }
    out: dict[str, FileInfo] = {}
    for sha, agency, status in con.execute(
        "SELECT sha256, any_value(agency_id), max(extract_status) FROM files GROUP BY sha256"
    ).fetchall():
        pages, dup = texts.get(sha, (None, None))
        out[sha] = FileInfo(sha, agency, status, pages, dup or sha)
    return out


@dataclass
class Scope:
    """Which gold pages a method is scored on, and why the others are not."""

    pages: dict[Page, Page] = field(default_factory=dict)  # gold page -> page the rows are on
    skipped: list[Page] = field(default_factory=list)  # file deliberately not extracted
    unread: list[Page] = field(default_factory=list)  # partial text file, page without rows
    not_run: list[Page] = field(default_factory=list)  # method never ran on it

    @property
    def data_pages(self) -> set[Page]:
        return set(self.pages.values())


def _llm_latest_pages(con: duckdb.DuckDBPyConnection) -> set[Page]:
    """Pages in the LATEST llm run of each file. Earlier runs' rows were replaced (decision 47)."""
    return {
        (sha, page)
        for sha, page in con.execute(
            "SELECT DISTINCT l.source_sha256, l.page FROM llm_calls l JOIN ("
            "  SELECT source_sha256, run_id FROM llm_calls QUALIFY row_number() OVER ("
            "    PARTITION BY source_sha256 ORDER BY created_at DESC, run_id DESC) = 1"
            ") latest ON latest.source_sha256 = l.source_sha256 AND latest.run_id = l.run_id"
        ).fetchall()
    }


def method_scope(
    con: duckdb.DuckDBPyConnection,
    method: str,
    gold_pages: set[Page],
    infos: dict[str, FileInfo],
    with_rows: set[Page] | None = None,
) -> Scope:
    """Gold pages the method actually processed (decision 44).

    text records files, not pages: every page of a processed file counts, except a page with no
    rows in a `partial` file, which is unread (left for OCR), not missed. A duplicate file is
    read through the file it duplicates. A `skipped` file is never scored. ocr is the pages in
    ocr_pages, llm the pages of the latest run of each file.
    """
    scope = Scope()
    if method == "ocr":
        ran = set(con.execute("SELECT source_sha256, page FROM ocr_pages").fetchall())
    elif method == "llm":
        ran = _llm_latest_pages(con)
    else:
        ran = set()
    for sha, page in sorted(gold_pages):
        info = infos.get(sha)
        canon = infos.get(info.canonical) if info else None
        if info is None or canon is None or "skipped" in (info.status, canon.status):
            scope.skipped.append((sha, page))
            continue
        data = (canon.sha, page)
        if method == "text":
            if canon.pages is None or canon.status is None:
                scope.not_run.append((sha, page))
            elif canon.status == "partial" and data not in (with_rows or set()):
                scope.unread.append((sha, page))
            else:
                scope.pages[(sha, page)] = data
        elif data in ran:
            scope.pages[(sha, page)] = data
        else:
            scope.not_run.append((sha, page))
    return scope


def read_links(
    con: duckdb.DuckDBPyConnection, method: str
) -> tuple[dict[Page, list[Row]], dict[str, int]]:
    """Extracted rows per (file, page) in printed order, from row_sources (a payment printed in
    two files is a row in each). Links with no page (made before PR 3) are skipped and counted
    per file."""
    by_page: dict[Page, list[Row]] = {}
    for sha, page, d, cn, vendor, amount, flags in con.execute(
        "SELECT s.source_sha256, s.page, r.payment_date, r.check_number, r.vendor_name, "
        "r.amount, coalesce(r.flags, '') FROM row_sources s JOIN rows_extracted r "
        "ON r.row_id = s.row_id AND r.extract_method = s.extract_method "
        "WHERE s.extract_method = ? AND s.page IS NOT NULL "
        "ORDER BY s.source_sha256, s.page, s.seq",
        [method],
    ).fetchall():
        row = Row(sha, page, d, cn, vendor, amount, flags=flags)
        by_page.setdefault((sha, page), []).append(row)
    legacy = dict(
        con.execute(
            "SELECT source_sha256, count(*) FROM row_sources "
            "WHERE extract_method = ? AND page IS NULL GROUP BY 1",
            [method],
        ).fetchall()
    )
    return by_page, legacy


def void_rejects(con: duckdb.DuckDBPyConnection, method: str) -> dict[Page, int]:
    """Void lines a method kept out of the rows, per page (decision 50)."""
    return {
        (sha, page): n
        for sha, page, n in con.execute(
            "SELECT source_sha256, page, count(*) FROM rows_rejected "
            "WHERE extract_method = ? AND lower(reason) LIKE '%void%' GROUP BY 1, 2",
            [method],
        ).fetchall()
    }


# ---- scoring ------------------------------------------------------------------------------------


@dataclass
class MethodResult:
    method: str
    gold_pages: int = 0  # gold pages in total
    pages: int = 0  # gold pages this method was scored on
    gold_rows: int = 0  # void lines not included
    found_rows: int = 0
    matched: int = 0
    strict: int = 0  # matched with all four fields right
    fallback_matched: int = 0
    leading_zero_only: int = 0  # check numbers that differ only by leading zeros
    gold_voids: int = 0
    found_voids: int = 0
    legacy_links: int = 0  # links with no page, not scored
    correct: dict[str, int] = field(default_factory=lambda: dict.fromkeys(FIELDS, 0))
    mismatches: list[dict] = field(default_factory=list)
    scope: Scope = field(default_factory=Scope)

    @property
    def missing(self) -> int:
        return self.gold_rows - self.matched

    @property
    def extra(self) -> int:
        return self.found_rows - self.matched

    def recall(self) -> Decimal | None:
        return _ratio(self.matched, self.gold_rows)

    def strict_recall(self) -> Decimal | None:
        return _ratio(self.strict, self.gold_rows)

    def precision(self) -> Decimal | None:
        return _ratio(self.matched, self.found_rows)

    def accuracy(self, name: str) -> Decimal | None:
        return _ratio(self.correct[name], self.matched)


def _ratio(n: int, d: int) -> Decimal | None:
    return Decimal(n) / Decimal(d) if d else None


SUMMED = (
    "pages gold_rows found_rows matched strict fallback_matched leading_zero_only "
    "gold_voids found_voids legacy_links"
).split()


def combine(method: str, parts: list[MethodResult]) -> MethodResult:
    """Add results of several methods (the tiered estimate: text here, llm there)."""
    out = MethodResult(method)
    for p in parts:
        for name in SUMMED:
            setattr(out, name, getattr(out, name) + getattr(p, name))
        for n in FIELDS:
            out.correct[n] += p.correct[n]
        out.mismatches += p.mismatches
    return out


def _mismatch(method, kind, fieldname, g: Row | None, f: Row | None) -> dict:
    ref = g or f
    out = {"method": method, "kind": kind, "field": fieldname, "source_sha256": ref.sha,
           "page": ref.page}  # fmt: skip
    for prefix, r in (("gold", g), ("found", f)):
        for name in FIELDS:
            out[f"{prefix}_{name}"] = "" if r is None else getattr(r, name)
    return out


def score_method(
    con: duckdb.DuckDBPyConnection,
    method: str,
    gold: list[Row],
    infos: dict[str, FileInfo] | None = None,
    only: set[Page] | None = None,
) -> MethodResult:
    """Score one method. only: restrict to these gold pages (used by the tiered estimate)."""
    infos = infos if infos is not None else file_infos(con)
    all_gold_pages = {(g.sha, g.page) for g in gold}
    gold_pages = all_gold_pages if only is None else all_gold_pages & only
    found_by_page, legacy = read_links(con, method)
    scope = method_scope(
        con, method, gold_pages, infos,
        with_rows={p for p, rs in found_by_page.items() if rs} if method == "text" else None,
    )  # fmt: skip
    res = MethodResult(method, gold_pages=len(all_gold_pages), pages=len(scope.pages), scope=scope)
    res.legacy_links = sum(legacy.get(sha, 0) for sha in {d[0] for d in scope.pages.values()})
    voids = void_rejects(con, method)
    gold_by_page: dict[Page, list[Row]] = {p: [] for p in sorted(scope.pages)}
    for g in gold:
        key = (g.sha, g.page)
        if key not in scope.pages:
            continue
        if g.is_void:
            res.gold_voids += 1
        else:
            gold_by_page[key].append(g)
    for gold_page, data_page in scope.pages.items():
        gs = gold_by_page[gold_page]
        fs = found_by_page.get(data_page, [])
        res.found_voids += voids.get(data_page, 0)
        res.gold_rows += len(gs)
        res.found_rows += len(fs)
        pairs = match_page(gs, fs)
        res.matched += len(pairs)
        for gi, fi, how in pairs:
            res.fallback_matched += how == "fallback"
            wrong = 0
            for name in FIELDS:
                if field_equal(name, gs[gi], fs[fi]):
                    res.correct[name] += 1
                    continue
                wrong += 1
                label = name
                if name == "check_number" and _only_leading_zeros(gs[gi], fs[fi]):
                    # Still wrong for accuracy, but likely a spreadsheet dropping zeros in the
                    # gold file, so it is tallied and labelled apart from real misreads.
                    res.leading_zero_only += 1
                    label = "check_number_leading_zero_only"
                res.mismatches.append(_mismatch(method, "wrong_field", label, gs[gi], fs[fi]))
            res.strict += wrong == 0
        matched_g = {p[0] for p in pairs}
        matched_f = {p[1] for p in pairs}
        left_f = [fi for fi in range(len(fs)) if fi not in matched_f]
        for gi, g in enumerate(gs):
            if gi in matched_g:
                continue
            # The closest unmatched extracted row by vendor, to help the owner see what went wrong.
            closest = max(left_f, key=lambda i: _vendor_sim(g, fs[i]), default=None)
            res.mismatches.append(
                _mismatch(method, "missing", "row", g, None if closest is None else fs[closest])
            )
        for fi in left_f:
            res.mismatches.append(_mismatch(method, "extra", "row", None, fs[fi]))
    return res


# ---- cost ---------------------------------------------------------------------------------------


@dataclass
class LlmUse:
    """What the latest run of each file used on a set of pages (decision 47)."""

    pages: int = 0
    calls: int = 0
    errors: int = 0
    seconds: float = 0.0
    tokens_in: int | None = None  # None when no call reported tokens
    tokens_out: int | None = None
    dollars: Decimal | None = None  # None when any call has neither cost_usd nor tokens x price
    models: set[str] = field(default_factory=set)

    def per_page(self) -> tuple[str, str]:
        """(value, unit): dollars when every call has a dollar figure, else seconds of latency."""
        if not self.pages:
            return "n/a", ""
        if self.dollars is not None:
            return f"{self.dollars / self.pages:.5f}", "USD per page"
        return f"{self.seconds / self.pages:.2f}", "seconds per page (no price, latency)"

    def tokens_per_page(self) -> str:
        if not self.pages or self.tokens_in is None:
            return "n/a"
        out = (self.tokens_out or 0) / self.pages
        return f"{self.tokens_in / self.pages:.0f} in / {out:.0f} out"


def _dollars(cost_usd, tin, tout, price_in, price_out) -> Decimal | None:
    if cost_usd is not None:
        return Decimal(cost_usd)
    if price_in is not None and price_out is not None and tin is not None and tout is not None:
        return (Decimal(tin) * price_in + Decimal(tout) * price_out) / Decimal(1_000_000)
    return None


def _use(calls: list[tuple], pages: int, price_in, price_out) -> LlmUse:
    use = LlmUse(pages=pages, calls=len(calls))
    dollars: list[Decimal | None] = []
    for provider, model, tin, tout, secs, cost, err in calls:
        use.models.add(f"{provider}/{model}")
        use.errors += err is not None
        use.seconds += secs or 0.0
        if tin is not None or tout is not None:
            use.tokens_in = (use.tokens_in or 0) + (tin or 0)
            use.tokens_out = (use.tokens_out or 0) + (tout or 0)
        dollars.append(_dollars(cost, tin, tout, price_in, price_out))
    if calls and all(d is not None for d in dollars):
        use.dollars = sum(dollars, Decimal(0))
    return use


def llm_use(
    con: duckdb.DuckDBPyConnection, data_pages: set[Page], price_in, price_out, *, latest=True
) -> LlmUse:
    """latest=True: per page, every chunk of the latest run of its file. latest=False: every
    call ever made for those pages, errors and re-runs included (what was actually spent)."""
    sql = (
        "SELECT l.source_sha256, l.page, l.provider, l.model, l.input_tokens, l.output_tokens, "
        "l.latency_seconds, l.cost_usd, l.error FROM llm_calls l "
    )
    if latest:
        sql += (
            "JOIN (SELECT source_sha256, run_id FROM llm_calls QUALIFY row_number() OVER ("
            "PARTITION BY source_sha256 ORDER BY created_at DESC, run_id DESC) = 1) latest "
            "ON latest.source_sha256 = l.source_sha256 AND latest.run_id = l.run_id"
        )
    rows = [r for r in con.execute(sql).fetchall() if (r[0], r[1]) in data_pages]
    pages = len({(r[0], r[1]) for r in rows})
    return _use([r[2:] for r in rows], pages, price_in, price_out)


def method_cost(
    con: duckdb.DuckDBPyConnection, method: str, data_pages: set[Page], price_in, price_out
) -> tuple[str, str, str]:
    """(value, unit, tokens per page). The unit differs per method on purpose (decision 47)."""
    if not data_pages:
        return "n/a", "", ""
    if method == "text":
        return "~0", "compute only, no API", ""
    if method == "ocr":
        secs = sum(
            s
            for sha, page, s in con.execute(
                "SELECT source_sha256, page, ocr_seconds FROM ocr_pages"
            ).fetchall()
            if (sha, page) in data_pages
        )
        return f"{secs / len(data_pages):.2f}", "seconds per page", ""
    use = llm_use(con, data_pages, price_in, price_out)
    value, unit = use.per_page()
    return value, unit, use.tokens_per_page()


def llm_total_spend(
    con: duckdb.DuckDBPyConnection, data_pages: set[Page], price_in, price_out
) -> str:
    """Every call on these pages, all runs, chunks and errors: what was actually spent."""
    use = llm_use(con, data_pages, price_in, price_out, latest=False)
    if not use.calls:
        return "n/a"
    out = f"{use.calls} calls ({use.errors} with errors), {use.seconds:.1f} s"
    if use.tokens_in is not None:
        out += f", {use.tokens_in} in / {use.tokens_out} out tokens"
    if use.dollars is not None:
        return f"{use.dollars:.5f} USD, " + out
    return out + " (no cost: no cost_usd and no prices set)"


# ---- tiered estimate ----------------------------------------------------------------------------


def corpus_routing(infos: dict[str, FileInfo]) -> tuple[int, int, int, int]:
    """(routed files, files, routed pages, pages) over every file text extraction processed.

    Routed = what the quality gate would send to the LLM: status partial, suspect or failed
    (decision 48). Skipped and duplicate files are not part of the corpus.
    """
    files = [
        i for i in infos.values()
        if i.status is not None and i.status not in NOT_PROCESSED and i.pages is not None
    ]  # fmt: skip
    routed = [i for i in files if i.status in ROUTED_STATUSES]
    return len(routed), len(files), sum(i.pages for i in routed), sum(i.pages for i in files)


def tiered_estimate(
    con: duckdb.DuckDBPyConnection,
    gold: list[Row],
    infos: dict[str, FileInfo],
    price_in,
    price_out,
) -> tuple[MethodResult, dict]:
    """Text for the files the gate passes, the LLM for the files it routes (file-level).

    Accuracy: text rows on gold pages of non-routed files plus llm rows on gold pages of routed
    files. Cost: the routed share of all pages (from file_extracts, no gold needed) times the
    LLM cost per page. It cannot see silent errors in `done` files: that is what gold finds.
    """
    gold_pages = {(g.sha, g.page) for g in gold}

    def routed(p: Page) -> bool:
        info = infos.get(p[0])
        canon = infos.get(info.canonical) if info else None
        return bool(canon and canon.status in ROUTED_STATUSES)

    llm_pages = {p for p in gold_pages if routed(p)}
    text_res = score_method(con, "text", gold, infos, only=gold_pages - llm_pages)
    llm_res = score_method(con, "llm", gold, infos, only=llm_pages)
    res = combine("tiered_estimate", [text_res, llm_res])
    res.gold_pages = len(gold_pages)
    n_routed, n_files, p_routed, p_total = corpus_routing(infos)
    use = llm_use(con, llm_res.scope.data_pages, price_in, price_out)
    value, unit = use.per_page()
    cost = "n/a"
    if p_total and value != "n/a":
        cost = f"{Decimal(p_routed) / Decimal(p_total) * Decimal(value):.5f}"
    return res, {
        "routed_files": n_routed, "files": n_files, "routed_pages": p_routed, "pages": p_total,
        "gold_routed_pages": len(llm_pages), "llm_scored_pages": llm_res.pages,
        "cost": cost, "unit": f"{unit}, estimate" if unit else "",
    }  # fmt: skip


# ---- output -------------------------------------------------------------------------------------

TABLE_COLUMNS = (
    "method", "gold_pages", "pages", "gold_rows", "found_rows", "matched", "missing", "extra",
    "recall", "strict_recall", "precision",
    "acc_payment_date", "acc_check_number", "acc_amount", "acc_vendor_name",
    "check_number_leading_zero_only", "gold_voids", "found_voids",
    "cost_per_page", "cost_unit", "tokens_per_page", "model",
)  # fmt: skip
MISMATCH_COLUMNS = (
    "method", "kind", "field", "source_sha256", "page",
    *(f"gold_{n}" for n in FIELDS), *(f"found_{n}" for n in FIELDS),
)  # fmt: skip


def _pct(x: Decimal | None) -> str:
    return "n/a" if x is None else f"{x:.1%}"


def table_row(res: MethodResult, cost: tuple[str, str, str] = ("", "", ""), model="") -> dict:
    return {
        "method": res.method, "gold_pages": res.gold_pages, "pages": res.pages,
        "gold_rows": res.gold_rows, "found_rows": res.found_rows, "matched": res.matched,
        "missing": res.missing, "extra": res.extra,
        "recall": _pct(res.recall()), "strict_recall": _pct(res.strict_recall()),
        "precision": _pct(res.precision()),
        **{f"acc_{n}": _pct(res.accuracy(n)) for n in FIELDS},
        "check_number_leading_zero_only": res.leading_zero_only,
        "gold_voids": res.gold_voids, "found_voids": res.found_voids,
        "cost_per_page": cost[0], "cost_unit": cost[1], "tokens_per_page": cost[2],
        "model": model,
    }  # fmt: skip


def format_table(rows: list[dict], columns=TABLE_COLUMNS) -> str:
    widths = [max(len(c), *(len(str(r.get(c, ""))) for r in rows)) for c in columns]
    lines = ["  ".join(c.ljust(w) for c, w in zip(columns, widths, strict=True))]
    for r in rows:
        lines.append(
            "  ".join(str(r.get(c, "")).ljust(w) for c, w in zip(columns, widths, strict=True))
        )
    return "\n".join(lines)


def write_csv(path: Path, columns, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


@dataclass
class Report:
    table: list[dict]
    mismatches: list[dict]  # text, ocr and llm only: the tiered row reuses the text and llm ones
    notes: list[str]
    results: dict[str, MethodResult]
    tier: MethodResult | None = None


def _short(pages: list[Page]) -> str:
    return ", ".join(f"{s[:8]} p{p}" for s, p in pages[:6]) + (" ..." if len(pages) > 6 else "")


def gold_warnings(gold: list[Row], infos: dict[str, FileInfo]) -> list[str]:
    """Gold pages in a skipped or duplicate file, or past the end of the file."""
    out = []
    for sha in sorted({g.sha for g in gold}):
        info = infos.get(sha)
        if info is None:
            continue
        pages = sorted({g.page for g in gold if g.sha == sha})
        if info.status == "skipped":
            out.append(f"gold file {sha[:8]} is skipped (not extracted): pages {pages} not scored")
        elif info.canonical != sha:
            out.append(
                f"gold file {sha[:8]} is a duplicate of {info.canonical[:8]}: pages {pages} are "
                "scored on that file's rows. Prefer labelling the canonical file."
            )
        if info.pages is not None:
            bad = [p for p in pages if p > info.pages]
            if bad:
                out.append(f"gold file {sha[:8]} has {info.pages} pages, gold has page {bad}")
    return out


def run_eval(
    con: duckdb.DuckDBPyConnection,
    gold: list[Row],
    methods: list[str],
    price_in: Decimal | None,
    price_out: Decimal | None,
) -> Report:
    """Score each method, then the tiered estimate. The tiered row is in the table too."""
    infos = file_infos(con)
    table, mismatches, results = [], [], {}
    notes = gold_warnings(gold, infos)
    for m in methods:
        res = score_method(con, m, gold, infos)
        results[m] = res
        data = res.scope.data_pages
        model = ""
        if m == "llm":
            model = ", ".join(sorted(llm_use(con, data, price_in, price_out).models))
        table.append(table_row(res, method_cost(con, m, data, price_in, price_out), model))
        mismatches.extend(res.mismatches)
        s = res.scope
        for label, pages in (
            ("in a skipped file (not scored)", s.skipped),
            ("unread: no rows on a partial file (left for OCR), not counted as missed", s.unread),
            ("never processed by this method (not scored)", s.not_run),
        ):
            if pages:
                notes.append(f"{m}: {len(pages)} gold pages {label}: {_short(pages)}")
        if res.legacy_links:
            notes.append(
                f"{m}: {res.legacy_links} links with no page (made before PR 3) were skipped; "
                "re-run extraction with --force"
            )
    tier, info = tiered_estimate(con, gold, infos, price_in, price_out)
    table.append(table_row(tier, (info["cost"], info["unit"], "")))
    table[-1]["method"] = "tiered_estimate"
    share = _pct(_ratio(info["routed_pages"], info["pages"]))
    notes.append(
        f"Tiered estimate (file-level, the quality gate's routing): {info['routed_files']} of "
        f"{info['files']} files are partial/suspect/failed and would go to the LLM: "
        f"{info['routed_pages']} of {info['pages']} pages ({share}). Accuracy combines text rows "
        f"(files that passed) and llm rows (routed files: {info['llm_scored_pages']} of "
        f"{info['gold_routed_pages']} routed gold pages have an llm run)."
    )
    notes.append(
        "Silent errors in files with status done are exactly what the gold pages find, and the "
        "tiered estimate cannot avoid them: read its recall next to the text row."
    )
    if "llm" in methods:
        pages = {(infos[s].canonical, p) for s, p in {(g.sha, g.page) for g in gold} if s in infos}
        spend = llm_total_spend(con, pages, price_in, price_out)
        notes.append(f"LLM spend on gold pages, all runs and errors included: {spend}")
    zeros = sum(r.leading_zero_only for r in results.values())
    if zeros:
        notes.append(
            f"check_number_leading_zero_only: {zeros} check numbers differ from gold only by "
            "leading zeros. Counted as wrong, but check the gold file (spreadsheets drop zeros)."
        )
    return Report(table, mismatches, notes, results, tier)
