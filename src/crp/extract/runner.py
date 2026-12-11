"""Run an extraction method over the files in the manifest."""

import logging
from dataclasses import dataclass
from pathlib import Path

from crp.extract.quality import assess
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
    suspect: int = 0
    skipped: int = 0  # recognised layout that is not extracted on purpose
    duplicate: int = 0  # same text as another file

    def line(self) -> str:
        return (
            f"files={self.files} failed={self.failed} pages={self.pages} "
            f"scanned_pages_skipped={self.scanned_skipped} rows={self.rows} rejects={self.rejects} "
            f"suspect={self.suspect} skipped={self.skipped} duplicate={self.duplicate}"
        )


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
    con = manifest.con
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
            # Rows, rejects and status commit together or not at all.
            con.execute("BEGIN")
            try:
                staging.replace_file(
                    f.sha256, METHOD, rows, rejects,
                    pages=result.pages, scanned_pages=len(result.scanned_pages),
                    printed_total=result.printed_total, layout=result.layout,
                    text_sha256=result.text_sha256 or None, duplicate_of=duplicate_of,
                    manage_transaction=False,
                )  # fmt: skip
                manifest.set_extract_status(f.url, f.sha256, status, reason)
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
        except Exception as e:  # one bad file (corrupt PDF, DB error) must not stop the others
            message = f"{type(e).__name__}: {e}"[:500]
            log.error("failed %s: %s", f.url, message)
            try:
                manifest.set_extract_status(f.url, f.sha256, "failed", message)
            except Exception:
                log.exception("could not record the failure of %s", f.url)
            summary.failed += 1
            continue
        log.info(
            "%s %s [%s]: %d rows, %d rejects, scanned pages %s%s",
            status, f.url, result.layout, len(rows), len(rejects),
            result.scanned_pages or "none", f" ({reason})" if reason else "",
        )  # fmt: skip
        summary.pages += result.pages
        summary.scanned_skipped += len(result.scanned_pages)
        summary.rows += len(rows)
        summary.rejects += len(rejects)
        if status == "suspect":
            summary.suspect += 1
        elif status == "skipped":
            summary.skipped += 1
        elif status == "duplicate":
            summary.duplicate += 1
        elif status == "failed":
            summary.failed += 1
    return summary
