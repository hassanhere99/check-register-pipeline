import sys

import duckdb
import pytest
from google.api_core.exceptions import BadRequest, NotFound
from google.cloud import bigquery
from test_export import seed_db
from typer.testing import CliRunner

from crp.cli import app
from crp.export import TABLES
from crp.load_bq import (
    EXTRA_HINT,
    SANDBOX_NOTE,
    LoadError,
    dry_run_lines,
    job_config,
    load_tables,
    make_client,
)


class FakeJob:
    def result(self):
        return self


class FakeTable:
    def __init__(
        self, num_rows=0, time_partitioning=None, clustering_fields=("agency_id", "vendor_id")
    ):
        self.num_rows = num_rows
        self.time_partitioning = time_partitioning
        self.clustering_fields = list(clustering_fields) if clustering_fields else None


class FakeDataset:
    def __init__(self, location):
        self.location = location


class FakeClient:
    """Records calls. Has no query, insert_rows or DML methods, so using one fails the test."""

    def __init__(self, existing=None, rows=None, dataset_location=None):
        self.dataset_location = dataset_location  # location of a dataset that already exists
        self.datasets = []
        self.loads = []  # (table_id, job_config, bytes of the file)
        self.existing = dict(existing or {})  # table_id -> FakeTable before the load
        self.rows = rows or {}  # table name -> num_rows BigQuery reports after the load
        self.loaded = set()
        self.locations = []
        self.fail_on = None

    def get_dataset(self, ref):
        if self.dataset_location is None:
            raise NotFound("no such dataset")
        return FakeDataset(self.dataset_location)

    def create_dataset(self, dataset):
        self.datasets.append(dataset)

    def load_table_from_file(self, f, table_id, location=None, job_config=None):
        if self.fail_on == table_id:
            raise BadRequest("bad parquet")
        self.locations.append(location)
        self.loads.append((table_id, job_config, f.read()))
        self.loaded.add(table_id)
        return FakeJob()

    def get_table(self, table_id):
        if table_id in self.loaded:
            return FakeTable(self.rows.get(table_id.rsplit(".", 1)[1], 10))
        if table_id in self.existing:
            return self.existing[table_id]
        raise NotFound("no such table")


@pytest.fixture
def files(tmp_path):
    out = {}
    for name in TABLES:
        out[name] = tmp_path / f"{name}.parquet"
        out[name].write_bytes(name.encode())
    return out


EXPECTED = dict.fromkeys(TABLES, 10)
# What the tiny database from test_export.seed_db exports.
ROWS = {"payments": 4, "payment_sources": 6, "vendors": 1, "vendor_aliases": 1,
        "vendor_review_pairs": 0}  # fmt: skip


def loaded(files, client=None, partitioning="none", **kw):
    client = client or FakeClient()
    counts = load_tables(
        client,
        "proj",
        kw.get("dataset", "ds"),
        kw.get("location", "EU"),
        files,
        EXPECTED,
        partitioning,
    )
    return client, counts


def test_dataset_is_created_if_missing_in_the_given_location(files):
    client, _ = loaded(files)
    [dataset] = client.datasets
    assert (dataset.project, dataset.dataset_id, dataset.location) == ("proj", "ds", "EU")
    assert set(client.locations) == {"EU"}


def test_existing_dataset_in_another_location_is_refused(files):
    client = FakeClient(dataset_location="US")
    with pytest.raises(LoadError, match="is in US, but BQ_LOCATION=EU"):
        loaded(files, client=client)
    assert client.loads == [] and client.datasets == []
    loaded(files, client=FakeClient(dataset_location="eu"))  # case does not matter


def test_each_table_is_loaded_from_its_file_and_replaced(files):
    client, counts = loaded(files)
    assert [t for t, _, _ in client.loads] == [f"proj.ds.{n}" for n in TABLES]
    assert [data for _, _, data in client.loads] == [n.encode() for n in TABLES]
    for _, cfg, _ in client.loads:
        assert cfg.write_disposition == bigquery.WriteDisposition.WRITE_TRUNCATE
        assert cfg.source_format == bigquery.SourceFormat.PARQUET
    assert counts == EXPECTED  # read back from table metadata


def payments_cfg(client):
    return dict((t.rsplit(".", 1)[1], c) for t, c, _ in client.loads)["payments"]


def test_default_has_no_time_partitioning_but_is_clustered(files):
    cfg = payments_cfg(loaded(files)[0])
    assert cfg.time_partitioning is None
    assert cfg.clustering_fields == ["agency_id", "vendor_id"]


def test_month_mode_partitions_by_month_and_never_expires(files):
    cfg = payments_cfg(loaded(files, partitioning="month")[0])
    assert cfg.time_partitioning.field == "payment_date"
    assert cfg.time_partitioning.type_ == bigquery.TimePartitioningType.MONTH
    assert cfg.time_partitioning.expiration_ms is None
    assert cfg.clustering_fields == ["agency_id", "vendor_id"]


def test_a_different_row_count_fails_naming_table_counts_and_expiration(files):
    client = FakeClient(rows={"payments": 3})
    with pytest.raises(LoadError) as e:
        loaded(files, client=client)
    msg = str(e.value)
    assert "payments: exported 10 rows, BigQuery has 3" in msg
    assert "vendors" not in msg and "partition expiration" in msg
    with pytest.raises(LoadError, match="BigQuery has 12"):  # more rows is wrong too
        loaded(files, client=FakeClient(rows={"vendors": 12}))


def test_a_failed_load_job_becomes_a_load_error_naming_the_table(files):
    client = FakeClient()
    client.fail_on = "proj.ds.vendors"
    with pytest.raises(LoadError, match="proj.ds.vendors failed: .*bad parquet"):
        loaded(files, client=client)


def test_existing_table_with_other_partitioning_is_refused_before_loading(files):
    month = bigquery.TimePartitioning(type_="MONTH", field="payment_date")
    table_id = "proj.ds.payments"
    client = FakeClient(existing={table_id: FakeTable(time_partitioning=month)})
    with pytest.raises(LoadError, match="Drop the table"):
        loaded(files, client=client, partitioning="none")
    assert client.loads == []
    client = FakeClient(existing={table_id: FakeTable(time_partitioning=None)})
    with pytest.raises(LoadError, match="BQ_PARTITIONING=month"):
        loaded(files, client=client, partitioning="month")
    # A matching table is fine, in both modes.
    client = FakeClient(existing={table_id: FakeTable(time_partitioning=month)})
    loaded(files, client=client, partitioning="month")
    assert len(client.loads) == len(TABLES)
    loaded(files, client=FakeClient(existing={table_id: FakeTable()}), partitioning="none")


def test_existing_table_with_other_clustering_is_refused(files):
    client = FakeClient(existing={"proj.ds.payments": FakeTable(clustering_fields=None)})
    with pytest.raises(LoadError, match="clustered by none"):
        loaded(files, client=client)
    assert client.loads == []


def test_lookup_tables_are_not_partitioned(files):
    for table_id, cfg, _ in loaded(files)[0].loads:
        if not table_id.endswith("payments"):
            assert cfg.time_partitioning is None and cfg.clustering_fields is None


def test_schema_matches_the_export_columns(files):
    for name, columns in TABLES.items():
        got = [(f.name, f.field_type) for f in job_config(name).schema]
        assert got == columns
    types = dict(TABLES["payments"])
    assert types["amount"] == "NUMERIC" and types["payment_date"] == "DATE"
    assert types["n_sources"] == "INT64"
    assert all(f.mode == "NULLABLE" for f in job_config("payments").schema)


def test_without_the_bigquery_extra_the_error_names_the_extra(monkeypatch, files):
    monkeypatch.setitem(sys.modules, "google.cloud.bigquery", None)  # import now raises
    for call in (lambda: make_client("proj"), lambda: job_config("payments")):
        with pytest.raises(LoadError) as e:
            call()
        assert str(e.value) == EXTRA_HINT and "uv sync --extra bigquery" in EXTRA_HINT
    with pytest.raises(LoadError, match="--extra bigquery"):
        load_tables(FakeClient(), "proj", "ds", "US", files, EXPECTED)


def test_dry_run_lines_show_counts_schema_and_layout():
    counts = dict.fromkeys(TABLES, 4) | {"payments": 5, "vendors": 2}
    text = "\n".join(dry_run_lines(counts))
    assert "payments: 5 rows" in text and "vendors: 2 rows" in text
    assert "BQ_PARTITIONING=none: not partitioned, clustered by agency_id, vendor_id" in text
    assert "amount NUMERIC" in text and "WARNING" not in text
    month = "\n".join(dry_run_lines(counts, "month"))
    assert "BQ_PARTITIONING=month: partitioned by MONTH on payment_date" in month
    assert "needs billing" in month


def test_sandbox_note_says_60_days():
    assert "60 days" in SANDBOX_NOTE


def test_cli_dry_run_lists_exactly_the_exported_columns(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seed_db(tmp_path, monkeypatch)
    for var in ("GCP_PROJECT", "GOOGLE_APPLICATION_CREDENTIALS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("crp.load_bq.make_client", lambda p: pytest.fail("client was created"))
    monkeypatch.setitem(sys.modules, "google.cloud.bigquery", None)  # dry run needs no extra
    out = CliRunner().invoke(app, ["load", "--dry-run"])
    assert out.exit_code == 0, out.output
    assert "DRY RUN" in out.output and "payments: 4 rows" in out.output
    assert "BQ_PARTITIONING=none: not partitioned" in out.output
    # Per table, the dry run prints the columns of the Parquet file, names and BigQuery types.
    printed: dict[str, list[tuple[str, str]]] = {}
    current = ""
    for line in out.output.splitlines():
        if line.startswith("  ") and not line.startswith("  BQ_") and "WARNING" not in line:
            printed[current].append(tuple(line.split()))
        elif not line.startswith(" ") and ": " in line and ", load job" in line:
            current = line.split(":")[0]
            printed[current] = []
    assert list(printed) == list(TABLES)
    kinds = {"VARCHAR": "STRING", "DATE": "DATE", "DECIMAL(18,2)": "NUMERIC", "BIGINT": "INT64",
             "DOUBLE": "FLOAT64"}  # fmt: skip
    for name in TABLES:
        file_cols = duckdb.sql(
            f"DESCRIBE SELECT * FROM '{tmp_path}/data/export/{name}.parquet'"
        ).fetchall()
        assert printed[name] == [(r[0], kinds[r[1]]) for r in file_cols]


def test_cli_load_uses_the_client_and_prints_counts_and_the_expiry_note(tmp_path, monkeypatch):
    seed_db(tmp_path, monkeypatch)
    monkeypatch.setenv("GCP_PROJECT", "proj")
    monkeypatch.setenv("BQ_DATASET", "mine")
    monkeypatch.setenv("BQ_LOCATION", "EU")
    client = FakeClient(rows=ROWS)
    monkeypatch.setattr("crp.load_bq.make_client", lambda p: client)
    out = CliRunner().invoke(app, ["load"])
    assert out.exit_code == 0, out.output
    assert client.datasets[0].dataset_id == "mine" and client.datasets[0].location == "EU"
    assert "proj.mine" in out.output and "payments: 4 rows" in out.output
    assert "60 days" in out.output


def test_cli_load_without_project_fails_before_any_client(tmp_path, monkeypatch):
    seed_db(tmp_path, monkeypatch)
    monkeypatch.delenv("GCP_PROJECT", raising=False)
    monkeypatch.setattr("crp.load_bq.make_client", lambda p: pytest.fail("client was created"))
    out = CliRunner().invoke(app, ["load"])
    assert out.exit_code == 2 and "in .env or as an environment variable" in out.output


def test_cli_load_without_the_extra_exits_1_with_the_hint(tmp_path, monkeypatch):
    seed_db(tmp_path, monkeypatch)
    monkeypatch.setenv("GCP_PROJECT", "proj")
    monkeypatch.setitem(sys.modules, "google.cloud.bigquery", None)
    out = CliRunner().invoke(app, ["load"])
    assert out.exit_code == 1 and "uv sync --extra bigquery" in out.output


def test_cli_load_stops_when_vendors_are_not_matched(tmp_path, monkeypatch):
    seed_db(tmp_path, monkeypatch, matched=False)
    monkeypatch.setenv("GCP_PROJECT", "proj")
    monkeypatch.setattr("crp.load_bq.make_client", lambda p: pytest.fail("client was created"))
    out = CliRunner().invoke(app, ["load"])
    assert out.exit_code == 2 and "crp match" in out.output


def test_cli_load_exits_1_when_bigquery_has_other_row_counts(tmp_path, monkeypatch):
    seed_db(tmp_path, monkeypatch)
    monkeypatch.setenv("GCP_PROJECT", "proj")
    client = FakeClient(rows=ROWS | {"payments": 0})
    monkeypatch.setattr("crp.load_bq.make_client", lambda p: client)
    out = CliRunner().invoke(app, ["load"])
    assert out.exit_code == 1
    assert "payments: exported 4 rows, BigQuery has 0" in out.output


def test_cli_month_mode_warns_and_dry_run_names_the_mode(tmp_path, monkeypatch):
    seed_db(tmp_path, monkeypatch)
    monkeypatch.setenv("BQ_PARTITIONING", "month")
    out = CliRunner().invoke(app, ["load", "--dry-run"])
    assert out.exit_code == 0 and "BQ_PARTITIONING=month: partitioned by MONTH" in out.output
    monkeypatch.setenv("BQ_PARTITIONING", "weekly")
    assert CliRunner().invoke(app, ["load", "--dry-run"]).exit_code != 0
