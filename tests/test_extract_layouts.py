"""Real-layout tests: one page cut from each real register family, plus the quality gate,
duplicates, provenance and robustness around them. See tests/fixtures/real/."""

import shutil
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from fixtures import make_pdfs as fx

from crp.extract.layouts import LAYOUTS
from crp.extract.money import MoneyError, parse_money_ex
from crp.extract.quality import assess
from crp.extract.runner import run_text
from crp.extract.text_pdf import FileResult, extract_pdf, parse_page_text
from crp.manifest import Manifest
from crp.models import ExtractedRow, make_row_id
from crp.staging import Staging

D = Decimal
REAL = Path(__file__).parent / "fixtures" / "real"


def real(name):
    return extract_pdf(REAL / name, "a1", "sha-" + name)


def row_at(result, check, amount):
    (hit,) = [r for r in result.rows if r.check_number == check and r.amount == D(amount)]
    return hit


def add_pdf(manifest, path, sha, url, agency="a1"):
    manifest.add(
        url=url, agency_id=agency, sha256=sha, content_type="pdf",
        size_bytes=1, etag=None, last_modified=None, raw_path=path,
    )  # fmt: skip
    return sha


def status(manifest, sha):
    sql = "SELECT extract_status, extract_reason FROM files WHERE sha256 = ?"
    return manifest.con.execute(sql, [sha]).fetchone()


def count(manifest, table):
    return manifest.con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


# ---- Cass County Claims List ----------------------------------------------------------------


def test_cass_claims_rows_and_columns():
    r = real("cass_claims_02_p1-2.pdf")
    assert r.layout == "cass_claims_list"
    assert len(r.rows) == 54 and r.rejects == []
    first = r.rows[0]
    assert (first.payment_date, first.check_number, first.vendor_name, first.amount) == (
        date(2026, 2, 5), "162653", "WESTERN WASTE INDUSTRIE", D("352.62"),
    )  # fmt: skip
    assert first.description == "DPS WEIGH STATION"
    assert first.account_number == "010-576-250" and first.account_name == "WASTE MANAGEMENT"
    big = row_at(r, "162666", "1444.33")
    assert (big.vendor_name, big.description) == ("CENTERPOINT ENERGY ENTE", "CASS CO COURT HOUSE")
    assert row_at(r, "162675", "5061.32").description == "1/14 MEALS 1/8-1/14"


def test_cass_claims_fund_split_lines_are_separate_rows():
    r = real("cass_claims_02_p1-2.pdf")
    fire = [x for x in r.rows if x.check_number == "162661"]
    assert [(x.vendor_name, x.amount, x.description) for x in fire] == [
        ("AMERICAN FIRE PROTECTIO", D("35.00"), "FEB HISTORIC CH"),
        ("AMERICAN FIRE PROTECTIO", D("35.00"), "FEB LE&JC"),
    ]
    assert fire[0].row_id != fire[1].row_id  # same key, kept as occurrence 1 and 2


def test_cass_vendor_cut_by_the_source_is_flagged():
    r = real("cass_claims_02_p1-2.pdf")
    assert "vendor_truncated" in row_at(r, "162653", "352.62").flags
    short = [x for x in r.rows if x.vendor_name == "ALBERTSON GARY"][0]
    assert "vendor_truncated" not in short.flags


def test_cass_page_without_a_header_row_uses_the_previous_columns():
    r = real("cass_claims_02_p1-2.pdf")
    page2 = [x for x in r.rows if x.page == 2]
    assert [(x.check_number, x.vendor_name, x.amount) for x in page2] == [
        ("162700", "BOWIE CASS ELECTRIC COO", D("38.91")),
        ("162709", "ALBERTSON GARY", D("236.00")),
    ]
    assert page2[1].payment_date == date(2026, 2, 10)


def test_cass_description_that_runs_into_the_date_is_split():
    r = real("cass_claims_04_p3_glued_date.pdf")
    assert r.rejects == []
    row = row_at(r, "163371", "5000.00")
    assert row.payment_date == date(2026, 4, 14)
    assert row.vendor_name == "BRYAN INFORMATION TECHN"


def test_cass_voided_checks_are_not_payments_but_are_kept_as_rejects():
    r = real("cass_claims_07_p5_voids.pdf")
    assert len(r.rows) == 50 and r.void_lines == 4
    assert all(x.reason == "voided check (V suffix)" for x in r.rejects)
    assert {x.check_number for x in r.rows}.isdisjoint({"164369", "164370"})
    assert r.void_total == D("1027.25")
    assert [x.raw_line for x in r.rejects][0].endswith("07/28/2026 164369V 300.00")


def test_cass_grand_total_block_gives_the_printed_total_with_misplaced_comma():
    r = real("cass_claims_07_last.pdf")
    assert r.rows == [] and r.rejects == []
    assert r.printed_total == D("1239383.47")  # "GRAND TOTAL AMOUNT 1239,383.47"
    assert r.printed_voids == D("63107.45")  # "TOTAL CHECKS VOIDED", not a grand total


# ---- Cass Raw register ----------------------------------------------------------------------


def test_cass_raw_register_is_detected_and_not_parsed():
    r = real("cass_raw_01_p1.pdf")
    assert r.layout == "cass_raw_register"
    assert r.rows == [] and r.rejects == []
    assert "payments come from the Claims List" in r.skip_reason
    assert assess(r)[0] == "skipped"


def test_raw_register_file_gets_status_skipped(manifest):
    sha = add_pdf(manifest, REAL / "cass_raw_01_p1.pdf", "raw", "http://x/01.2026 Raw.pdf")
    summary = run_text(manifest)
    assert (summary.skipped, summary.rows, summary.failed) == (1, 0, 0)
    st, why = status(manifest, sha)
    assert st == "skipped" and why.startswith("cass raw register: payments come from")
    assert count(manifest, "rows_extracted") == 0


# ---- Potter County --------------------------------------------------------------------------


def test_potter_detail_page():
    r = real("potter_p7_detail.pdf")
    assert r.layout == "potter_check_register"
    assert len(r.rows) == 34 and r.rejects == []  # "Total - Wire / Check #" lines are skipped
    first = r.rows[0]
    assert (first.payment_date, first.check_number, first.vendor_name, first.amount) == (
        date(2020, 9, 28), "192348", "CARD SERVICE CENTER - MASTERCARD", D("300.00"),
    )  # fmt: skip
    assert (first.fund, first.department, first.invoice_number) == (
        "110", "DETENTION CENTER", "0369 9/9/20",
    )  # fmt: skip
    assert first.description == "2 TEEX AND GILES REFUND"
    pex = row_at(r, "192357", "98.00")
    assert (pex.vendor_name, pex.description, pex.fund) == (
        "CURRIE DRILLING CO", '1.25" PEX PROPRESS ADAPT', "202",
    )  # fmt: skip
    assert "-" in first.vendor_name and "‐" not in first.vendor_name


def test_potter_last_page_grand_total_beats_the_payroll_total():
    r = real("potter_last.pdf")
    assert r.rows == []
    # "Total Payroll TransferS 1,698,082.22" comes first and is only a subtotal.
    assert r.printed_total == D("2695664.72")


# ---- layout detection and override ----------------------------------------------------------


def test_every_profile_has_a_distinct_signature_that_matches_only_its_own_header():
    names = {
        "cass_claims_02_p1-2.pdf": "cass_claims_list",
        "cass_raw_01_p1.pdf": "cass_raw_register",
        "potter_p7_detail.pdf": "potter_check_register",
    }
    for file, layout in names.items():
        assert real(file).layout == layout
    assert set(names.values()) == set(LAYOUTS)


def test_no_matching_header_means_generic(tmp_path):
    path = fx.write_pdf(tmp_path / "c.pdf", fx.CLEAN)
    r = extract_pdf(path, "a1", "s")
    assert r.layout == "generic" and len(r.rows) == 5


def test_layout_can_be_forced_and_unknown_names_are_refused(tmp_path):
    forced = extract_pdf(REAL / "cass_claims_02_p1-2.pdf", "a1", "s", layout="generic")
    assert forced.layout == "generic"  # the line parser does not understand these lines
    assert forced.rows == []
    with pytest.raises(ValueError, match="unknown layout"):
        extract_pdf(REAL / "cass_claims_02_p1-2.pdf", "a1", "s", layout="nope")


def test_sources_csv_layout_column_is_optional_and_used(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from crp.cli import app
    from crp.crawl import read_sources

    csv_path = tmp_path / "sources.csv"
    csv_path.write_text(
        "agency_id,agency_name,state,url,expected_format,verified\n"
        "a1,A,XX,http://x/,pdf_text,no\n"
    )
    assert read_sources(csv_path)[0].layout == ""  # old files without the column still load
    csv_path.write_text(
        "agency_id,agency_name,state,url,expected_format,verified,file_hosts,layout\n"
        "a1,A,XX,http://x/,pdf_text,no,,cass_raw_register\n"
    )
    monkeypatch.chdir(tmp_path)
    m = Manifest("data/state.duckdb")
    add_pdf(m, REAL / "cass_claims_02_p1-2.pdf", "claims", "http://x/c.pdf")
    m.close()
    out = CliRunner().invoke(app, ["extract", "--method", "text"])
    assert out.exit_code == 0 and "skipped=1" in out.output  # forced to the skipped layout
    csv_path.write_text(csv_path.read_text().replace("cass_raw_register", "nope"))
    assert CliRunner().invoke(app, ["extract", "--method", "text", "--force"]).exit_code == 2


# ---- money ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "token,value,warnings",
    [
        ("1036,491.92", "1036491.92", ["misplaced_comma"]),
        ("1339,861.02", "1339861.02", ["misplaced_comma"]),
        ("1,036,491.92", "1036491.92", []),
        ("$(1,200.00)", "-1200.00", []),
        ("(1,200.00)", "-1200.00", []),
        ("1,200.00-", "-1200.00", []),
        ("$-3.00", "-3.00", []),
        ("$1,234.56", "1234.56", []),
    ],
)
def test_money_forms(token, value, warnings):
    assert parse_money_ex(token) == (D(value), warnings)


def test_amount_outside_decimal_18_2_is_refused():
    with pytest.raises(MoneyError, match="out of range"):
        parse_money_ex("99999999999999999999.00")
    with pytest.raises(ValueError):
        ExtractedRow(
            agency_id="a", source_sha256="s", page=1, payment_date=date(2024, 1, 1),
            vendor_name="X", amount=D("1e16"), extract_method="text",
        )  # fmt: skip


def parse_text(text):
    result = FileResult()
    return parse_page_text(text, 1, result, "a1", "sha"), result


def test_overflowing_amount_is_a_reject_with_a_reason():
    drafts, result = parse_text("01/05/2024 10234 ACME SUPPLY 99999999999999999999.00")
    assert drafts == []
    assert "out of range" in result.rejects[0].reason


def test_run_continues_after_an_overflowing_amount(manifest, tmp_path):
    pages = [[
        ("01/05/2024", "10234", "GOOD CO", "$10.00"),
        ("01/05/2024", "10235", "HUGE CO", "99999999999999999999.00"),
        ("01/06/2024", "10236", "ALSO GOOD CO", "$20.00"),
    ]]  # fmt: skip
    path = fx.write_pdf(tmp_path / "o.pdf", pages)
    sha = add_pdf(manifest, path, "o", "http://x/o.pdf")
    summary = run_text(manifest)
    assert (summary.rows, summary.rejects, summary.failed) == (2, 1, 0)
    assert status(manifest, sha)[0] == "suspect"  # 1 of 3 lines rejected: above 10%


# ---- generic layout: ambiguous amounts, wraps, totals ---------------------------------------


def test_two_money_tokens_without_columns_is_ambiguous():
    line = "01/05/2024 10234 ACME SUPPLY 1,200.00 Rate 4.50"
    drafts, result = parse_text(line)
    assert drafts == []
    assert [(r.reason, r.raw_line) for r in result.rejects] == [("ambiguous amount", line)]


def test_a_title_line_is_not_glued_onto_the_vendor():
    text = "01/05/2024 10234 ACME CO $10.00\nPOTTER COUNTY CHECK REGISTER September 2020"
    drafts, result = parse_text(text)
    assert drafts[0].vendor == "ACME CO" and drafts[0].wrap_lines == 0
    assert result.rejects == []


def test_a_line_with_a_date_is_not_a_wrap():
    drafts, _ = parse_text("01/05/2024 10234 ACME CO $10.00\nRun for period 01/31/2024")
    assert drafts[0].vendor == "ACME CO"


def test_plain_total_never_overwrites_a_grand_total():
    _, result = parse_text("Grand Total  $100.00\nTotal 5.00")
    assert result.printed_total == D("100.00")
    _, result = parse_text("Total 5.00\nGrand Total  $100.00\nTotal 7.00")
    assert result.printed_total == D("100.00")


def test_explicit_total_check_amount_beats_a_plain_total():
    _, result = parse_text("TOTAL CHECK AMOUNT 50.00\nTotal 5.00")
    assert result.printed_total == D("50.00")


# ---- row_id ---------------------------------------------------------------------------------


def test_row_id_differs_by_vendor_but_not_by_spelling_noise():
    a = make_row_id("a1", "", date(2024, 1, 5), D("100"), vendor="ACME CO")
    assert a != make_row_id("a1", "", date(2024, 1, 5), D("100"), vendor="BETA CO")
    assert a == make_row_id("a1", "", date(2024, 1, 5), D("100"), vendor="Acme Co.")


def test_two_vendors_with_the_same_date_and_amount_in_different_files_both_stay(
    manifest, tmp_path
):
    one = [[("06/01/2024", "", "ACME CO", "$100.00")]]
    two = [[("06/01/2024", "", "BETA CO", "$100.00")]]
    add_pdf(manifest, fx.write_pdf(tmp_path / "1.pdf", one), "s1", "http://x/1.pdf")
    add_pdf(manifest, fx.write_pdf(tmp_path / "2.pdf", two), "s2", "http://x/2.pdf")
    run_text(manifest)
    assert count(manifest, "rows_extracted") == 2


# ---- quality gate ---------------------------------------------------------------------------


def make_result(amounts, rejects=0, printed=None, scanned=(), pages=1):
    r = FileResult(pages=pages, printed_total=printed, scanned_pages=list(scanned))
    for i, a in enumerate(amounts):
        r.rows.append(
            ExtractedRow(
                agency_id="a", source_sha256="s", page=1, payment_date=date(2024, 1, 1),
                check_number=str(i), vendor_name="V", amount=D(a), extract_method="text",
            )  # fmt: skip
        )
    from crp.models import RejectedRow

    r.rejects = [
        RejectedRow(agency_id="a", source_sha256="s", page=1, raw_line="x", reason="r",
                    extract_method="text")  # fmt: skip
    ] * rejects
    return r


def test_gate_done_when_rows_and_total_agree():
    assert assess(make_result(["1.00", "2.00"], printed=D("3.00"))) == ("done", None)
    assert assess(make_result(["1.00", "2.00"], printed=D("3.01")))[0] == "done"  # within 0.01
    assert assess(make_result(["1.00", "2.00"]))[0] == "done"  # no printed total, nothing to check


def test_gate_suspect_on_total_mismatch_with_reason():
    status_, reason = assess(make_result(["1000.00", "234.00"], printed=D("1300.00")))
    assert status_ == "suspect"
    assert reason == "total mismatch: rows 1,234.00 vs printed 1,300.00"


def test_gate_reject_ratio_limit_is_ten_percent():
    assert assess(make_result(["1.00"] * 9, rejects=1))[0] == "done"  # exactly 10%
    status_, reason = assess(make_result(["1.00"] * 8, rejects=2))
    assert status_ == "suspect" and "reject ratio 20.0%" in reason


def test_gate_failed_with_no_rows_and_partial_when_scanned():
    assert assess(make_result([], rejects=5))[0] == "failed"
    assert assess(make_result([], scanned=[1], pages=1))[0] == "partial"
    assert assess(make_result(["1.00"], scanned=[2], pages=2))[0] == "partial"


def test_gate_void_total_must_match_too():
    r = make_result(["1.00"], printed=D("1.00"))
    r.void_total, r.printed_voids = D("5.00"), D("6.00")
    status_, reason = assess(r)
    assert status_ == "suspect" and reason.startswith("void total mismatch")


def test_run_marks_suspect_and_keeps_the_rows(manifest, tmp_path):
    path = fx.write_pdf(tmp_path / "v.pdf", fx.VOIDS)  # rows add up to 2,424.50, prints 2,500.00
    sha = add_pdf(manifest, path, "v", "http://x/v.pdf")
    summary = run_text(manifest)
    st, why = status(manifest, sha)
    assert st == "suspect" and why == "total mismatch: rows 2,424.50 vs printed 2,500.00"
    assert (summary.suspect, count(manifest, "rows_extracted")) == (1, 5)


def test_run_marks_failed_when_nothing_can_be_read(manifest, tmp_path):
    path = fx.write_pdf(tmp_path / "n.pdf", [["COUNTY OF EXAMPLE", "no payments on this page"]])
    sha = add_pdf(manifest, path, "n", "http://x/n.pdf")
    assert run_text(manifest).failed == 1
    st, why = status(manifest, sha)
    assert st == "failed" and "no rows extracted" in why


# ---- duplicate files ------------------------------------------------------------------------


def test_identical_text_marks_the_second_file_duplicate_and_stages_nothing(manifest, tmp_path):
    a = tmp_path / "a.pdf"
    b = tmp_path / "b.pdf"
    shutil.copy(REAL / "cass_claims_02_p1-2.pdf", a)
    # Different bytes (so a different sha256), same text.
    b.write_bytes(a.read_bytes() + b"\n% harmless trailing comment\n")
    add_pdf(manifest, a, "sha-a", "http://x/02.pdf")
    add_pdf(manifest, b, "sha-b", "http://x/05 Raw.pdf")
    summary = run_text(manifest)
    assert (summary.duplicate, summary.rows) == (1, 54)
    assert status(manifest, "sha-a")[0] == "done"
    st, why = status(manifest, "sha-b")
    assert st == "duplicate" and "sha-a" in why
    assert count(manifest, "rows_extracted") == 54 and count(manifest, "row_sources") == 54
    assert manifest.con.execute(
        "SELECT duplicate_of FROM file_extracts WHERE source_sha256 = 'sha-b'"
    ).fetchone() == ("sha-a",)
    # --force on both keeps the same outcome: the first file stays the original.
    run_text(manifest, force=True)
    assert status(manifest, "sha-a")[0] == "done" and status(manifest, "sha-b")[0] == "duplicate"
    assert count(manifest, "rows_extracted") == 54


# ---- robustness: one bad file never stops the run -------------------------------------------


def test_a_database_error_in_one_file_marks_it_failed_and_the_run_continues(
    manifest, tmp_path, monkeypatch
):
    add_pdf(manifest, fx.write_pdf(tmp_path / "1.pdf", fx.CLEAN), "s1", "http://x/1.pdf")
    add_pdf(manifest, fx.write_pdf(tmp_path / "2.pdf", fx.WRAPPED), "s2", "http://x/2.pdf")
    original = Staging.replace_file

    def flaky(self, sha256, *args, **kwargs):
        if sha256 == "s1":
            raise RuntimeError("disk is on fire")
        return original(self, sha256, *args, **kwargs)

    monkeypatch.setattr(Staging, "replace_file", flaky)
    summary = run_text(manifest)
    assert (summary.files, summary.failed, summary.rows) == (2, 1, 5)
    st, why = status(manifest, "s1")
    assert st == "failed" and "disk is on fire" in why
    assert status(manifest, "s2")[0] == "done"
    assert count(manifest, "rows_extracted") == 5


def test_rows_and_status_commit_together(manifest, tmp_path, monkeypatch):
    add_pdf(manifest, fx.write_pdf(tmp_path / "1.pdf", fx.CLEAN), "s1", "http://x/1.pdf")

    real_set = Manifest.set_status

    def set_status(self, url, sha256, column, st, reason=None):
        if st == "done":
            raise RuntimeError("status update failed")
        return real_set(self, url, sha256, column, st, reason)

    monkeypatch.setattr(Manifest, "set_status", set_status)
    assert run_text(manifest).failed == 1
    assert count(manifest, "rows_extracted") == 0  # rolled back with the status
    assert status(manifest, "s1")[0] == "failed"


# ---- provenance across files and --force ----------------------------------------------------


def test_force_on_one_file_never_loses_a_row_shared_with_another(manifest, tmp_path):
    url = "http://x/ytd.pdf"
    add_pdf(manifest, fx.write_pdf(tmp_path / "v1.pdf", fx.YTD_V1), "sha-v1", url)
    add_pdf(manifest, fx.write_pdf(tmp_path / "v2.pdf", fx.YTD_V2), "sha-v2", url)
    run_text(manifest)
    assert count(manifest, "rows_extracted") == 5 and count(manifest, "row_sources") == 8
    first = manifest.con.execute(
        "SELECT source_sha256 FROM rows_extracted WHERE check_number = '10234'"
    ).fetchone()[0]
    assert first == "sha-v1"  # the first file to stage a row keeps it
    # Redo only v1: its rows must survive because v2 also links to them.
    manifest.con.execute("UPDATE files SET extract_status = NULL WHERE sha256 = 'sha-v1'")
    run_text(manifest)
    assert count(manifest, "rows_extracted") == 5 and count(manifest, "row_sources") == 8
    # Redo v1 when its content no longer has the rows: shared rows stay, pointing at v2.
    staging = Staging(manifest.con)
    staging.replace_file("sha-v1", "text", [], [], pages=1, scanned_pages=0, printed_total=None)
    assert count(manifest, "rows_extracted") == 5
    assert count(manifest, "row_sources") == 5
    owners = manifest.con.execute("SELECT DISTINCT source_sha256 FROM rows_extracted").fetchall()
    assert owners == [("sha-v2",)]
    # Removing the last link removes the row.
    staging.replace_file("sha-v2", "text", [], [], pages=1, scanned_pages=0, printed_total=None)
    assert count(manifest, "rows_extracted") == 0


def test_database_from_the_first_pr2_version_is_migrated(tmp_path):
    import duckdb

    con = duckdb.connect(str(tmp_path / "old.duckdb"))
    con.execute(
        """CREATE TABLE rows_extracted (row_id VARCHAR NOT NULL, extract_method VARCHAR NOT NULL,
        agency_id VARCHAR NOT NULL, source_sha256 VARCHAR NOT NULL, page INTEGER NOT NULL,
        payment_date DATE NOT NULL, check_number VARCHAR NOT NULL, vendor_name VARCHAR NOT NULL,
        amount DECIMAL(18, 2) NOT NULL, description VARCHAR, wrap_lines INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (row_id, extract_method))"""
    )
    con.execute(
        "INSERT INTO rows_extracted VALUES ('r1','text','a1','shaX',1,'2024-01-01','1','V',"
        "1.00,NULL,0)"
    )
    Staging(con)
    assert con.execute("SELECT row_id, source_sha256 FROM row_sources").fetchall() == [
        ("r1", "shaX")
    ]
    cols = {r[0] for r in con.execute("DESCRIBE rows_extracted").fetchall()}
    assert {"account_number", "fund", "flags"} <= cols


# ---- --retry-failed -------------------------------------------------------------------------


def test_retry_failed_redoes_only_failed_and_suspect_files(manifest, tmp_path):
    add_pdf(manifest, fx.write_pdf(tmp_path / "ok.pdf", fx.CLEAN), "ok", "http://x/ok.pdf")
    add_pdf(manifest, fx.write_pdf(tmp_path / "sus.pdf", fx.VOIDS), "sus", "http://x/sus.pdf")
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"%PDF-1.4 not a pdf")
    add_pdf(manifest, bad, "bad", "http://x/bad.pdf")
    run_text(manifest)
    assert [status(manifest, s)[0] for s in ("ok", "sus", "bad")] == ["done", "suspect", "failed"]
    # nothing to do without the flag, and the done file is left alone with it
    assert run_text(manifest).files == 0
    summary = run_text(manifest, retry_failed=True)
    assert summary.files == 2
    assert status(manifest, "ok")[0] == "done"


def test_retry_failed_after_the_file_is_fixed(manifest, tmp_path):
    path = tmp_path / "f.pdf"
    path.write_bytes(b"%PDF-1.4 not a pdf")
    add_pdf(manifest, path, "f", "http://x/f.pdf")
    assert run_text(manifest).failed == 1
    fx.write_pdf(path, fx.CLEAN)  # the file on disk is now readable
    summary = run_text(manifest, retry_failed=True)
    assert (summary.files, summary.failed, summary.rows) == (1, 0, 5)
    assert status(manifest, "f") == ("done", None)


def test_cli_retry_failed_and_force_are_exclusive(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from crp.cli import app

    monkeypatch.chdir(tmp_path)
    out = CliRunner().invoke(app, ["extract", "--method", "text", "--force", "--retry-failed"])
    assert out.exit_code == 2
    assert CliRunner().invoke(app, ["extract", "--method", "text", "--retry-failed"]).exit_code == 0


# ---- settings -------------------------------------------------------------------------------


def test_extract_settings_work_without_env_file_or_email(tmp_path, monkeypatch):
    from crp.config import get_settings

    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.delenv("CONTACT_EMAIL", raising=False)
    assert get_settings(require_email=False).contact_email == ""
    with pytest.raises(SystemExit):
        get_settings()


# ---- letter-spaced text ("T C S D U") ---------------------------------------------------------


def _words(spec, size=8.0):
    """(text, x0, x1) triples to the (Word, size) pairs join_letter_spaced takes."""
    from crp.extract.layouts import Word

    return [(Word(t, x0, x1), size) for t, x0, x1 in spec]


def _letters(text, x, step, width=4.0):
    return [(ch, x + i * step, x + i * step + width) for i, ch in enumerate(text)]


def test_letter_spaced_vendor_is_one_word_on_the_real_potter_page():
    r = real("potter_p3.pdf")
    checks = {"192292", "192293", "192294", "192295", "192296"}
    tcsdu = [x for x in r.rows if x.check_number in checks]
    assert [x.vendor_name for x in tcsdu] == ["TCSDU"] * 5
    assert not any("T C S" in x.vendor_name for x in r.rows)
    assert len(r.rows) == 27 and not r.rejects


def test_join_letter_spaced_joins_a_tight_even_run():
    from crp.extract.text_pdf import join_letter_spaced

    words = _words(_letters("TCSDU", 138.0, 5.9))
    assert [w.text for w in join_letter_spaced(words)] == ["TCSDU"]
    assert join_letter_spaced(words)[0].x0 == 138.0


def test_join_letter_spaced_leaves_real_words_alone():
    from crp.extract.text_pdf import join_letter_spaced

    cases = {
        "A B C SUPPLY": [*_letters("A", 100, 0), *_letters("B", 106, 0), *_letters("C", 112, 0),
                         ("SUPPLY", 120, 160)],  # fmt: skip
        "J K SMITH": [*_letters("J", 100, 0), *_letters("K", 106, 0), ("SMITH", 114, 140)],
        "ONE": [("ONE", 100, 120)],
    }
    for text, spec in cases.items():
        assert [w.text for w in join_letter_spaced(_words(spec))] == [w[0] for w in spec], text


def test_join_letter_spaced_needs_narrow_even_gaps_and_letters():
    from crp.extract.text_pdf import join_letter_spaced

    wide = _words([*_letters("T", 100, 0), *_letters("C", 130, 0), *_letters("S", 160, 0),
                   *_letters("D", 190, 0)])  # fmt: skip
    assert len(join_letter_spaced(wide)) == 4  # gaps of 26 pt are word gaps
    uneven = _words([*_letters("T", 100, 0), *_letters("C", 106, 0), *_letters("S", 112, 0),
                     *_letters("D", 120, 0)])  # fmt: skip
    assert len(join_letter_spaced(uneven)) == 4  # one gap 4 pt, the others 2 pt
    digits = _words([*_letters("1", 100, 0), *_letters("2", 106, 0), *_letters("3", 112, 0),
                     *_letters("4", 118, 0)])  # fmt: skip
    assert len(join_letter_spaced(digits)) == 4
    mixed = _words(_letters("TCSD", 100, 6)) + _words([("PAYROLL", 200, 240)])
    assert [w.text for w in join_letter_spaced(mixed)] == ["TCSD", "PAYROLL"]


def test_letter_spaced_text_in_a_synthetic_pdf(tmp_path):
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    from crp.extract.text_pdf import page_lines

    path = tmp_path / "ls.pdf"
    c = canvas.Canvas(str(path), pagesize=A4)
    c.setFont("Helvetica", 8)
    y = A4[1] - 100
    for i, ch in enumerate("TCSDU"):  # one glyph at a time, 6 pt apart: letter spacing
        c.drawString(100 + i * 6, y, ch)
    c.drawString(300, y, "PAYROLL")
    y -= 20
    for text, x in (("A", 100), ("B", 112), ("C", 124), ("SUPPLY", 142)):  # word gaps
        c.drawString(x, y, text)
    c.save()
    import pdfplumber

    with pdfplumber.open(path) as pdf:
        lines = page_lines(pdf.pages[0])
    assert [w.text for w in lines[0].words] == ["TCSDU", "PAYROLL"]
    assert [w.text for w in lines[1].words] == ["A", "B", "C", "SUPPLY"]
