"""Run an extraction method over the files in the manifest."""

import logging
import uuid
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path

from crp.extract.quality import assess
from crp.extract.text_pdf import METHOD, FileResult, extract_pdf
from crp.manifest import FileRow, Manifest
from crp.staging import LlmCall, Staging

log = logging.getLogger("crp.extract")

# Which manifest status column each method writes. Text keeps extract_status (decision 32).
STATUS_COLUMN = {"text": "extract_status", "ocr": "ocr_status", "llm": "llm_status"}


@dataclass
class Summary:
    files: int = 0
    failed: int = 0
    pages: int = 0
    scanned_skipped: int = 0  # text method: pages with no text layer, left for OCR
    rows: int = 0
    rejects: int = 0
    suspect: int = 0
    skipped: int = 0  # recognised layout that is not extracted on purpose
    duplicate: int = 0  # same text as another file
    partial: int = 0  # not every page was read
    method: str = METHOD
    # llm only
    provider: str = ""
    model: str = ""
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: Decimal | None = None
    stopped: str = ""  # why the run ended early, if it did
    error: bool = False  # it ended early because of an error (not a page limit)

    def line(self) -> str:
        if self.method == "text":
            return (
                f"files={self.files} failed={self.failed} pages={self.pages} "
                f"scanned_pages_skipped={self.scanned_skipped} rows={self.rows} "
                f"rejects={self.rejects} suspect={self.suspect} skipped={self.skipped} "
                f"duplicate={self.duplicate}"
            )
        text = (
            f"method={self.method} files={self.files} failed={self.failed} pages={self.pages} "
            f"rows={self.rows} rejects={self.rejects} partial={self.partial} "
            f"suspect={self.suspect} skipped={self.skipped}"
        )
        if self.method == "llm":
            text += (
                f" provider={self.provider} model={self.model} calls={self.calls} "
                f"input_tokens={self.input_tokens} output_tokens={self.output_tokens}"
            )
            if self.cost is not None:
                text += f" cost_usd={self.cost:.4f}"
        if self.stopped:
            text += f" stopped=({self.stopped})"
        return text


def _stage_file(
    manifest: Manifest,
    staging: Staging,
    f: FileRow,
    result: FileResult,
    status: str,
    reason: str | None,
    *,
    rows=None,
    rejects=None,
    printed_total: Decimal | None = None,
    text_sha256: str | None = None,
    duplicate_of: str | None = None,
    ocr_pages: list[tuple[int, int, float]] | None = None,
    llm_calls: list[LlmCall] | None = None,
) -> None:
    """Rows, rejects, the method's side tables and the status commit together or not at all."""
    con = manifest.con
    con.execute("BEGIN")
    try:
        staging.replace_file(
            f.sha256, result.method,
            result.rows if rows is None else rows,
            result.rejects if rejects is None else rejects,
            pages=result.pages, scanned_pages=len(result.scanned_pages),
            printed_total=printed_total, layout=result.layout, text_sha256=text_sha256,
            duplicate_of=duplicate_of, pages_extracted=result.pages_extracted,
            ocr_pages=ocr_pages, llm_calls=llm_calls, manage_transaction=False,
        )  # fmt: skip
        manifest.set_status(f.url, f.sha256, STATUS_COLUMN[result.method], status, reason)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


def _record_failure(manifest: Manifest, f: FileRow, method: str, e: Exception) -> None:
    """One bad file (corrupt PDF, DB error) must not stop the others."""
    message = f"{type(e).__name__}: {e}"[:500]
    log.error("failed %s: %s", f.url, message)
    try:
        manifest.set_status(f.url, f.sha256, STATUS_COLUMN[method], "failed", message)
    except Exception:
        log.exception("could not record the failure of %s", f.url)


def _count(summary: Summary, result: FileResult, status: str, rows: int, rejects: int) -> None:
    summary.pages += result.pages if result.method == "text" else result.pages_extracted
    summary.scanned_skipped += len(result.scanned_pages) if result.method == "text" else 0
    summary.rows += rows
    summary.rejects += rejects
    if status == "failed":
        summary.failed += 1
    elif status in ("suspect", "skipped", "duplicate", "partial"):
        setattr(summary, status, getattr(summary, status) + 1)


def run_text(
    manifest: Manifest,
    *,
    agency: str | None = None,
    force: bool = False,
    retry_failed: bool = False,
    layouts: dict[str, str] | None = None,
) -> Summary:
    """layouts maps agency_id to a layout name that overrides detection (sources.csv)."""
    staging = Staging(manifest.con)
    summary = Summary()
    for f in manifest.files_to_extract(agency, force, retry_failed):
        summary.files += 1
        try:
            result = extract_pdf(
                Path(f.raw_path), f.agency_id, f.sha256, (layouts or {}).get(f.agency_id)
            )
            status, reason = assess(result)
            rows, rejects = result.rows, result.rejects
            duplicate_of = None
            if status in ("done", "suspect", "partial") and result.text_sha256:
                duplicate_of = staging.other_file_with_text(result.text_sha256, METHOD, f.sha256)
            if duplicate_of:
                status, reason = "duplicate", f"identical text to file {duplicate_of}"
                rows, rejects = [], []  # the other file already staged these payments
            _stage_file(
                manifest, staging, f, result, status, reason, rows=rows, rejects=rejects,
                printed_total=result.printed_total, text_sha256=result.text_sha256 or None,
                duplicate_of=duplicate_of,
            )  # fmt: skip
        except Exception as e:
            _record_failure(manifest, f, "text", e)
            summary.failed += 1
            continue
        log.info(
            "%s %s [%s]: %d rows, %d rejects, scanned pages %s%s",
            status, f.url, result.layout, len(rows), len(rejects),
            result.scanned_pages or "none", f" ({reason})" if reason else "",
        )  # fmt: skip
        _count(summary, result, status, len(rows), len(rejects))
    return summary


def run_ocr(
    manifest: Manifest,
    *,
    agency: str | None = None,
    force: bool = False,
    retry_failed: bool = False,
    layouts: dict[str, str] | None = None,
    dpi: int = 300,
) -> Summary:
    """OCR the files whose text extraction was partial, suspect or failed (all with force)."""
    from crp.extract.ocr import extract_pdf_ocr, require_ocr  # lazy: the `ocr` extra

    require_ocr()
    staging = Staging(manifest.con)
    summary = Summary(method="ocr")
    files = manifest.files_to_extract(
        agency, force, retry_failed, "ocr_status", only_suspect=not force
    )
    for f in files:
        summary.files += 1
        try:
            result = extract_pdf_ocr(
                Path(f.raw_path), f.agency_id, f.sha256, (layouts or {}).get(f.agency_id), dpi
            )
            status, reason = assess(result)
            _stage_file(
                manifest, staging, f, result, status, reason,
                printed_total=result.printed_total, ocr_pages=result.page_stats,
            )  # fmt: skip
        except Exception as e:
            _record_failure(manifest, f, "ocr", e)
            summary.failed += 1
            continue
        seconds = sum(s for _, _, s in result.page_stats)
        log.info(
            "%s %s [%s]: %d rows, %d rejects, %d pages in %.0fs%s",
            status, f.url, result.layout, len(result.rows), len(result.rejects),
            len(result.page_stats), seconds, f" ({reason})" if reason else "",
        )  # fmt: skip
        _count(summary, result, status, len(result.rows), len(result.rejects))
    return summary


def _cost(call: LlmCall, price_in: Decimal | None, price_out: Decimal | None) -> Decimal | None:
    """Dollars for one call, only when both prices are set and the provider reported tokens."""
    if price_in is None or price_out is None:
        return None
    if call.input_tokens is None or call.output_tokens is None:
        return None
    return (price_in * call.input_tokens + price_out * call.output_tokens) / Decimal(1_000_000)


def _text_total(manifest: Manifest, sha256: str) -> Decimal | None:
    """The total the text method read from the same file, if it ran."""
    row = manifest.con.execute(
        "SELECT printed_total FROM file_extracts WHERE source_sha256 = ? AND extract_method = ?",
        [sha256, METHOD],
    ).fetchone()
    return row[0] if row else None


def run_llm(
    manifest: Manifest,
    extractor,
    *,
    agency: str | None = None,
    force: bool = False,
    retry_failed: bool = False,
    only_suspect: bool = False,
    pages: set[int] | None = None,
    limit_pages: int | None = None,
    price_in: Decimal | None = None,
    price_out: Decimal | None = None,
    run_id: str | None = None,
) -> Summary:
    """Read files with a language model. limit_pages caps the pages read over the whole run."""
    run_id = run_id or str(uuid.uuid4())
    staging = Staging(manifest.con)
    provider = extractor.provider
    summary = Summary(method="llm", provider=provider.name, model=provider.model)
    left = limit_pages
    for f in manifest.files_to_extract(agency, force, retry_failed, "llm_status", only_suspect):
        if left is not None and left <= 0:
            summary.stopped = f"page limit of {limit_pages} reached"
            break
        summary.files += 1
        try:
            result = extractor.extract_pdf(
                Path(f.raw_path), f.agency_id, f.sha256, pages=pages, limit_pages=left
            )
        except Exception as e:
            _record_failure(manifest, f, "llm", e)
            summary.failed += 1
            continue
        if left is not None:
            left -= result.pages_attempted
        calls = [
            replace(c, run_id=run_id, cost_usd=_cost(c, price_in, price_out))
            for c in result.calls
        ]
        summary.calls += len(calls)
        summary.input_tokens += sum(c.input_tokens or 0 for c in calls)
        summary.output_tokens += sum(c.output_tokens or 0 for c in calls)
        if price_in is not None and price_out is not None:
            summary.cost = (summary.cost or Decimal(0)) + sum(
                (c.cost_usd or Decimal(0) for c in calls), Decimal(0)
            )
        # The total is never the model's: take the text method's, else what the page lines printed.
        text_total = _text_total(manifest, f.sha256)
        if text_total is not None:
            result.printed_total = text_total
        status, reason = assess(result)
        if result.error:
            # The model service failed in a way that would fail again. Keep what was read.
            status = "partial" if result.rows else "failed"
            reason = "; ".join(p for p in (reason, f"stopped: {result.error}") if p)
        try:
            _stage_file(
                manifest, staging, f, result, status, reason,
                printed_total=result.printed_total, llm_calls=calls,
            )  # fmt: skip
        except Exception as e:
            _record_failure(manifest, f, "llm", e)
            summary.failed += 1
            continue
        log.info(
            "%s %s: %d rows, %d rejects, %d calls%s",
            status, f.url, len(result.rows), len(result.rejects), len(calls),
            f" ({reason})" if reason else "",
        )  # fmt: skip
        _count(summary, result, status, len(result.rows), len(result.rejects))
        if result.error:
            summary.stopped = result.error[:200]
            summary.error = True
            break
    return summary
