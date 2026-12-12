# Loading into BigQuery (optional)

The main output is the Parquet export and `crp query`. Loading into BigQuery is for people who
want the tables in a warehouse. Nothing else in the pipeline needs it. The load has been tested
only against a fake client, never against a real project.

```
uv sync --extra bigquery          # the Docker image already has the extra
gcloud auth application-default login
crp load --dry-run                # export Parquet, print the plan, send nothing
crp load
```

Set `GCP_PROJECT` (and optionally `BQ_DATASET`, `BQ_LOCATION`, `BQ_PARTITIONING`) in `.env`.
Login is by Application Default Credentials. No key file is used, and none should go in this
repository (decisions 68 to 72). Inside the Docker container ADC is not set up, so the simplest
way to run `crp load` is natively (see the README).

`crp load` exports Parquet and then replaces the five tables in `GCP_PROJECT.BQ_DATASET` with
load jobs (`WRITE_TRUNCATE`, explicit schema, `payments` clustered by `agency_id`, `vendor_id`).
The dataset is created if it is missing. Afterwards the row count of each table is compared with
the export, and any difference is an error. `crp load` prints `vendor_scope=...` like `export`.

To run an example in BigQuery, dry-run it first to see the bytes scanned:

```
bq query --use_legacy_sql=false --dataset_id=PROJECT:DATASET --dry_run < sql/spend_by_vendor.sql
bq query --use_legacy_sql=false --dataset_id=PROJECT:DATASET < sql/spend_by_vendor.sql
```

## Sandbox and partitioning

The load is written for the BigQuery sandbox, a project with no billing: no DML and no streaming,
so only load jobs are used, and tables expire after 60 days (run `crp load` again). Partitioning
is off by default because in the sandbox a partition expires 60 days after its own date, so a
table partitioned on `payment_date` would lose every older payment as it loads.
`BQ_PARTITIONING=month` is for projects with billing on. To switch modes, drop the payments table
first (`bq rm -t project.dataset.payments`); `crp load` refuses to load over a table whose layout
differs and prints that command (decision 71).

`crp load` replaces whole tables. With billing on, `MERGE` or partition replacement would be the
next step; it is not built.
