"""Load the Parquet exports into BigQuery with load jobs (decisions 47-51).

The BigQuery sandbox has no DML and no streaming inserts, so every table is replaced by a load
job from a file. Nothing here uses INSERT, UPDATE, MERGE or DELETE.
"""

from pathlib import Path

from crp.export import TABLES

# Partition and cluster the payments table only. The other two are small lookup tables.
PARTITION_FIELD = "payment_date"
CLUSTER_FIELDS = ["agency_id", "vendor_id"]
SANDBOX_NOTE = "Sandbox tables expire after 60 days. If they are gone, run `crp load` again."


def make_client(project: str):
    """Uses Application Default Credentials: `gcloud auth application-default login`."""
    from google.cloud import bigquery  # imported here so --dry-run needs no credentials

    return bigquery.Client(project=project)


def schema_fields(name: str):
    from google.cloud import bigquery

    return [bigquery.SchemaField(c, t, mode="NULLABLE") for c, t in TABLES[name]]


def job_config(name: str):
    """The load job settings for one table."""
    from google.cloud import bigquery

    cfg = bigquery.LoadJobConfig(
        source_format=bigquery.SourceFormat.PARQUET,
        write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        schema=schema_fields(name),
    )
    if name == "payments":
        cfg.time_partitioning = bigquery.TimePartitioning(
            type_=bigquery.TimePartitioningType.MONTH, field=PARTITION_FIELD
        )
        cfg.clustering_fields = list(CLUSTER_FIELDS)
    return cfg


def dry_run_lines(counts: dict[str, int]) -> list[str]:
    """What a real load would do. Needs no credentials and makes no network call."""
    lines = []
    for name, columns in TABLES.items():
        lines.append(f"{name}: {counts[name]} rows, load job WRITE_TRUNCATE from {name}.parquet")
        if name == "payments":
            lines.append(
                f"  partitioned by MONTH on {PARTITION_FIELD}, clustered by "
                f"{', '.join(CLUSTER_FIELDS)}"
            )
        lines += [f"  {c} {t}" for c, t in columns]
    return lines


def load_tables(
    client, project: str, dataset: str, location: str, files: dict[str, Path]
) -> dict[str, int]:
    """Create the dataset if it is missing, then replace each table. Returns row counts.

    Row counts are read back from table metadata (`num_rows`), which costs nothing.
    """
    from google.cloud import bigquery

    ds = bigquery.Dataset(f"{project}.{dataset}")
    ds.location = location
    client.create_dataset(ds, exists_ok=True)

    counts = {}
    for name in TABLES:
        table_id = f"{project}.{dataset}.{name}"
        with files[name].open("rb") as f:
            job = client.load_table_from_file(f, table_id, job_config=job_config(name))
            job.result()  # raises if the load failed
        counts[name] = client.get_table(table_id).num_rows
    return counts
