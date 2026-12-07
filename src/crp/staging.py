"""Staging tables in the same DuckDB file as the manifest."""

from decimal import Decimal

import duckdb

from crp.models import ExtractedRow, RejectedRow

SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS rows_extracted (
        row_id          VARCHAR NOT NULL,
        extract_method  VARCHAR NOT NULL,
        agency_id       VARCHAR NOT NULL,
        source_sha256   VARCHAR NOT NULL,
        page            INTEGER NOT NULL,
        payment_date    DATE    NOT NULL,
        check_number    VARCHAR NOT NULL,
        vendor_name     VARCHAR NOT NULL,
        amount          DECIMAL(18, 2) NOT NULL,
        description     VARCHAR,
        wrap_lines      INTEGER NOT NULL DEFAULT 0,
        seq             INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (row_id, extract_method)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rows_rejected (
        agency_id       VARCHAR NOT NULL,
        source_sha256   VARCHAR NOT NULL,
        page            INTEGER NOT NULL,
        raw_line        VARCHAR NOT NULL,
        reason          VARCHAR NOT NULL,
        extract_method  VARCHAR NOT NULL
    )
    """,
    # One row per (file, method): what the extractor saw, and the total the register printed.
    """
    CREATE TABLE IF NOT EXISTS file_extracts (
        source_sha256   VARCHAR NOT NULL,
        extract_method  VARCHAR NOT NULL,
        pages           INTEGER NOT NULL,
        scanned_pages   INTEGER NOT NULL,
        printed_total   DECIMAL(18, 2),
        pages_extracted INTEGER,
        PRIMARY KEY (source_sha256, extract_method)
    )
    """,
    # Every file a row appeared in, so a file's own rows are known even when a later file
    # (year-to-date registers repeat old rows) took the row over in rows_extracted.
    """
    CREATE TABLE IF NOT EXISTS file_rows (
        source_sha256   VARCHAR NOT NULL,
        row_id          VARCHAR NOT NULL,
        extract_method  VARCHAR NOT NULL,
        page            INTEGER NOT NULL,
        seq             INTEGER NOT NULL,
        PRIMARY KEY (source_sha256, row_id, extract_method)
    )
    """,
    # Which pages each method really read (decision 37). A page with no rows is still listed.
    """
    CREATE TABLE IF NOT EXISTS file_pages (
        source_sha256   VARCHAR NOT NULL,
        extract_method  VARCHAR NOT NULL,
        page            INTEGER NOT NULL,
        PRIMARY KEY (source_sha256, extract_method, page)
    )
    """,
    # OCR only: how each page was rendered and how long tesseract took.
    """
    CREATE TABLE IF NOT EXISTS ocr_pages (
        source_sha256   VARCHAR NOT NULL,
        page            INTEGER NOT NULL,
        dpi             INTEGER NOT NULL,
        ocr_seconds     DOUBLE  NOT NULL,
        PRIMARY KEY (source_sha256, page)
    )
    """,
    # One row per API call, kept across re-runs because every call was paid for.
    """
    CREATE TABLE IF NOT EXISTS llm_calls (
        source_sha256   VARCHAR NOT NULL,
        page            INTEGER NOT NULL,
        extract_method  VARCHAR NOT NULL,
        input_kind      VARCHAR NOT NULL,
        model           VARCHAR NOT NULL,
        input_tokens    INTEGER NOT NULL,
        output_tokens   INTEGER NOT NULL,
        latency_seconds DOUBLE  NOT NULL,
        created_at      TIMESTAMPTZ NOT NULL
    )
    """,
    # One row per check run. validate.py replaces a method's rows on every run.
    """
    CREATE TABLE IF NOT EXISTS validation_results (
        scope           VARCHAR NOT NULL,
        source_sha256   VARCHAR NOT NULL,
        row_id          VARCHAR,
        extract_method  VARCHAR NOT NULL,
        check_name      VARCHAR NOT NULL,
        passed          BOOLEAN NOT NULL,
        detail          VARCHAR NOT NULL
    )
    """,
    # Stage 5. One row per payment per file, from the method chosen for each page (decision 37).
    # Rebuilt by `crp finalize`. vendor_id is filled in by `crp match`.
    """
    CREATE TABLE IF NOT EXISTS rows_final (
        row_id          VARCHAR NOT NULL,
        agency_id       VARCHAR NOT NULL,
        source_sha256   VARCHAR NOT NULL,
        payment_date    DATE    NOT NULL,
        check_number    VARCHAR NOT NULL,
        vendor_name_raw VARCHAR NOT NULL,
        vendor_name_norm VARCHAR NOT NULL,
        amount          DECIMAL(18, 2) NOT NULL,
        description     VARCHAR,
        chosen_method   VARCHAR NOT NULL,
        final_status    VARCHAR NOT NULL,
        vendor_id       VARCHAR,
        validation_flags VARCHAR DEFAULT '',
        is_void         BOOLEAN DEFAULT FALSE,
        PRIMARY KEY (source_sha256, row_id)
    )
    """,
    # Facts about how the tables were built. `crp match` writes vendor_scope (agency or global).
    """
    CREATE TABLE IF NOT EXISTS pipeline_meta (
        key             VARCHAR PRIMARY KEY,
        value           VARCHAR NOT NULL
    )
    """,
    # Rebuilt by `crp match`.
    """
    CREATE TABLE IF NOT EXISTS vendors (
        vendor_id       VARCHAR PRIMARY KEY,
        canonical_name  VARCHAR NOT NULL,
        agency_id       VARCHAR,
        n_names         INTEGER NOT NULL,
        n_rows          INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS vendor_aliases (
        vendor_id        VARCHAR NOT NULL,
        vendor_name_norm VARCHAR NOT NULL,
        n_rows           INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS vendor_review_pairs (
        a         VARCHAR NOT NULL,
        b         VARCHAR NOT NULL,
        score     DOUBLE  NOT NULL,
        agency_id VARCHAR
    )
    """,
]
# Columns added after the first release of a table. CREATE IF NOT EXISTS leaves old files alone.
MIGRATIONS = [
    "ALTER TABLE rows_extracted ADD COLUMN IF NOT EXISTS seq INTEGER DEFAULT 0",
    "ALTER TABLE file_extracts ADD COLUMN IF NOT EXISTS pages_extracted INTEGER",
    "ALTER TABLE rows_final ADD COLUMN IF NOT EXISTS validation_flags VARCHAR DEFAULT ''",
    "ALTER TABLE rows_final ADD COLUMN IF NOT EXISTS is_void BOOLEAN DEFAULT FALSE",
]

ROW_COLUMNS = (
    "row_id, extract_method, agency_id, source_sha256, page, payment_date, check_number, "
    "vendor_name, amount, description, wrap_lines, seq"
)
REJECT_COLUMNS = "agency_id, source_sha256, page, raw_line, reason, extract_method"


def _row_params(r: ExtractedRow, seq: int) -> list:
    return [
        r.row_id, r.extract_method, r.agency_id, r.source_sha256, r.page,
        r.payment_date, r.check_number, r.vendor_name, r.amount, r.description,
        r.wrap_lines, seq,
    ]  # fmt: skip


def _reject_params(r: RejectedRow) -> list:
    return [r.agency_id, r.source_sha256, r.page, r.raw_line, r.reason, r.extract_method]


class Staging:
    def __init__(self, con: duckdb.DuckDBPyConnection):
        self.con = con
        for statement in SCHEMA + MIGRATIONS:
            con.execute(statement)

    def replace_file(
        self,
        sha256: str,
        method: str,
        rows: list[ExtractedRow],
        rejects: list[RejectedRow],
        *,
        pages: int,
        scanned_pages: int,
        printed_total: Decimal | None,
        pages_extracted: int | None = None,
        pages_read: list[int] | None = None,
    ) -> None:
        """Swap in this file's output for one method. Running it twice gives the same tables.

        pages_extracted is how many pages the method really read. validate.py only compares the
        row sum with the printed total when that is every page. Text extraction skips scanned
        pages, so its default is pages minus scanned_pages.
        """
        if pages_extracted is None:
            pages_extracted = pages - scanned_pages
        if pages_read is None:
            pages_read = list(range(1, pages + 1)) if pages_extracted >= pages else []
        c = self.con
        c.execute("BEGIN")
        try:
            c.execute(
                "DELETE FROM rows_extracted WHERE source_sha256 = ? AND extract_method = ?",
                [sha256, method],
            )
            c.execute(
                "DELETE FROM file_rows WHERE source_sha256 = ? AND extract_method = ?",
                [sha256, method],
            )
            c.execute(
                "DELETE FROM file_pages WHERE source_sha256 = ? AND extract_method = ?",
                [sha256, method],
            )
            c.execute(
                "DELETE FROM rows_rejected WHERE source_sha256 = ? AND extract_method = ?",
                [sha256, method],
            )
            c.execute(
                "DELETE FROM file_extracts WHERE source_sha256 = ? AND extract_method = ?",
                [sha256, method],
            )
            # INSERT OR REPLACE: a payment already staged from an overlapping file is kept once.
            if rows:  # executemany refuses an empty list
                c.executemany(
                    f"INSERT OR REPLACE INTO rows_extracted ({ROW_COLUMNS}) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    [_row_params(r, i) for i, r in enumerate(rows)],
                )
                c.executemany(
                    "INSERT INTO file_rows VALUES (?,?,?,?,?)",
                    [[sha256, r.row_id, method, r.page, i] for i, r in enumerate(rows)],
                )
            if pages_read:
                c.executemany(
                    "INSERT INTO file_pages VALUES (?,?,?)",
                    [[sha256, method, p] for p in sorted(set(pages_read))],
                )
            if rejects:
                c.executemany(
                    f"INSERT INTO rows_rejected ({REJECT_COLUMNS}) VALUES (?,?,?,?,?,?)",
                    [_reject_params(r) for r in rejects],
                )
            c.execute(
                "INSERT INTO file_extracts VALUES (?,?,?,?,?,?)",
                [sha256, method, pages, scanned_pages, printed_total, pages_extracted],
            )
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise

    def replace_ocr_pages(self, sha256: str, pages: list[tuple[int, int, float]]) -> None:
        """pages: (page, dpi, seconds)."""
        self.con.execute("DELETE FROM ocr_pages WHERE source_sha256 = ?", [sha256])
        if pages:
            self.con.executemany(
                "INSERT INTO ocr_pages VALUES (?,?,?,?)", [[sha256, *p] for p in pages]
            )

    def add_llm_calls(self, sha256: str, calls: list) -> None:
        if calls:
            self.con.executemany(
                "INSERT INTO llm_calls VALUES (?,?,?,?,?,?,?,?,?)",
                [
                    [sha256, c.page, "llm", c.input_kind, c.model, c.input_tokens,
                     c.output_tokens, c.latency_seconds, c.created_at]
                    for c in calls
                ],
            )  # fmt: skip
