"""Staging tables in the same DuckDB file as the manifest."""

from dataclasses import dataclass
from datetime import datetime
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
    # PR 3: pages that were actually read (OCR and LLM can read a sample).
    "ALTER TABLE file_extracts ADD COLUMN IF NOT EXISTS pages_extracted INTEGER",
]

# OCR only: how each page was rendered and how long tesseract took.
OCR_PAGES = """
CREATE TABLE IF NOT EXISTS ocr_pages (
    source_sha256   VARCHAR NOT NULL,
    page            INTEGER NOT NULL,
    dpi             INTEGER NOT NULL,
    ocr_seconds     DOUBLE  NOT NULL,
    PRIMARY KEY (source_sha256, page)
)
"""
# One row per model call, kept across re-runs (every call was paid for or took time). run_id is
# one id per `crp extract --method llm` invocation. chunk counts calls within a page from 1.
LLM_CALLS = """
CREATE TABLE IF NOT EXISTS llm_calls (
    run_id          VARCHAR NOT NULL,
    source_sha256   VARCHAR NOT NULL,
    provider        VARCHAR NOT NULL,
    model           VARCHAR NOT NULL,
    page            INTEGER NOT NULL,
    chunk           INTEGER NOT NULL,
    input_tokens    INTEGER,
    output_tokens   INTEGER,
    latency_seconds DOUBLE  NOT NULL,
    truncated       BOOLEAN NOT NULL,
    error           VARCHAR,
    cost_usd        DECIMAL(18, 6),
    created_at      TIMESTAMPTZ NOT NULL
)
"""
# One row per check run. validate.py replaces a method's rows on every run.
VALIDATION_RESULTS = """
CREATE TABLE IF NOT EXISTS validation_results (
    scope           VARCHAR NOT NULL,
    source_sha256   VARCHAR NOT NULL,
    row_id          VARCHAR,
    extract_method  VARCHAR NOT NULL,
    check_name      VARCHAR NOT NULL,
    passed          BOOLEAN NOT NULL,
    detail          VARCHAR NOT NULL
)
"""

# Which files contain a payment. rows_extracted.source_sha256 is only "a file that has it".
ROW_SOURCES = """
CREATE TABLE IF NOT EXISTS row_sources (
    row_id          VARCHAR NOT NULL,
    extract_method  VARCHAR NOT NULL,
    source_sha256   VARCHAR NOT NULL,
    PRIMARY KEY (row_id, extract_method, source_sha256)
)
"""
# page and seq (index of the row in the file's output) were added in PR 3. NULL seq means
# "order unknown", for links made before it existed.
SOURCE_MIGRATIONS = [
    "ALTER TABLE row_sources ADD COLUMN IF NOT EXISTS page INTEGER",
    "ALTER TABLE row_sources ADD COLUMN IF NOT EXISTS seq INTEGER",
]
BACKFILL_SOURCES = """
INSERT INTO row_sources (row_id, extract_method, source_sha256, page)
SELECT r.row_id, r.extract_method, r.source_sha256, r.page FROM rows_extracted r
WHERE NOT EXISTS (
    SELECT 1 FROM row_sources s WHERE s.row_id = r.row_id AND s.extract_method = r.extract_method
)
"""

# Kept across runs (decision 61): the id a vendor name had the last time `crp match` ran.
VENDOR_IDS = """
CREATE TABLE IF NOT EXISTS vendor_ids (
    scope_key        VARCHAR NOT NULL,
    vendor_name_norm VARCHAR NOT NULL,
    vendor_id        VARCHAR NOT NULL,
    first_seen_at    TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (scope_key, vendor_name_norm)
)
"""

# Small facts about the last run of a stage. Today one key: vendor_scope, the scope `crp match`
# used (decision 74). finalize removes it with the vendor tables it describes.
PIPELINE_META = """
CREATE TABLE IF NOT EXISTS pipeline_meta (
    key    VARCHAR PRIMARY KEY,
    value  VARCHAR NOT NULL
)
"""

# Derived tables. finalize.py and match.py drop and recreate them on every run, so these are
# the only place their columns are written down. Staging creates them empty so queries work
# before the first run.
ROWS_FINAL = """
CREATE TABLE rows_final (
    row_id               VARCHAR NOT NULL,
    extract_method       VARCHAR NOT NULL,
    agency_id            VARCHAR NOT NULL,
    payment_date         DATE    NOT NULL,
    check_number         VARCHAR NOT NULL,
    vendor_name_raw      VARCHAR NOT NULL,
    vendor_name_norm     VARCHAR NOT NULL,
    amount               DECIMAL(18, 2) NOT NULL,
    description          VARCHAR,
    flags                VARCHAR,
    account_number       VARCHAR,
    account_name         VARCHAR,
    fund                 VARCHAR,
    department           VARCHAR,
    invoice_number       VARCHAR,
    n_sources            INTEGER NOT NULL,
    first_source_sha256  VARCHAR NOT NULL,
    final_status         VARCHAR NOT NULL,
    vendor_id            VARCHAR,
    payee_kind           VARCHAR NOT NULL,
    PRIMARY KEY (row_id, extract_method)
)
"""
VENDORS = """
CREATE TABLE vendors (
    vendor_id       VARCHAR NOT NULL,
    agency_id       VARCHAR,
    canonical_name  VARCHAR NOT NULL,
    n_aliases       INTEGER NOT NULL,
    n_rows          INTEGER NOT NULL,
    total_amount    DECIMAL(18, 2) NOT NULL,
    payee_kind      VARCHAR NOT NULL
)
"""
VENDOR_ALIASES = """
CREATE TABLE vendor_aliases (
    agency_id        VARCHAR,
    vendor_name_norm VARCHAR NOT NULL,
    vendor_id        VARCHAR NOT NULL,
    n_rows           INTEGER NOT NULL
)
"""
VENDOR_REVIEW_PAIRS = """
CREATE TABLE vendor_review_pairs (
    agency_id VARCHAR,
    name_a    VARCHAR NOT NULL,
    name_b    VARCHAR NOT NULL,
    score     DOUBLE  NOT NULL,
    reason    VARCHAR NOT NULL
)
"""
DERIVED = {
    "rows_final": ROWS_FINAL,
    "vendors": VENDORS,
    "vendor_aliases": VENDOR_ALIASES,
    "vendor_review_pairs": VENDOR_REVIEW_PAIRS,
}


def recreate(con: duckdb.DuckDBPyConnection, *tables: str) -> None:
    """DROP TABLE IF EXISTS then CREATE each named derived table."""
    for t in tables:
        con.execute(f"DROP TABLE IF EXISTS {t}")
        con.execute(DERIVED[t])


ROW_COLUMNS = (
    "row_id, extract_method, agency_id, source_sha256, page, payment_date, check_number, "
    "vendor_name, amount, description, wrap_lines, account_number, account_name, fund, "
    "department, invoice_number, flags"
)
REJECT_COLUMNS = "agency_id, source_sha256, page, raw_line, reason, extract_method"


@dataclass
class LlmCall:
    """One model call, as stored in llm_calls."""

    run_id: str
    provider: str
    model: str
    page: int
    chunk: int
    input_tokens: int | None
    output_tokens: int | None
    latency_seconds: float
    truncated: bool
    error: str | None
    cost_usd: Decimal | None
    created_at: datetime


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
        for statement in SOURCE_MIGRATIONS:
            con.execute(statement)
        con.execute(BACKFILL_SOURCES)  # rows staged before row_sources existed
        for statement in (OCR_PAGES, LLM_CALLS, VALIDATION_RESULTS, VENDOR_IDS, PIPELINE_META):
            con.execute(statement)
        for t, ddl in DERIVED.items():
            con.execute(ddl.replace(f"CREATE TABLE {t}", f"CREATE TABLE IF NOT EXISTS {t}", 1))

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
        pages_extracted: int | None = None,
        ocr_pages: list[tuple[int, int, float]] | None = None,
        llm_calls: list[LlmCall] | None = None,
        manage_transaction: bool = True,
    ) -> None:
        """Swap in this file's output for one method. Running it twice gives the same tables.

        A row is shared by every file that contains it (row_sources). Replacing a file removes
        only that file's links, and a row only when no file links to it any more. With
        manage_transaction=False the caller has opened the transaction, so it can commit more
        (the manifest status) together with the rows.

        pages_extracted: pages actually read (default: pages minus scanned_pages). ocr_pages
        (page, dpi, seconds) replaces this file's OCR timings. llm_calls are appended: calls
        from earlier runs are kept.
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
                    "INSERT INTO row_sources (row_id, extract_method, source_sha256, page, seq) "
                    "VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING",
                    [[r.row_id, method, sha256, r.page, i] for i, r in enumerate(rows)],
                )
            if rejects:
                c.executemany(
                    f"INSERT INTO rows_rejected ({REJECT_COLUMNS}) VALUES (?,?,?,?,?,?)",
                    [_reject_params(r) for r in rejects],
                )
            c.execute(
                "INSERT INTO file_extracts (source_sha256, extract_method, pages, scanned_pages, "
                "printed_total, layout, text_sha256, duplicate_of, pages_extracted) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                [sha256, method, pages, scanned_pages, printed_total, layout, text_sha256,
                 duplicate_of,
                 pages - scanned_pages if pages_extracted is None else pages_extracted],
            )  # fmt: skip
            if ocr_pages is not None:
                c.execute("DELETE FROM ocr_pages WHERE source_sha256 = ?", [sha256])
                if ocr_pages:
                    c.executemany(
                        "INSERT INTO ocr_pages (source_sha256, page, dpi, ocr_seconds) "
                        "VALUES (?,?,?,?)",
                        [[sha256, *p] for p in ocr_pages],
                    )
            if llm_calls:
                c.executemany(
                    "INSERT INTO llm_calls (run_id, source_sha256, provider, model, page, chunk, "
                    "input_tokens, output_tokens, latency_seconds, truncated, error, cost_usd, "
                    "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    [[k.run_id, sha256, k.provider, k.model, k.page, k.chunk, k.input_tokens,
                      k.output_tokens, k.latency_seconds, k.truncated, k.error, k.cost_usd,
                      k.created_at] for k in llm_calls],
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
