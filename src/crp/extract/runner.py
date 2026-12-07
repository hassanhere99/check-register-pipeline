"""Run an extraction method over the files in the manifest."""

import logging
from dataclasses import dataclass
from pathlib import Path

from crp.extract import llm, ocr
from crp.extract.text_pdf import METHOD, extract_pdf
from crp.manifest import Manifest
from crp.staging import Staging

log = logging.getLogger("crp.extract")


@dataclass
class Summary:
    files: int = 0
    failed: int = 0
    pages: int = 0
    scanned_skipped: int = 0  # text method: pages it could not read (the OCR and LLM methods can)
    pages_read: int = 0  # ocr and llm: pages actually sent to the method
    rows: int = 0
    rejects: int = 0
    input_tokens: int = 0
    output_tokens: int = 0

    def line(self) -> str:
        out = (
            f"files={self.files} failed={self.failed} pages={self.pages} "
            f"scanned_pages_skipped={self.scanned_skipped} rows={self.rows} rejects={self.rejects}"
        )
        if self.pages_read:
            out += f" pages_read={self.pages_read}"
        if self.input_tokens or self.output_tokens:
            out += f" input_tokens={self.input_tokens} output_tokens={self.output_tokens}"
        return out


def run_text(manifest: Manifest, *, agency: str | None = None, force: bool = False) -> Summary:
    staging = Staging(manifest.con)
    summary = Summary()
    for f in manifest.files_to_extract(agency, force):
        summary.files += 1
        try:
            result = extract_pdf(Path(f.raw_path), f.agency_id, f.sha256)
        except Exception as e:  # a corrupt or encrypted PDF must not stop the other files
            log.error("failed %s: %s", f.url, e)
            manifest.set_extract_status(f.url, f.sha256, "failed")
            summary.failed += 1
            continue
        staging.replace_file(
            f.sha256, METHOD, result.rows, result.rejects,
            pages=result.pages, scanned_pages=len(result.scanned_pages),
            printed_total=result.printed_total,
            pages_read=[p for p in range(1, result.pages + 1) if p not in result.scanned_pages],
        )  # fmt: skip
        status = "partial" if result.scanned_pages else "done"
        manifest.set_extract_status(f.url, f.sha256, status)
        log.info(
            "%s %s: %d rows, %d rejects, scanned pages %s",
            status,
            f.url,
            len(result.rows),
            len(result.rejects),
            result.scanned_pages or "none",
        )
        summary.pages += result.pages
        summary.scanned_skipped += len(result.scanned_pages)
        summary.rows += len(result.rows)
        summary.rejects += len(result.rejects)
    return summary


def run_ocr(
    manifest: Manifest,
    *,
    agency: str | None = None,
    force: bool = False,
    dpi: int = ocr.DEFAULT_DPI,
    all_pages: bool = False,
) -> Summary:
    """ocr_status: done, skipped (nothing to OCR) or failed. Idempotent per file."""
    staging = Staging(manifest.con)
    summary = Summary()
    for f in manifest.files_to_extract(agency, force, "ocr_status"):
        summary.files += 1
        try:
            result = ocr.extract_pdf_ocr(
                Path(f.raw_path), f.agency_id, f.sha256, dpi=dpi, all_pages=all_pages
            )
        except Exception as e:
            log.error("ocr failed %s: %s", f.url, e)
            manifest.set_status(f.url, f.sha256, "failed", "ocr_status")
            summary.failed += 1
            continue
        staging.replace_file(
            f.sha256, ocr.METHOD, result.rows, result.rejects,
            pages=result.pages, scanned_pages=len(result.scanned_pages),
            printed_total=result.printed_total, pages_extracted=len(result.ocr_pages),
            pages_read=result.ocr_pages,
        )  # fmt: skip
        staging.replace_ocr_pages(f.sha256, result.page_stats)
        status = "done" if result.ocr_pages else "skipped"
        manifest.set_status(f.url, f.sha256, status, "ocr_status")
        log.info(
            "ocr %s %s: %d rows, %d rejects", status, f.url, len(result.rows), len(result.rejects)
        )
        summary.pages += result.pages
        summary.pages_read += len(result.ocr_pages)
        summary.rows += len(result.rows)
        summary.rejects += len(result.rejects)
    return summary


def run_llm(
    manifest: Manifest,
    extractor: llm.LlmExtractor,
    *,
    agency: str | None = None,
    force: bool = False,
) -> Summary:
    """llm_status: done, partial (a page failed after retries) or failed."""
    staging = Staging(manifest.con)
    summary = Summary()
    for f in manifest.files_to_extract(agency, force, "llm_status"):
        summary.files += 1

        def record(call: llm.LlmCall, sha: str = f.sha256) -> None:
            # Written as each call returns. llm_calls is an append-only spend log, so it is not
            # part of the file's replace_file transaction and a failed file keeps its calls.
            staging.add_llm_calls(sha, [call])
            summary.input_tokens += call.input_tokens
            summary.output_tokens += call.output_tokens

        try:
            result = extractor.extract_pdf(Path(f.raw_path), f.agency_id, f.sha256, record)
        except Exception as e:  # e.g. a bad API key, or a PDF that cannot be opened
            log.error("llm failed %s: %s", f.url, e)
            manifest.set_status(f.url, f.sha256, "failed", "llm_status")
            summary.failed += 1
            continue
        staging.replace_file(
            f.sha256, llm.METHOD, result.rows, result.rejects,
            pages=result.pages, scanned_pages=len(result.scanned_pages),
            printed_total=result.printed_total,
            pages_extracted=result.pages - len(result.failed_pages),
            pages_read=[p for p in range(1, result.pages + 1) if p not in result.failed_pages],
        )  # fmt: skip
        status = "partial" if result.failed_pages else "done"
        manifest.set_status(f.url, f.sha256, status, "llm_status")
        log.info(
            "llm %s %s: %d rows, %d rejects", status, f.url, len(result.rows), len(result.rejects)
        )
        summary.pages += result.pages
        summary.pages_read += result.pages - len(result.failed_pages)
        summary.rows += len(result.rows)
        summary.rejects += len(result.rejects)
    return summary
