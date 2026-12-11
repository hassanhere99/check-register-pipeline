"""Load the Parquet exports into BigQuery with load jobs (decisions 68 to 72).

Needs the `bigquery` extra (`uv sync --extra bigquery`); nothing else in crp does. The BigQuery
sandbox has no DML and no streaming inserts, so every table is replaced by a load job from a file.
Nothing here uses INSERT, UPDATE, MERGE or DELETE.
"""

import importlib
from pathlib import Path

from crp.export import TABLES

# Partition and cluster the payments table only. The other tables are small lookups.
PARTITION_FIELD = "payment_date"
CLUSTER_FIELDS = ["agency_id", "vendor_id"]
EXTRA_HINT = "BigQuery loading needs the 'bigquery' extra: uv sync --extra bigquery"
PARTITION_WARNING = (
    "BQ_PARTITIONING=month needs billing enabled. In the sandbox every partition expires after "
    "60 days, counted from the end of its month, so old payments are dropped as they load."
)
SANDBOX_NOTE = "Sandbox tables expire after 60 days. If they are gone, run `crp load` again."


class LoadError(Exception):
    pass


def _bq():
    """The bigquery module, or a stop that names the extra."""
    try:
        return importlib.import_module("google.cloud.bigquery")
    except ImportError:
        raise LoadError(EXTRA_HINT) from None


def make_client(project: str):
    """Uses Application Default Credentials: `gcloud auth application-default login`."""
    bigquery = _bq()
    from google.auth.exceptions import DefaultCredentialsError

    try:
        return bigquery.Client(project=project)
    except DefaultCredentialsError:
        raise LoadError(
            "No Google credentials found. Run `gcloud auth application-default login`."
        ) from None


def schema_fields(name: str):
    bigquery = _bq()
    return [bigquery.SchemaField(c, t, mode="NULLABLE") for c, t in TABLES[name]]


def job_config(name: str, partitioning: str = "none"):
    """The load job settings for one table. partitioning is "none" or "month" (decision 71)."""
    bigquery = _bq()
    cfg = bigquery.LoadJobConfig(
        source_format=bigquery.SourceFormat.PARQUET,
        write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        schema=schema_fields(name),
    )
    if name == "payments":
        if partitioning == "month":
            cfg.time_partitioning = bigquery.TimePartitioning(
                type_=bigquery.TimePartitioningType.MONTH,
                field=PARTITION_FIELD,
                expiration_ms=None,  # never expire (the sandbox ignores this, hence the warning)
            )
        cfg.clustering_fields = list(CLUSTER_FIELDS)
    return cfg


def dry_run_lines(counts: dict[str, int], partitioning: str = "none") -> list[str]:
    """What a real load would do. Needs no credentials, no extra and makes no network call."""
    lines = []
    for name, columns in TABLES.items():
        lines.append(f"{name}: {counts[name]} rows, load job WRITE_TRUNCATE from {name}.parquet")
        if name == "payments":
            how = (
                f"partitioned by MONTH on {PARTITION_FIELD}"
                if partitioning == "month"
                else "not partitioned"
            )
            lines.append(
                f"  BQ_PARTITIONING={partitioning}: {how}, clustered by {', '.join(CLUSTER_FIELDS)}"
            )
            if partitioning == "month":
                lines.append(f"  WARNING {PARTITION_WARNING}")
        lines += [f"  {c} {t}" for c, t in columns]
    return lines


def check_existing_table(client, table_id: str, partitioning: str) -> None:
    """Refuse to load over a payments table whose partitioning or clustering differs.

    Drop the table first when switching modes (decision 71).
    """
    from google.api_core.exceptions import NotFound

    try:
        existing = client.get_table(table_id)
    except NotFound:
        return
    tp = existing.time_partitioning
    if partitioning == "none":
        ok = tp is None
    else:
        ok = tp is not None and tp.type_ == "MONTH" and tp.field == PARTITION_FIELD
    ok = ok and list(existing.clustering_fields or []) == CLUSTER_FIELDS
    if not ok:
        have = "not partitioned" if tp is None else f"partitioned by {tp.type_} on {tp.field}"
        clustered = ", ".join(existing.clustering_fields or []) or "none"
        raise LoadError(
            f"{table_id} is {have}, clustered by {clustered}, but BQ_PARTITIONING={partitioning} "
            f"and clustering is {', '.join(CLUSTER_FIELDS)}. "
            f"Drop the table (bq rm -t {table_id}) and run `crp load` again."
        )


def ensure_dataset(client, project: str, dataset: str, location: str) -> None:
    """Create the dataset, or check that the existing one is in the configured location."""
    from google.api_core.exceptions import NotFound

    bigquery = _bq()
    ref = f"{project}.{dataset}"
    try:
        existing = client.get_dataset(ref)
    except NotFound:
        ds = bigquery.Dataset(ref)
        ds.location = location
        client.create_dataset(ds)
        return
    if existing.location and existing.location.lower() != location.lower():
        raise LoadError(
            f"Dataset {ref} is in {existing.location}, but BQ_LOCATION={location}. "
            "A dataset's location cannot change: set BQ_LOCATION to match or use another dataset."
        )


def load_tables(
    client, project: str, dataset: str, location: str, files: dict[str, Path],
    expected: dict[str, int], partitioning: str = "none",
) -> dict[str, int]:  # fmt: skip
    """Create the dataset if it is missing, then replace each table. Returns row counts.

    Row counts are read back from table metadata (`num_rows`), which costs nothing. If a table has
    a different number of rows than were exported, raises LoadError after all tables are loaded.
    """
    _bq()
    from google.api_core.exceptions import GoogleAPIError

    try:
        ensure_dataset(client, project, dataset, location)
        check_existing_table(client, f"{project}.{dataset}.payments", partitioning)
    except GoogleAPIError as e:
        raise LoadError(f"BigQuery refused the dataset check: {e}") from None

    counts = {}
    for name in TABLES:
        table_id = f"{project}.{dataset}.{name}"
        try:
            with files[name].open("rb") as f:
                job = client.load_table_from_file(
                    f, table_id, location=location, job_config=job_config(name, partitioning)
                )
                job.result()  # raises if the load failed
            counts[name] = client.get_table(table_id).num_rows
        except GoogleAPIError as e:
            raise LoadError(f"Loading {table_id} failed: {e}") from None
    wrong = [n for n in TABLES if counts[n] != expected[n]]
    if wrong:
        lines = [f"{n}: exported {expected[n]} rows, BigQuery has {counts[n]}" for n in wrong]
        raise LoadError(
            "Row count mismatch. " + "; ".join(lines) + ". Check partition expiration first: in "
            "the sandbox partitions older than 60 days are dropped as they load."
        )
    return counts
