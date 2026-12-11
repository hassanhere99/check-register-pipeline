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
        PRIMARY KEY (source_sha256, extract_method)
    )
    """,
]

# Added after the first PR 2 version. Each ALTER is a no-op on a database that has the column.
MIGRATIONS = [
    "ALTER TABLE rows_extracted ADD COLUMN IF NOT EXISTS account_number VARCHAR",
    "ALTER TABLE rows_extracted ADD COLUMN IF NOT EXISTS account_name VARCHAR",
    "ALTER TABLE rows_extracted ADD COLUMN IF NOT EXISTS fund VARCHAR",
    "ALTER TABLE rows_extracted ADD COLUMN IF NOT EXISTS department VARCHAR",
    "ALTER TABLE rows_extracted ADD COLUMN IF NOT EXISTS invoice_number VARCHAR",
    "ALTER TABLE rows_extracted ADD COLUMN IF NOT EXISTS flags VARCHAR",
    "ALTER TABLE file_extracts ADD COLUMN IF NOT EXISTS layout VARCHAR",
    "ALTER TABLE file_extracts ADD COLUMN IF NOT EXISTS text_sha256 VARCHAR",
    "ALTER TABLE file_extracts ADD COLUMN IF NOT EXISTS duplicate_of VARCHAR",
]

# Which files contain a payment. rows_extracted.source_sha256 is only "a file that has it".
ROW_SOURCES = """
CREATE TABLE IF NOT EXISTS row_sources (
    row_id          VARCHAR NOT NULL,
    extract_method  VARCHAR NOT NULL,
    source_sha256   VARCHAR NOT NULL,
    PRIMARY KEY (row_id, extract_method, source_sha256)
)
"""
BACKFILL_SOURCES = """
INSERT INTO row_sources
SELECT r.row_id, r.extract_method, r.source_sha256 FROM rows_extracted r
WHERE NOT EXISTS (
    SELECT 1 FROM row_sources s WHERE s.row_id = r.row_id AND s.extract_method = r.extract_method
)
"""

ROW_COLUMNS = (
    "row_id, extract_method, agency_id, source_sha256, page, payment_date, check_number, "
    "vendor_name, amount, description, wrap_lines, account_number, account_name, fund, "
    "department, invoice_number, flags"
)
REJECT_COLUMNS = "agency_id, source_sha256, page, raw_line, reason, extract_method"


def _row_params(r: ExtractedRow) -> list:
    return [
        r.row_id, r.extract_method, r.agency_id, r.source_sha256, r.page,
        r.payment_date, r.check_number, r.vendor_name, r.amount, r.description,
        r.wrap_lines, r.account_number, r.account_name, r.fund, r.department,
        r.invoice_number, r.flags,
    ]  # fmt: skip


def _reject_params(r: RejectedRow) -> list:
    return [r.agency_id, r.source_sha256, r.page, r.raw_line, r.reason, r.extract_method]


class Staging:
    def __init__(self, con: duckdb.DuckDBPyConnection):
        self.con = con
        for statement in SCHEMA:
            con.execute(statement)
        for statement in MIGRATIONS:
            con.execute(statement)
        con.execute(ROW_SOURCES)
        con.execute(BACKFILL_SOURCES)  # rows staged before row_sources existed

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
        layout: str | None = None,
        text_sha256: str | None = None,
        duplicate_of: str | None = None,
        manage_transaction: bool = True,
    ) -> None:
        """Swap in this file's output for one method. Running it twice gives the same tables.

        A row is shared by every file that contains it (row_sources). Replacing a file removes
        only that file's links, and a row only when no file links to it any more. With
        manage_transaction=False the caller has opened the transaction, so it can commit more
        (the manifest status) together with the rows.
        """
        c = self.con
        if manage_transaction:
            c.execute("BEGIN")
        try:
            # Rows this file used to link to. One set-based pass: files have thousands of rows.
            c.execute("DROP TABLE IF EXISTS _old_links")
            c.execute(
                "CREATE TEMP TABLE _old_links AS SELECT row_id FROM row_sources "
                "WHERE source_sha256 = ? AND extract_method = ?",
                [sha256, method],
            )
            c.execute(
                "DELETE FROM row_sources WHERE source_sha256 = ? AND extract_method = ?",
                [sha256, method],
            )
            c.execute(
                "DELETE FROM rows_extracted WHERE extract_method = ? "
                "AND row_id IN (SELECT row_id FROM _old_links) AND NOT EXISTS ("
                "SELECT 1 FROM row_sources s WHERE s.row_id = rows_extracted.row_id "
                "AND s.extract_method = rows_extracted.extract_method)",
                [method],
            )
            # A row kept for another file must not point at this file any more.
            c.execute(
                "UPDATE rows_extracted SET source_sha256 = ("
                "SELECT min(s.source_sha256) FROM row_sources s "
                "WHERE s.row_id = rows_extracted.row_id "
                "AND s.extract_method = rows_extracted.extract_method) "
                "WHERE extract_method = ? AND source_sha256 = ? "
                "AND row_id IN (SELECT row_id FROM _old_links)",
                [method, sha256],
            )
            c.execute("DROP TABLE _old_links")
            c.execute(
                "DELETE FROM rows_rejected WHERE source_sha256 = ? AND extract_method = ?",
                [sha256, method],
            )
            c.execute(
                "DELETE FROM file_extracts WHERE source_sha256 = ? AND extract_method = ?",
                [sha256, method],
            )
            if rows:  # executemany refuses an empty list
                # First file to stage a payment keeps the row; later files only add a link.
                c.executemany(
                    f"INSERT INTO rows_extracted ({ROW_COLUMNS}) "
                    f"VALUES ({','.join('?' * 17)}) ON CONFLICT DO NOTHING",
                    [_row_params(r) for r in rows],
                )
                c.executemany(
                    "INSERT INTO row_sources VALUES (?,?,?) ON CONFLICT DO NOTHING",
                    [[r.row_id, method, sha256] for r in rows],
                )
            if rejects:
                c.executemany(
                    f"INSERT INTO rows_rejected ({REJECT_COLUMNS}) VALUES (?,?,?,?,?,?)",
                    [_reject_params(r) for r in rejects],
                )
            c.execute(
                "INSERT INTO file_extracts (source_sha256, extract_method, pages, scanned_pages, "
                "printed_total, layout, text_sha256, duplicate_of) VALUES (?,?,?,?,?,?,?,?)",
                [sha256, method, pages, scanned_pages, printed_total, layout, text_sha256,
                 duplicate_of],
            )  # fmt: skip
            if manage_transaction:
                c.execute("COMMIT")
        except Exception:
            if manage_transaction:
                c.execute("ROLLBACK")
            raise

    def other_file_with_text(self, text_sha256: str, method: str, own_sha256: str) -> str | None:
        """sha256 of another extracted file whose normalised text is identical, if any."""
        row = self.con.execute(
            "SELECT e.source_sha256 FROM file_extracts e "
            "JOIN files f ON f.sha256 = e.source_sha256 "
            "WHERE e.text_sha256 = ? AND e.extract_method = ? AND e.source_sha256 <> ? "
            "AND e.duplicate_of IS NULL AND f.extract_status IN ('done', 'suspect', 'partial') "
            "ORDER BY e.source_sha256 LIMIT 1",
            [text_sha256, method, own_sha256],
        ).fetchone()
        return row[0] if row else None
