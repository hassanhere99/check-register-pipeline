from datetime import UTC, datetime

import pytest
from google.api_core.exceptions import NotFound
from google.cloud import bigquery
from typer.testing import CliRunner

from crp.cli import app
from crp.export import TABLES
from crp.load_bq import SANDBOX_NOTE, LoadError, dry_run_lines, job_config, load_tables
from crp.manifest import Manifest
from crp.staging import Staging


class FakeJob:
    def result(self):
        return self


class FakeTable:
    def __init__(self, num_rows=0, time_partitioning=None):
        self.num_rows = num_rows
        self.time_partitioning = time_partitioning


class FakeClient:
    """Records calls. Has no query, insert_rows or DML methods, so using one fails the test."""

    def __init__(self, existing=None, rows=None):
        self.datasets = []
        self.loads = []  # (table_id, job_config, bytes of the file)
        self.existing = dict(existing or {})  # table_id -> FakeTable before the load
        self.rows = rows or {}  # table name -> num_rows BigQuery reports after the load
        self.loaded = set()

    def create_dataset(self, dataset, exists_ok=False):
        self.datasets.append((dataset, exists_ok))

    def load_table_from_file(self, f, table_id, job_config=None):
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


EXPECTED = {"payments": 10, "vendors": 10, "vendor_aliases": 10}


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
    [(dataset, exists_ok)] = client.datasets
    assert (dataset.project, dataset.dataset_id, dataset.location) == ("proj", "ds", "EU")
    assert exists_ok is True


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


def test_fewer_rows_in_bigquery_fails_naming_table_counts_and_expiration(files):
    client = FakeClient(rows={"payments": 3})
    with pytest.raises(LoadError) as e:
        loaded(files, client=client)
    msg = str(e.value)
    assert "payments: exported 10 rows, BigQuery has 3" in msg
    assert "vendors" not in msg and "partition expiration" in msg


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
    # A matching table is fine.
    client = FakeClient(existing={table_id: FakeTable(time_partitioning=month)})
    loaded(files, client=client, partitioning="month")
    assert len(client.loads) == 3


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
    assert types["n_source_files"] == "INT64" and types["loaded_at"] == "TIMESTAMP"


def test_dry_run_lines_show_counts_schema_and_layout():
    counts = {"payments": 5, "vendors": 2, "vendor_aliases": 3}
    text = "\n".join(dry_run_lines(counts))
    assert "payments: 5 rows" in text and "vendors: 2 rows" in text
    assert "BQ_PARTITIONING=none: not partitioned, clustered by agency_id, vendor_id" in text
    assert "amount NUMERIC" in text and "WARNING" not in text
    month = "\n".join(dry_run_lines(counts, "month"))
    assert "BQ_PARTITIONING=month: partitioned by MONTH on payment_date" in month
    assert "needs billing" in month


def test_sandbox_note_says_60_days():
    assert "60 days" in SANDBOX_NOTE


def seed(tmp_path):
    (tmp_path / "agencies.csv").write_text("agency_id,name,aliases\na1,Agency One,\n")
    m = Manifest("data/state.duckdb")
    Staging(m.con)
    m.con.execute(
        "INSERT INTO files (url, agency_id, sha256, content_type_detected, size_bytes, "
        "fetched_at, raw_path) VALUES ('u', 'a1', 'f1', 'pdf', 1, ?, 'x')",
        [datetime(2024, 1, 1, tzinfo=UTC)],
    )
    m.con.execute(
        "INSERT INTO rows_final (row_id, agency_id, source_sha256, payment_date, check_number, "
        "vendor_name_raw, vendor_name_norm, amount, description, chosen_method, final_status, "
        "vendor_id) VALUES ('r1', 'a1', 'f1', '2024-03-01', '1', 'ACME', 'ACME', "
        "5.00, NULL, 'text', 'verified', 'v1')"
    )
    m.con.execute("INSERT INTO vendors VALUES ('v1', 'ACME', 'a1', 1, 1)")
    m.con.execute("INSERT INTO vendor_aliases VALUES ('v1', 'ACME', 1)")
    m.con.execute("INSERT INTO pipeline_meta VALUES ('vendor_scope', 'agency')")
    m.close()


def test_cli_dry_run_needs_no_credentials_and_makes_no_client(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seed(tmp_path)
    for var in ("GCP_PROJECT", "GOOGLE_APPLICATION_CREDENTIALS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("crp.load_bq.make_client", lambda p: pytest.fail("client was created"))
    out = CliRunner().invoke(app, ["load", "--dry-run"])
    assert out.exit_code == 0, out.output
    assert "DRY RUN" in out.output and "payments: 1 rows" in out.output
    assert "BQ_PARTITIONING=none: not partitioned" in out.output
    assert (tmp_path / "data/export/payments.parquet").exists()


def test_cli_load_uses_the_client_and_prints_counts_and_the_expiry_note(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seed(tmp_path)
    monkeypatch.setenv("GCP_PROJECT", "proj")
    monkeypatch.setenv("BQ_DATASET", "mine")
    monkeypatch.setenv("BQ_LOCATION", "EU")
    client = FakeClient(rows={"payments": 1, "vendors": 1, "vendor_aliases": 1})
    monkeypatch.setattr("crp.load_bq.make_client", lambda p: client)
    out = CliRunner().invoke(app, ["load"])
    assert out.exit_code == 0, out.output
    assert client.datasets[0][0].dataset_id == "mine" and client.datasets[0][0].location == "EU"
    assert "proj.mine" in out.output and "payments: 1 rows" in out.output
    assert "60 days" in out.output


def test_cli_load_without_project_fails_before_any_client(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seed(tmp_path)
    monkeypatch.delenv("GCP_PROJECT", raising=False)
    monkeypatch.setattr("crp.load_bq.make_client", lambda p: pytest.fail("client was created"))
    out = CliRunner().invoke(app, ["load"])
    assert out.exit_code == 2 and "GCP_PROJECT in .env or as an environment variable" in out.output


def test_cli_export_stops_when_vendors_are_not_matched(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seed(tmp_path)
    m = Manifest("data/state.duckdb")
    m.con.execute("UPDATE rows_final SET vendor_id = NULL")
    m.close()
    out = CliRunner().invoke(app, ["export"])
    assert out.exit_code == 2 and "crp match" in out.output


def test_cli_load_exits_1_when_bigquery_has_fewer_rows(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seed(tmp_path)
    monkeypatch.setenv("GCP_PROJECT", "proj")
    client = FakeClient(rows={"payments": 0, "vendors": 1, "vendor_aliases": 1})
    monkeypatch.setattr("crp.load_bq.make_client", lambda p: client)
    out = CliRunner().invoke(app, ["load"])
    assert out.exit_code == 1
    assert "payments: exported 1 rows, BigQuery has 0" in out.output


def test_cli_month_mode_warns_and_dry_run_names_the_mode(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seed(tmp_path)
    monkeypatch.setenv("BQ_PARTITIONING", "month")
    out = CliRunner().invoke(app, ["load", "--dry-run"])
    assert out.exit_code == 0 and "BQ_PARTITIONING=month: partitioned by MONTH" in out.output
    monkeypatch.setenv("BQ_PARTITIONING", "weekly")
    assert CliRunner().invoke(app, ["load", "--dry-run"]).exit_code != 0


def test_cli_export_prints_the_match_scope_and_writes_it_to_the_file(tmp_path, monkeypatch):
    import duckdb

    monkeypatch.chdir(tmp_path)
    seed(tmp_path)
    out = CliRunner().invoke(app, ["export"])
    assert out.exit_code == 0, out.output
    assert "vendor_scope=agency" in out.output
    got = duckdb.sql("SELECT DISTINCT vendor_scope FROM 'data/export/payments.parquet'").fetchall()
    assert got == [("agency",)]
