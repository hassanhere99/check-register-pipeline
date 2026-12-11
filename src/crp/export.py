"""Write the final tables to files: Parquet (default) or CSV (decisions 65 to 67).

Nothing here needs a cloud account. `crp query` reads these files with DuckDB, and `crp load` sends
the same Parquet files to BigQuery. The column lists below are the one place the types are written
down: export.py casts to them, load_bq.py builds the BigQuery schemas from them, and query.py uses
them to read CSV back with the right types.
"""

from pathlib import Path

import duckdb

from crp.staging import Staging

# (column, BigQuery type). Every column is NULLABLE in the files.
PAYMENTS = [
    ("row_id", "STRING"),
    ("extract_method", "STRING"),
    ("agency_id", "STRING"),
    ("agency_name", "STRING"),
    ("payment_date", "DATE"),
    ("check_number", "STRING"),
    ("vendor_id", "STRING"),
    ("vendor_scope", "STRING"),
    ("vendor_name_raw", "STRING"),
    ("vendor_name_norm", "STRING"),
    ("vendor_canonical", "STRING"),
    ("payee_kind", "STRING"),
    ("amount", "NUMERIC"),
    ("description", "STRING"),
    ("flags", "STRING"),
    ("account_number", "STRING"),
    ("account_name", "STRING"),
    ("fund", "STRING"),
    ("department", "STRING"),
    ("invoice_number", "STRING"),
    ("n_sources", "INT64"),
    ("first_source_sha256", "STRING"),
    ("final_status", "STRING"),
]
PAYMENT_SOURCES = [
    ("row_id", "STRING"),
    ("extract_method", "STRING"),
    ("source_sha256", "STRING"),
    ("page", "INT64"),
    ("url", "STRING"),
]
VENDORS = [
    ("vendor_id", "STRING"),
    ("agency_id", "STRING"),
    ("canonical_name", "STRING"),
    ("n_aliases", "INT64"),
    ("n_rows", "INT64"),
    ("total_amount", "NUMERIC"),
    ("payee_kind", "STRING"),
]
VENDOR_ALIASES = [
    ("agency_id", "STRING"),
    ("vendor_name_norm", "STRING"),
    ("vendor_id", "STRING"),
    ("n_rows", "INT64"),
]
VENDOR_REVIEW_PAIRS = [
    ("agency_id", "STRING"),
    ("name_a", "STRING"),
    ("name_b", "STRING"),
    ("score", "FLOAT64"),
    ("reason", "STRING"),
]
TABLES = {
    "payments": PAYMENTS,
    "payment_sources": PAYMENT_SOURCES,
    "vendors": VENDORS,
    "vendor_aliases": VENDOR_ALIASES,
    "vendor_review_pairs": VENDOR_REVIEW_PAIRS,
}
FORMATS = ("parquet", "csv")

# BigQuery type -> the DuckDB type that Parquet writes as that BigQuery type.
# DECIMAL(18, 2) is a Parquet decimal, which BigQuery reads as NUMERIC (precision up to 38, scale
# up to 9), so an amount never passes through a float. DOUBLE becomes FLOAT64, BIGINT INT64.
DUCKDB_TYPES = {
    "STRING": "VARCHAR",
    "DATE": "DATE",
    "NUMERIC": "DECIMAL(18, 2)",
    "INT64": "BIGINT",
    "FLOAT64": "DOUBLE",
}

# What each table is read from. Column order and types are applied by select_sql.
SOURCES = {
    "payments": """
        (SELECT r.*, a.name AS agency_name, v.canonical_name AS vendor_canonical,
                (SELECT value FROM pipeline_meta WHERE key = 'vendor_scope') AS vendor_scope
         FROM rows_final r
         LEFT JOIN agency_names a ON a.agency_id = r.agency_id
         LEFT JOIN vendors v ON v.vendor_id = r.vendor_id)
    """,
    # One row per (payment, file that printed it). A file fetched from several URLs gets the
    # smallest URL, so the output does not depend on row order.
    "payment_sources": """
        (SELECT s.row_id, s.extract_method, s.source_sha256, s.page,
                (SELECT min(f.url) FROM files f WHERE f.sha256 = s.source_sha256) AS url
         FROM row_sources s
         WHERE EXISTS (SELECT 1 FROM rows_final r
                       WHERE r.row_id = s.row_id AND r.extract_method = s.extract_method))
    """,
    "vendors": "vendors",
    "vendor_aliases": "vendor_aliases",
    "vendor_review_pairs": "vendor_review_pairs",
}


class ExportError(Exception):
    pass


def check_ready(con: duckdb.DuckDBPyConnection) -> None:
    """Raise ExportError unless rows_final has rows, every one has a vendor_id and match ran."""
    Staging(con)
    total, missing = con.execute(
        "SELECT count(*), count(*) FILTER (WHERE vendor_id IS NULL) FROM rows_final"
    ).fetchone()
    if not total:
        raise ExportError("rows_final is empty. Run `crp finalize` and `crp match` first.")
    if missing:
        raise ExportError(
            f"{missing} of {total} rows in rows_final have no vendor_id. "
            "Run `crp match` after `crp finalize`."
        )
    if vendor_scope(con) is None:
        raise ExportError("`crp match` has not recorded its scope. Run `crp match` again.")


def vendor_scope(con: duckdb.DuckDBPyConnection) -> str | None:
    """The scope (agency or global) of the last `crp match`, or None if it has not run."""
    Staging(con)
    row = con.execute("SELECT value FROM pipeline_meta WHERE key = 'vendor_scope'").fetchone()
    return row[0] if row else None


def select_sql(name: str, source: str) -> str:
    """SELECT every column of `name` cast to its declared type, in a fixed row order."""
    cols = ", ".join(f"CAST({c} AS {DUCKDB_TYPES[t]}) AS {c}" for c, t in TABLES[name])
    return f"SELECT {cols} FROM {source} ORDER BY {', '.join(c for c, _ in TABLES[name])}"


def table_path(out_dir: Path, name: str, fmt: str) -> Path:
    return out_dir / f"{name}.{fmt}"


def export_all(
    con: duckdb.DuckDBPyConnection,
    out_dir: Path,
    agency_names: dict[str, str],
    fmt: str = "parquet",
) -> dict[str, tuple[Path, int]]:
    """Write the five tables as `fmt`. Returns name -> (path, rows written).

    payments is rows_final as it is, plus agency_name and vendor_canonical: finalize already made
    it one row per distinct payment (decision 65). Files of the other format with the same names
    are removed, so `crp query` can never read a stale set.
    """
    if fmt not in FORMATS:
        raise ExportError(f"Unknown format {fmt!r}. Use parquet or csv.")
    check_ready(con)
    con.execute("CREATE OR REPLACE TEMP TABLE agency_names (agency_id VARCHAR, name VARCHAR)")
    if agency_names:
        con.executemany("INSERT INTO agency_names VALUES (?, ?)", list(agency_names.items()))
    out_dir.mkdir(parents=True, exist_ok=True)
    options = "FORMAT PARQUET" if fmt == "parquet" else "FORMAT CSV, HEADER"
    result = {}
    for name in TABLES:
        for other in FORMATS:
            if other != fmt:
                table_path(out_dir, name, other).unlink(missing_ok=True)
        path = table_path(out_dir, name, fmt)
        quoted = str(path).replace("'", "''")
        n = con.execute(
            f"COPY ({select_sql(name, SOURCES[name])}) TO '{quoted}' ({options})"
        ).fetchone()[0]
        result[name] = (path, n)
    final = con.execute("SELECT count(*) FROM rows_final").fetchone()[0]
    if result["payments"][1] != final:  # a duplicate vendor_id in vendors would multiply rows
        raise ExportError(
            f"payments has {result['payments'][1]} rows but rows_final has {final}: "
            "vendors has a duplicate vendor_id. Run `crp match` again."
        )
    return result
