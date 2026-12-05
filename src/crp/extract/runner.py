"""Run an extraction method over the files in the manifest."""

import logging
from dataclasses import dataclass
from pathlib import Path

from crp.extract.text_pdf import METHOD, extract_pdf
from crp.manifest import Manifest
from crp.staging import Staging

log = logging.getLogger("crp.extract")


@dataclass
class Summary:
    files: int = 0
    failed: int = 0
    pages: int = 0
    scanned_skipped: int = 0  # left for PR 3 (OCR)
    rows: int = 0
    rejects: int = 0

    def line(self) -> str:
        return (
            f"files={self.files} failed={self.failed} pages={self.pages} "
            f"scanned_pages_skipped={self.scanned_skipped} rows={self.rows} rejects={self.rejects}"
        )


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
