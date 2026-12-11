"""Run an SQL file against the exported files with DuckDB, no cloud needed (decision 66).

The export files become views named like the BigQuery tables (payments, payment_sources, vendors,
vendor_aliases, vendor_review_pairs). The files in sql/ use only syntax that DuckDB and BigQuery
share, and no dataset prefix, so the same file runs here and in `bq query --dataset_id=...`.
"""

from decimal import Decimal
from pathlib import Path

import duckdb

from crp.export import DUCKDB_TYPES, FORMATS, TABLES, table_path


class QueryError(Exception):
    pass


def connect(export_dir: Path) -> duckdb.DuckDBPyConnection:
    """In-memory DuckDB with one view per exported table. Parquet wins over CSV if both exist."""
    con = duckdb.connect()
    missing = []
    for name, columns in TABLES.items():
        found = next((p for f in FORMATS if (p := table_path(export_dir, name, f)).exists()), None)
        if found is None:
            missing.append(name)
            continue
        quoted = str(found).replace("'", "''")
        if found.suffix == ".parquet":
            source = f"read_parquet('{quoted}')"
        else:  # CSV has no types: read as text, then cast to the declared ones
            cols = ", ".join(f"CAST({c} AS {DUCKDB_TYPES[t]}) AS {c}" for c, t in columns)
            source = f"(SELECT {cols} FROM read_csv('{quoted}', header=true, all_varchar=true))"
        con.execute(f"CREATE VIEW {name} AS SELECT * FROM {source}")
    if missing:
        raise QueryError(
            f"No export for {', '.join(missing)} in {export_dir}. Run `crp export` first."
        )
    return con


def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, Decimal | float):
        return f"{v:,.2f}"
    if isinstance(v, int) and not isinstance(v, bool):
        return f"{v:,}"
    return str(v)


def run_file(con: duckdb.DuckDBPyConnection, sql_file: Path, limit: int = 25) -> list[str]:
    """Run one SQL file and return the printed table as lines, at most `limit` rows."""
    if not sql_file.exists():
        raise QueryError(f"No such file: {sql_file}")
    try:
        cur = con.execute(sql_file.read_text())
        rows = cur.fetchall()
    except duckdb.Error as e:
        raise QueryError(f"{sql_file}: {e}") from None
    names = [d[0] for d in cur.description]
    shown = [[_cell(v) for v in r] for r in rows[:limit]]
    widths = [max([len(n)] + [len(r[i]) for r in shown]) for i, n in enumerate(names)]
    numbers = int | float | Decimal
    numeric = [
        bool(rows) and all(isinstance(r[i], numbers) for r in rows if r[i] is not None)
        for i in range(len(names))
    ]

    def line(cells: list[str]) -> str:
        parts = zip(cells, widths, numeric, strict=True)
        return "  ".join(c.rjust(w) if num else c.ljust(w) for c, w, num in parts).rstrip()

    out = [line(names), line(["-" * w for w in widths])] + [line(r) for r in shown]
    out.append(f"({len(rows)} rows" + (f", first {limit} shown)" if len(rows) > limit else ")"))
    return out
