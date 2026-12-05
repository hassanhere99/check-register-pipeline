"""Load the Parquet exports into BigQuery with load jobs (decisions 47-51).

The BigQuery sandbox has no DML and no streaming inserts, so every table is replaced by a load
job from a file. Nothing here uses INSERT, UPDATE, MERGE or DELETE.
"""

from pathlib import Path

from crp.export import TABLES

# Partition and cluster the payments table only. The other two are small lookup tables.
PARTITION_FIELD = "payment_date"
CLUSTER_FIELDS = ["agency_id", "vendor_id"]
PARTITION_WARNING = (
    "BQ_PARTITIONING=month needs billing enabled. In the sandbox every partition expires after "
    "60 days, counted from the end of its month, so old payments are dropped as they load."
)
SANDBOX_NOTE = "Sandbox tables expire after 60 days. If they are gone, run `crp load` again."


class LoadError(Exception):
    pass


def make_client(project: str):
    """Uses Application Default Credentials: `gcloud auth application-default login`."""
    from google.cloud import bigquery  # imported here so --dry-run needs no credentials

    return bigquery.Client(project=project)


def schema_fields(name: str):
    from google.cloud import bigquery

    return [bigquery.SchemaField(c, t, mode="NULLABLE") for c, t in TABLES[name]]


def job_config(name: str, partitioning: str = "none"):
    """The load job settings for one table. partitioning is "none" or "month" (decision 48)."""
    from google.cloud import bigquery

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
    """What a real load would do. Needs no credentials and makes no network call."""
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


def check_existing_partitioning(client, table_id: str, partitioning: str) -> None:
    """Refuse to load over a payments table whose partitioning differs from the config.

    Drop the table first when switching modes (decision 48).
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
    if not ok:
        have = "not partitioned" if tp is None else f"partitioned by {tp.type_} on {tp.field}"
        raise LoadError(
            f"{table_id} is {have}, but BQ_PARTITIONING={partitioning}. "
            f"Drop the table (bq rm -t {table_id}) and run `crp load` again."
        )


def load_tables(
    client, project: str, dataset: str, location: str, files: dict[str, Path],
    expected: dict[str, int], partitioning: str = "none",
) -> dict[str, int]:  # fmt: skip
    """Create the dataset if it is missing, then replace each table. Returns row counts.

    Row counts are read back from table metadata (`num_rows`), which costs nothing. If a table has
    fewer rows than were exported, raises LoadError after all tables are loaded.
    """
    from google.cloud import bigquery

    ds = bigquery.Dataset(f"{project}.{dataset}")
    ds.location = location
    client.create_dataset(ds, exists_ok=True)
    check_existing_partitioning(client, f"{project}.{dataset}.payments", partitioning)

    counts = {}
    for name in TABLES:
        table_id = f"{project}.{dataset}.{name}"
        with files[name].open("rb") as f:
            job = client.load_table_from_file(
                f, table_id, job_config=job_config(name, partitioning)
            )
            job.result()  # raises if the load failed
        counts[name] = client.get_table(table_id).num_rows
    short = [n for n in TABLES if counts[n] < expected[n]]
    if short:
        lines = [f"{n}: exported {expected[n]} rows, BigQuery has {counts[n]}" for n in short]
        raise LoadError(
            "Row count mismatch. " + "; ".join(lines) + ". Check partition expiration first: in "
            "the sandbox partitions older than 60 days are dropped as they load."
        )
    return counts
