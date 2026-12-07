"""Build the load set and write it to Parquet (decisions 45, 46).

The column lists below are the one place the BigQuery types are written down. export.py casts to
them when it writes the files, load_bq.py turns the same lists into the table schemas.
"""

from datetime import UTC, datetime
from pathlib import Path

import duckdb

from crp.staging import Staging

# (column, BigQuery type)
PAYMENTS = [
    ("row_id", "STRING"),
    ("agency_id", "STRING"),
    ("agency_name", "STRING"),
    ("payment_date", "DATE"),
    ("check_number", "STRING"),
    ("vendor_id", "STRING"),
    ("vendor_scope", "STRING"),
    ("vendor_name_raw", "STRING"),
    ("vendor_canonical", "STRING"),
    ("amount", "NUMERIC"),
    ("description", "STRING"),
    ("chosen_method", "STRING"),
    ("final_status", "STRING"),
    ("validation_flags", "STRING"),
    ("is_void", "BOOL"),
    ("source_sha256", "STRING"),
    ("n_source_files", "INT64"),
    ("loaded_at", "TIMESTAMP"),
]
VENDORS = [
    ("vendor_id", "STRING"),
    ("canonical_name", "STRING"),
    ("agency_id", "STRING"),
    ("n_names", "INT64"),
    ("n_rows", "INT64"),
]
VENDOR_ALIASES = [
    ("vendor_id", "STRING"),
    ("vendor_name_norm", "STRING"),
    ("n_rows", "INT64"),
]
TABLES = {"payments": PAYMENTS, "vendors": VENDORS, "vendor_aliases": VENDOR_ALIASES}

# BigQuery type -> the DuckDB type that Parquet writes as that BigQuery type.
# NUMERIC has 9 decimals in BigQuery, 2 decimals here, so DECIMAL(18, 2) loads without change.
DUCKDB_TYPES = {
    "STRING": "VARCHAR",
    "BOOL": "BOOLEAN",
    "DATE": "DATE",
    "NUMERIC": "DECIMAL(18, 2)",
    "INT64": "BIGINT",
    "TIMESTAMP": "TIMESTAMPTZ",  # with a zone, so Parquet marks it UTC and BigQuery reads TIMESTAMP
}


class ExportError(Exception):
    pass


def vendor_scope(con: duckdb.DuckDBPyConnection) -> str:
    """The scope `crp match` used for the vendor tables: "agency" or "global"."""
    Staging(con)
    row = con.execute("SELECT value FROM pipeline_meta WHERE key = 'vendor_scope'").fetchone()
    if not row:
        raise ExportError("The match scope is not recorded. Run `crp match` again.")
    return row[0]


def build_load_set(
    con: duckdb.DuckDBPyConnection,
    agency_names: dict[str, str],
    loaded_at: datetime | None = None,
) -> int:
    """Create the temp table load_payments: one row per row_id. Returns its row count.

    rows_final has one row per payment per file. The copy kept is the one from the file fetched
    last (manifest `files.fetched_at`, the latest fetch if a file came from several URLs), ties
    broken by the larger source_sha256 so the result never depends on row order. A file with no
    manifest row sorts as oldest. n_source_files is how many files the payment appeared in.
    """
    Staging(con)
    missing = con.execute("SELECT count(*) FROM rows_final WHERE vendor_id IS NULL").fetchone()[0]
    if missing:
        raise ExportError(f"{missing} rows in rows_final have no vendor_id. Run `crp match` first.")
    scope = vendor_scope(con)
    loaded_at = loaded_at or datetime.now(UTC)
    con.execute("CREATE OR REPLACE TEMP TABLE agency_names (agency_id VARCHAR, name VARCHAR)")
    if agency_names:
        con.executemany("INSERT INTO agency_names VALUES (?, ?)", list(agency_names.items()))
    con.execute(
        """
        CREATE OR REPLACE TEMP TABLE load_payments AS
        WITH fetched AS (
            SELECT sha256, max(fetched_at) AS fetched_at FROM files GROUP BY sha256
        ),
        ranked AS (
            SELECT r.*,
                   count(*) OVER (PARTITION BY r.row_id) AS n_source_files,
                   row_number() OVER (
                       PARTITION BY r.row_id
                       ORDER BY f.fetched_at DESC NULLS LAST, r.source_sha256 DESC
                   ) AS rn
            FROM rows_final r LEFT JOIN fetched f ON f.sha256 = r.source_sha256
        )
        SELECT r.row_id, r.agency_id, a.name AS agency_name, r.payment_date, r.check_number,
               r.vendor_id, ? AS vendor_scope, r.vendor_name_raw,
               v.canonical_name AS vendor_canonical, r.amount,
               r.description, r.chosen_method, r.final_status,
               COALESCE(r.validation_flags, '') AS validation_flags,
               COALESCE(r.is_void, FALSE) AS is_void, r.source_sha256,
               r.n_source_files, ?::TIMESTAMPTZ AS loaded_at
        FROM ranked r
        LEFT JOIN agency_names a ON a.agency_id = r.agency_id
        LEFT JOIN vendors v ON v.vendor_id = r.vendor_id
        WHERE r.rn = 1
        """,
        [scope, loaded_at],
    )
    return con.execute("SELECT count(*) FROM load_payments").fetchone()[0]


def _select(columns: list[tuple[str, str]], source: str) -> str:
    cols = ", ".join(f"CAST({c} AS {DUCKDB_TYPES[t]}) AS {c}" for c, t in columns)
    return f"SELECT {cols} FROM {source} ORDER BY 1, 2"


def _copy(con: duckdb.DuckDBPyConnection, query: str, path: Path) -> None:
    quoted = str(path).replace("'", "''")
    con.execute(f"COPY ({query}) TO '{quoted}' (FORMAT PARQUET)")


def export_all(
    con: duckdb.DuckDBPyConnection,
    out_dir: Path,
    agency_names: dict[str, str],
    loaded_at: datetime | None = None,
) -> dict[str, tuple[Path, int]]:
    """Write payments, vendors and vendor_aliases as Parquet. Returns name -> (path, rows)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    build_load_set(con, agency_names, loaded_at)
    sources = {
        "payments": "load_payments",
        "vendors": "vendors",
        "vendor_aliases": "vendor_aliases",
    }
    result = {}
    for name, columns in TABLES.items():
        path = out_dir / f"{name}.parquet"
        _copy(con, _select(columns, sources[name]), path)
        n = con.execute(f"SELECT count(*) FROM read_parquet('{path}')").fetchone()[0]
        result[name] = (path, n)
    return result
