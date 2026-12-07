"""Synthetic data only: staging rows and a tiny gold CSV built here, no real register."""

import csv
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from typer.testing import CliRunner

from crp import evaluate as ev
from crp.cli import app
from crp.manifest import Manifest
from crp.models import ExtractedRow, make_row_id
from crp.staging import Staging

D = Decimal
SHA = "f1"


def mk(check="1001", amount="100.00", vendor="ACME", when=date(2024, 3, 1), page=1, sha=SHA,
       method="text"):  # fmt: skip
    return ExtractedRow(
        agency_id="a1", source_sha256=sha, page=page, payment_date=when, check_number=check,
        vendor_name=vendor, amount=D(amount), extract_method=method,
    )  # fmt: skip


def gold_row(check="1001", amount="100.00", vendor="ACME", when=date(2024, 3, 1), page=1, sha=SHA):
    return ev.Row(sha, page, when, check, vendor, D(amount))


def stage(con, rows, method="text", sha=SHA, pages=1):
    for r in rows:
        r.source_sha256 = sha
        r.extract_method = method
    Staging(con).replace_file(
        sha, method, rows, [], pages=pages, scanned_pages=0, printed_total=None
    )


def score(manifest, gold, method="text"):
    return ev.score_method(manifest.con, method, gold)


def three_rows():
    return [
        mk("1001", "100.00", "ACME"),
        mk("1002", "250.50", "BOLT SUPPLY", date(2024, 3, 2)),
        mk("1003", "75.00", "CITY WATER", date(2024, 3, 3)),
    ]


def three_gold():
    return [
        gold_row("1001", "100.00", "ACME"),
        gold_row("1002", "250.50", "BOLT SUPPLY", date(2024, 3, 2)),
        gold_row("1003", "75.00", "CITY WATER", date(2024, 3, 3)),
    ]


# ---- gold file --------------------------------------------------------------------------------


def write_gold(path, rows):
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(ev.GOLD_COLUMNS)
        w.writerows(rows)


def test_load_gold_reads_decimals_and_blank_check_number(tmp_path):
    p = tmp_path / "gold.csv"
    write_gold(p, [["a1", SHA, 2, "2024-03-01", "", "ACME, INC", "-12.50", "void"]])
    [g] = ev.load_gold(p)
    assert (g.page, g.check_number, g.vendor_name, g.amount) == (2, "", "ACME, INC", D("-12.50"))


def test_load_gold_bad_line_stops_with_line_number(tmp_path):
    p = tmp_path / "gold.csv"
    write_gold(p, [["a1", SHA, 1, "03/01/2024", "1", "ACME", "1.00", ""]])
    with pytest.raises(SystemExit, match="line 2"):
        ev.load_gold(p)


def test_committed_gold_file_has_the_right_header_and_every_row_parses():
    # The user fills this file in, so nothing here depends on how many rows it has.
    from pathlib import Path

    path = Path("data/gold/gold_rows.csv")
    assert path.read_text(encoding="utf-8").splitlines()[0] == ",".join(ev.GOLD_COLUMNS)
    ev.load_gold(path)  # stops with the line number if a row is bad


# ---- recall and precision ---------------------------------------------------------------------


def test_perfect_match(manifest):
    stage(manifest.con, three_rows())
    r = score(manifest, three_gold())
    assert (r.recall(), r.precision()) == (1, 1)
    assert all(r.accuracy(n) == 1 for n in ev.FIELDS)
    assert r.mismatches == []


def test_missing_row_lowers_recall_only(manifest):
    stage(manifest.con, three_rows()[:2])
    r = score(manifest, three_gold())
    assert r.recall() == D(2) / 3
    assert r.precision() == 1
    assert [m["kind"] for m in r.mismatches] == ["missing"]
    assert r.mismatches[0]["gold_vendor_name"] == "CITY WATER"


def test_invented_row_lowers_precision_only(manifest):
    extra = mk("9999", "5.00", "INVENTED CO", date(2024, 3, 9))
    stage(manifest.con, [*three_rows(), extra])
    r = score(manifest, three_gold())
    assert r.recall() == 1
    assert r.precision() == D(3) / 4
    assert [m["kind"] for m in r.mismatches] == ["extra"]


def test_wrong_amount_matches_by_fallback_but_fails_amount_accuracy(manifest):
    rows = three_rows()
    rows[1] = mk("1002", "205.50", "BOLT SUPPLY", date(2024, 3, 2))  # digits swapped
    stage(manifest.con, rows)
    r = score(manifest, three_gold())
    assert (r.recall(), r.precision()) == (1, 1)
    assert r.fallback_matched == 1
    assert r.accuracy("amount") == D(2) / 3
    assert r.accuracy("check_number") == 1
    [m] = r.mismatches
    assert (m["kind"], m["field"], m["gold_amount"], m["found_amount"]) == (
        "wrong_field", "amount", D("250.50"), D("205.50"),
    )  # fmt: skip


def test_amount_is_exact_not_close(manifest):
    stage(manifest.con, [mk("1001", "100.01", "ACME")])
    r = score(manifest, [gold_row("1001", "100.00", "ACME")])
    assert r.matched == 1 and r.accuracy("amount") == 0


def test_vendor_ignores_case_and_spaces_but_not_spelling(manifest):
    stage(manifest.con, [mk("1001", vendor="acme   supply"), mk("1002", vendor="ACME SUPLY")])
    gold = [gold_row("1001", vendor="ACME SUPPLY"), gold_row("1002", vendor="ACME SUPPLY")]
    r = score(manifest, gold)
    assert r.matched == 2
    assert r.accuracy("vendor_name") == D(1) / 2


def test_unrelated_row_with_only_the_date_in_common_is_not_matched(manifest):
    stage(manifest.con, [mk("7777", "1.00", "ZED CORP")])
    r = score(manifest, [gold_row("1001", "100.00", "ACME")])
    assert r.matched == 0
    assert (r.recall(), r.precision()) == (0, 0)


def test_one_to_one_with_duplicate_payments(manifest):
    # Two identical printed payments in the gold set, but only one extracted.
    gold = [gold_row(), gold_row()]
    stage(manifest.con, [mk()])
    r = score(manifest, gold)
    assert r.matched == 1
    assert r.recall() == D(1) / 2 and r.precision() == 1
    # Two printed, two extracted (the second has occurrence 2, decision 18): both match.
    second = mk()
    second.row_id = make_row_id("a1", "1001", date(2024, 3, 1), D("100.00"), occurrence=2)
    stage(manifest.con, [mk(), second])
    r = score(manifest, gold)
    assert (r.matched, r.recall(), r.precision()) == (2, 1, 1)


def test_match_page_prefers_the_better_vendor_when_two_rows_share_a_date():
    gold = [gold_row("1", "10.00", "ALPHA"), gold_row("2", "20.00", "BETA")]
    found = [mk("x", "21.00", "BETA").model_copy(), mk("y", "11.00", "ALPHA")]
    found = [ev.Row(SHA, 1, f.payment_date, f.check_number, f.vendor_name, f.amount) for f in found]
    pairs = {(g, f) for g, f, _ in ev.match_page(gold, found)}
    assert pairs == {(0, 1), (1, 0)}


def test_pages_outside_the_gold_set_are_ignored(manifest):
    # Page 2 was extracted but never labelled: its rows must not count as false positives.
    stage(manifest.con, [*three_rows(), mk("2001", "9.00", "OTHER", page=2)], pages=2)
    r = score(manifest, three_gold())
    assert r.precision() == 1
    assert r.found_rows == 3 and r.pages == 1


def test_method_that_never_saw_a_gold_page_is_not_scored_on_it(manifest):
    stage(manifest.con, three_rows())  # text only
    r = score(manifest, three_gold(), method="ocr")
    assert r.pages == 0 and r.gold_rows == 0
    assert r.recall() is None and r.precision() is None


def test_ocr_scored_only_on_pages_it_read(manifest):
    stage(manifest.con, [mk("1001", method="ocr")], method="ocr", pages=2)
    manifest.con.execute("INSERT INTO ocr_pages VALUES (?,?,?,?)", [SHA, 1, 300, 2.0])
    gold = [gold_row("1001"), gold_row("2001", "7.00", "OTHER", page=2)]
    r = score(manifest, gold, method="ocr")
    assert r.pages == 1 and r.gold_pages == 2 and r.gold_rows == 1 and r.recall() == 1


# ---- cost -------------------------------------------------------------------------------------


def add_llm_call(con, page, tokens_in, tokens_out, sha=SHA):
    con.execute(
        "INSERT INTO llm_calls VALUES (?,?,?,?,?,?,?,?,?)",
        [sha, page, "llm", "text", "m", tokens_in, tokens_out, 1.0, datetime.now(UTC)],
    )  # fmt: skip


def test_llm_cost_with_prices(manifest):
    Staging(manifest.con)
    add_llm_call(manifest.con, 1, 1_000_000, 100_000)
    add_llm_call(manifest.con, 2, 1_000_000, 100_000)
    add_llm_call(manifest.con, 3, 5_000_000, 0)  # not a gold page
    pages = {(SHA, 1), (SHA, 2)}
    # per page: 1M in * $3 + 0.1M out * $15 = $4.50
    value, unit = ev.cost_per_page(manifest.con, "llm", pages, D("3"), D("15"))
    assert (value, unit) == ("4.50000", "USD per page")


def test_llm_cost_without_prices_says_so(manifest):
    Staging(manifest.con)
    add_llm_call(manifest.con, 1, 1000, 100)
    value, _ = ev.cost_per_page(manifest.con, "llm", {(SHA, 1)}, None, None)
    assert value == "price not set"
    value, _ = ev.cost_per_page(manifest.con, "llm", {(SHA, 1)}, D("3"), None)
    assert value == "price not set"


def test_ocr_cost_is_seconds_per_page_and_text_is_about_zero(manifest):
    Staging(manifest.con)
    manifest.con.execute("INSERT INTO ocr_pages VALUES (?,?,?,?)", [SHA, 1, 300, 2.0])
    manifest.con.execute("INSERT INTO ocr_pages VALUES (?,?,?,?)", [SHA, 2, 300, 4.0])
    manifest.con.execute("INSERT INTO ocr_pages VALUES (?,?,?,?)", [SHA, 3, 300, 99.0])
    assert ev.cost_per_page(manifest.con, "ocr", {(SHA, 1), (SHA, 2)}, None, None) == (
        "3.00", "seconds per page",
    )  # fmt: skip
    assert ev.cost_per_page(manifest.con, "text", {(SHA, 1)}, None, None)[0] == "~0"


def test_rerun_counts_once_for_cost_per_page_but_both_in_total_spend(manifest):
    Staging(manifest.con)
    old, new = datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 2, 1, tzinfo=UTC)
    for when, tokens in ((old, 3_000_000), (new, 1_000_000)):  # the --force re-run is the newer
        manifest.con.execute(
            "INSERT INTO llm_calls VALUES (?,?,?,?,?,?,?,?,?)",
            [SHA, 1, "llm", "text", "m", tokens, 0, 1.0, when],
        )
    pages = {(SHA, 1)}
    assert ev.cost_per_page(manifest.con, "llm", pages, D("2"), D("0"))[0] == "2.00000"
    assert ev.llm_total_spend(manifest.con, pages, D("2"), D("0")) == "8.00000 USD over 2 calls"
    assert ev.llm_total_spend(manifest.con, pages, None, None) == "price not set"


def test_leading_zero_only_check_number_is_wrong_but_tallied(manifest):
    stage(manifest.con, [mk("00123", "10.00", "ACME"), mk("0456", "20.00", "BOLT", page=1)])
    gold = [gold_row("123", "10.00", "ACME"), gold_row("999", "20.00", "BOLT")]
    r = score(manifest, gold)
    assert r.matched == 2
    assert r.accuracy("check_number") == 0  # both wrong for exact accuracy
    assert r.leading_zero_only == 1  # only the first differs by zeros alone
    labels = sorted(m["field"] for m in r.mismatches)
    assert labels == ["check_number", "check_number_leading_zero_only"]


# ---- tiered estimate --------------------------------------------------------------------------


def stage_tiered(manifest, bad_page_rows=()):
    """Four gold pages. Text read pages 1-3 and found nothing on page 4 (a scan)."""
    con = manifest.con
    rows = [mk(str(1000 + p), f"{p}.00", f"V{p}", page=p) for p in (1, 2, 3)]
    stage(con, rows, pages=4)
    for p in range(1, 5):
        add_llm_call(con, p, 1_000_000, 0)
    for r in rows:
        ok = r.page not in bad_page_rows
        con.execute(
            "INSERT INTO validation_results VALUES ('row', ?, ?, 'text', 'date_plausible', ?, 'x')",
            [SHA, r.row_id, ok],
        )
    return {(SHA, p) for p in range(1, 5)}


def test_tiered_estimate_arithmetic(manifest):
    pages = stage_tiered(manifest, bad_page_rows={2})
    # Failed: page 2 (a row failed) and page 4 (text found no rows). 2 of 4 = 50%.
    assert ev.text_failed_pages(manifest.con, pages) == {(SHA, 2), (SHA, 4)}
    t = ev.tiered_estimate(manifest.con, pages, D("2"), D("0"))
    # LLM costs 1M in tokens * $2 = $2.00 per page, so 50% of that is $1.00.
    assert (t["pages"], t["failed"], t["share"], t["cost"]) == (4, 2, D("0.5"), "1.00000")


def test_tiered_estimate_without_prices(manifest):
    pages = stage_tiered(manifest, bad_page_rows={2})
    t = ev.tiered_estimate(manifest.con, pages, None, None)
    assert t["share"] == D("0.5") and t["cost"] == "price not set"


def test_failed_file_check_sends_every_gold_page_of_the_file(manifest):
    pages = stage_tiered(manifest)
    manifest.con.execute(
        "INSERT INTO validation_results VALUES ('file', ?, NULL, 'text', 'sum_vs_printed_total', "
        "false, 'x')",
        [SHA],
    )
    assert ev.text_failed_pages(manifest.con, pages) == pages


def test_tiered_estimate_needs_both_methods(manifest):
    stage(manifest.con, three_rows())
    t = ev.tiered_estimate(manifest.con, {(SHA, 1)}, D("1"), D("1"))
    assert t["share"] is None


# ---- command ----------------------------------------------------------------------------------


def test_eval_command_writes_both_csvs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    m = Manifest(tmp_path / "data" / "state.duckdb")
    stage(m.con, three_rows()[:2])
    m.close()
    gold = tmp_path / "gold.csv"
    write_gold(gold, [
        ["a1", SHA, 1, "2024-03-01", "1001", "ACME", "100.00", ""],
        ["a1", SHA, 1, "2024-03-02", "1002", "BOLT SUPPLY", "250.50", ""],
        ["a1", SHA, 1, "2024-03-03", "1003", "CITY WATER", "75.00", ""],
    ])  # fmt: skip
    result = CliRunner().invoke(app, ["eval", "--method", "text", "--gold", str(gold)])
    assert result.exit_code == 0, result.output
    assert "66.7%" in result.output and "ESTIMATE" in result.output
    [table] = (tmp_path / "data" / "eval").glob("eval_*.csv")
    [miss] = (tmp_path / "data" / "eval").glob("mismatches_*.csv")
    assert "text" in table.read_text() and "missing" in miss.read_text()


def test_eval_command_refuses_an_empty_gold_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    gold = tmp_path / "gold.csv"
    write_gold(gold, [])
    result = CliRunner().invoke(app, ["eval", "--gold", str(gold)])
    assert result.exit_code == 2
