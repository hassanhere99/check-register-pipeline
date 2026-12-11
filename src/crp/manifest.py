"""The manifest: one DuckDB table, one row per (url, content hash)."""

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import duckdb

# One status column per later stage. NULL means "not done yet"; later PRs fill them in.
SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    url                   VARCHAR NOT NULL,
    agency_id             VARCHAR NOT NULL,
    sha256                VARCHAR NOT NULL,
    content_type_detected VARCHAR NOT NULL,
    size_bytes            BIGINT  NOT NULL,
    fetched_at            TIMESTAMPTZ NOT NULL,
    http_etag             VARCHAR,
    http_last_modified    VARCHAR,
    raw_path              VARCHAR NOT NULL,
    extract_status        VARCHAR,
    ocr_status            VARCHAR,
    llm_status            VARCHAR,
    standardize_status    VARCHAR,
    load_status           VARCHAR,
    PRIMARY KEY (url, sha256)
)
"""


@dataclass
class FileRow:
    url: str
    agency_id: str
    sha256: str
    raw_path: str


class Manifest:
    def __init__(self, db_path: Path | str):
        if str(db_path) != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.con = duckdb.connect(str(db_path))
        self.con.execute(SCHEMA)
        # Added in PR 2: why extract_status is what it is (suspect, skipped, failed, duplicate).
        self.con.execute("ALTER TABLE files ADD COLUMN IF NOT EXISTS extract_reason VARCHAR")

    def has(self, url: str, sha256: str) -> bool:
        row = self.con.execute(
            "SELECT 1 FROM files WHERE url = ? AND sha256 = ?", [url, sha256]
        ).fetchone()
        return row is not None

    def known_url(self, url: str) -> bool:
        return self.con.execute("SELECT 1 FROM files WHERE url = ?", [url]).fetchone() is not None

    def validators(self, url: str) -> tuple[str | None, str | None]:
        """ETag and Last-Modified of the newest stored version of this URL."""
        row = self.con.execute(
            "SELECT http_etag, http_last_modified FROM files WHERE url = ? "
            "ORDER BY fetched_at DESC LIMIT 1",
            [url],
        ).fetchone()
        return row if row else (None, None)

    def add(
        self,
        *,
        url: str,
        agency_id: str,
        sha256: str,
        content_type: str,
        size_bytes: int,
        etag: str | None,
        last_modified: str | None,
        raw_path: Path,
    ) -> bool:
        """Insert a row. Returns False if (url, sha256) is already there."""
        if self.has(url, sha256):
            return False
        self.con.execute(
            "INSERT INTO files (url, agency_id, sha256, content_type_detected, size_bytes, "
            "fetched_at, http_etag, http_last_modified, raw_path) VALUES (?,?,?,?,?,?,?,?,?)",
            [url, agency_id, sha256, content_type, size_bytes, datetime.now(UTC),
             etag, last_modified, str(raw_path)],
        )  # fmt: skip
        return True

    def files_to_extract(
        self, agency_id: str | None, force: bool, retry_failed: bool = False
    ) -> list[FileRow]:
        """PDFs not yet extracted, oldest first.

        force: all PDFs. retry_failed: only those whose status is failed or suspect.
        """
        sql = (
            "SELECT url, agency_id, sha256, raw_path FROM files WHERE content_type_detected = 'pdf'"
        )
        params: list[str] = []
        if force:
            pass
        elif retry_failed:
            sql += " AND extract_status IN ('failed', 'suspect')"
        else:
            sql += " AND extract_status IS NULL"
        if agency_id:
            sql += " AND agency_id = ?"
            params.append(agency_id)
        rows = self.con.execute(sql + " ORDER BY fetched_at", params).fetchall()
        return [FileRow(*r) for r in rows]

    def set_extract_status(
        self, url: str, sha256: str, status: str, reason: str | None = None
    ) -> None:
        self.con.execute(
            "UPDATE files SET extract_status = ?, extract_reason = ? WHERE url = ? AND sha256 = ?",
            [status, reason, url, sha256],
        )

    def close(self) -> None:
        self.con.close()
