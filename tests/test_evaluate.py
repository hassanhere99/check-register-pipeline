"""Evaluation tests. Synthetic staging rows and tiny gold CSVs, plus one real Potter page
(tests/fixtures/real/potter_p3.pdf) for the gold helper."""

import ast
import csv
import re
import shutil
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from typer.testing import CliRunner

from crp import evaluate as ev
from crp import gold as goldmod
from crp.cli import app
from crp.manifest import Manifest
from crp.models import ExtractedRow, RejectedRow
from crp.staging import LlmCall, Staging

D = Decimal
SHA = "f1"
REAL = Path(__file__).parent / "fixtures" / "real"
T0 = datetime(2026, 1, 1, tzinfo=UTC)


def mk(check="1001", amount="100.00", vendor="ACME", when=date(2024, 3, 1), page=1, flags="",
       row_id=""):  # fmt: skip
    r = ExtractedRow(
        agency_id="a1", source_sha256=SHA, page=page, payment_date=when, check_number=check,
        vendor_name=vendor, amount=D(amount), extract_method="text", flags=flags,
    )  # fmt: skip
    if row_id:
        r.row_id = row_id
    return r


def gold_row(check="1001", amount="100.00", vendor="ACME", when=date(2024, 3, 1), page=1, sha=SHA,
             notes=""):  # fmt: skip
    return ev.Row(sha, page, when, check, vendor, D(amount), notes=notes)


def add_file(m, sha=SHA, status="done", agency="a1"):
    url = f"http://x/{sha}.pdf"
    m.add(
        url=url, agency_id=agency, sha256=sha, content_type="pdf", size_bytes=1,
        etag=None, last_modified=None, raw_path=Path(f"{sha}.pdf"),
    )  # fmt: skip
    if status:
        m.set_status(url, sha, "extract_status", status)
    return url


def stage(m, rows, method="text", sha=SHA, pages=3, status="done", duplicate_of=None,
          rejects=(), ocr_pages=None, llm_calls=None, add=True):  # fmt: skip
    """A file in the manifest plus its rows for one method (what the runners do)."""
    if add and not m.con.execute("SELECT 1 FROM files WHERE sha256 = ?", [sha]).fetchone():
        add_file(m, sha, status)
    for r in rows:
        r.source_sha256 = sha
        r.extract_method = method
    Staging(m.con).replace_file(
        sha, method, list(rows), list(rejects), pages=pages, scanned_pages=0, printed_total=None,
        duplicate_of=duplicate_of, ocr_pages=ocr_pages, llm_calls=llm_calls,
    )  # fmt: skip


def reject_void(sha=SHA, page=1, method="text"):
    return RejectedRow(
        agency_id="a1", source_sha256=sha, page=page, raw_line="X 1001V 5.00",
        reason="voided check (V suffix)", extract_method=method,
    )  # fmt: skip


def call(run="r1", page=1, chunk=1, tin=100, tout=50, secs=2.0, cost=None, error=None, minutes=0,
         provider="ollama", model="m1"):  # fmt: skip
    return LlmCall(
        run_id=run, provider=provider, model=model, page=page, chunk=chunk, input_tokens=tin,
        output_tokens=tout, latency_seconds=secs, truncated=False, error=error,
        cost_usd=None if cost is None else D(cost), created_at=T0 + timedelta(minutes=minutes),
    )  # fmt: skip


def score(m, gold, method="text"):
    return ev.score_method(m.con, method, gold)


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


def write_gold(path, rows, encoding="utf-8"):
    with path.open("w", newline="", encoding=encoding) as f:
        w = csv.writer(f)
        w.writerow(ev.GOLD_COLUMNS)
        w.writerows(rows)


def load_error(tmp_path, rows, shas=None):
    p = tmp_path / "gold.csv"
    write_gold(p, rows)
    with pytest.raises(SystemExit) as e:
        ev.load_gold(p, shas)
    return str(e.value)


def test_committed_gold_file_has_the_right_header_and_every_row_parses():
    # The owner fills this file in, so nothing here depends on how many rows it has.
    path = Path(__file__).parent.parent / "data" / "gold" / "gold_rows.csv"
    assert path.read_text(encoding="utf-8").splitlines()[0] == ",".join(ev.GOLD_COLUMNS)
    ev.load_gold(path)  # stops with the line number if a row is bad


def test_pages_plan_is_sound():
    rows = list(csv.DictReader(Path("data/gold/pages_plan.csv").open()))
    assert 15 <= len(rows) <= 20
    assert list(rows[0]) == ["agency_id", "source_sha256", "file_name", "page", "why"]
    assert len({(r["source_sha256"], r["page"]) for r in rows}) == len(rows)
    for r in rows:
        assert "Raw" not in r["file_name"] and not r["source_sha256"].startswith("27d5996e")
    months = {r["file_name"][:2] for r in rows if r["agency_id"] == "cass_tx"}
    assert len(months) >= 6


def test_load_gold_reads_decimals_blank_check_number_and_void_note(tmp_path):
    p = tmp_path / "gold.csv"
    write_gold(p, [["a1", SHA, 2, "2024-03-01", "", "ACME, INC", "12.50", "void"]])
    [g] = ev.load_gold(p)
    assert (g.page, g.check_number, g.vendor_name, g.amount) == (2, "", "ACME, INC", D("12.50"))
    assert g.is_void and g.line == 2


def test_load_gold_accepts_a_bom_and_skips_blank_rows(tmp_path):
    p = tmp_path / "gold.csv"
    write_gold(p, [
        ["a1", SHA, 1, "2024-03-01", "1", "ACME", "1.00", ""],
        ["", "", "", "", "", "", "", ""],
        [" ", "", "", "", "", "", "", ""],
        ["a1", SHA, 1, "2024-03-02", "2", "BOLT", "2.00", ""],
    ], encoding="utf-8-sig")  # fmt: skip
    assert [g.check_number for g in ev.load_gold(p)] == ["1", "2"]


@pytest.mark.parametrize(
    ("amount", "hint"),
    [("$5.00", r"\$"), ("1,234.50", "comma"), ("(5.00)", "parentheses"), ("NaN", "finite"),
     ("Infinity", "finite"), ("-Infinity", "finite"), ("5.00-", "trailing minus"),
     ("abc", "not a number"), ("1.234", "decimals"), ("", "empty")],
)  # fmt: skip
def test_load_gold_bad_amounts_name_the_line_and_the_fix(tmp_path, amount, hint):
    msg = load_error(tmp_path, [
        ["a1", SHA, 1, "2024-03-01", "1", "OK", "1.00", ""],
        ["a1", SHA, 1, "2024-03-01", "1", "ACME", amount, ""],
    ])  # fmt: skip
    assert "line 3" in msg and "line 2" not in msg
    assert re.search(hint, msg)


def test_load_gold_non_iso_date_has_a_hint_and_all_errors_are_listed(tmp_path):
    msg = load_error(tmp_path, [
        ["a1", SHA, 1, "03/01/2024", "1", "ACME", "1.00", ""],
        ["a1", SHA, 1, "2024-03-01", "1", "ACME", "$1.00", ""],
        ["a1", SHA, 0, "2024-03-01", "1", "ACME", "1.00", ""],
    ])  # fmt: skip
    assert "line 2" in msg and "YYYY-MM-DD" in msg
    assert "line 3" in msg and "line 4" in msg and "PDF page number" in msg


def test_load_gold_refuses_unverified_rows(tmp_path):
    msg = load_error(tmp_path, [
        ["a1", SHA, 1, "2024-03-01", "1", "ACME", "1.00", "UNVERIFIED"],
        ["a1", SHA, 1, "2024-03-01", "2", "ACME", "1.00", ""],
        ["a1", SHA, 1, "2024-03-01", "3", "ACME", "1.00", "void unverified"],
    ])  # fmt: skip
    assert "2 rows are still marked UNVERIFIED" in msg and "2, 4" in msg


def test_load_gold_expands_a_unique_sha_prefix(tmp_path):
    p = tmp_path / "gold.csv"
    write_gold(p, [["a1", "abc1", 1, "2024-03-01", "1", "ACME", "1.00", ""]])
    [g] = ev.load_gold(p, {"abc123", "def456"})
    assert g.sha == "abc123"


def test_load_gold_sha_prefix_unknown_or_ambiguous_is_an_error(tmp_path):
    row = [["a1", "abc", 1, "2024-03-01", "1", "ACME", "1.00", ""]]
    assert "matches 2 files" in load_error(tmp_path, row, {"abc123", "abc456"})
    assert "not a file in the manifest" in load_error(tmp_path, row, {"def456"})


# ---- recall and precision ---------------------------------------------------------------------


def test_perfect_match(manifest):
    stage(manifest, three_rows())
    r = score(manifest, three_gold())
    assert (r.recall(), r.precision(), r.strict_recall()) == (1, 1, 1)
    assert all(r.accuracy(n) == 1 for n in ev.FIELDS)
    assert r.mismatches == [] and (r.missing, r.extra) == (0, 0)


def test_missing_row_lowers_recall_only(manifest):
    stage(manifest, three_rows()[:2])
    r = score(manifest, three_gold())
    assert (r.recall(), r.precision()) == (D(2) / 3, 1)
    assert (r.missing, r.extra) == (1, 0)
    assert [m["kind"] for m in r.mismatches] == ["missing"]


def test_invented_row_lowers_precision_only(manifest):
    stage(manifest, [*three_rows(), mk("9999", "1.00", "GHOST", date(2024, 4, 1))])
    r = score(manifest, three_gold())
    assert (r.recall(), r.precision()) == (1, D(3) / 4)
    assert (r.missing, r.extra) == (0, 1)


def test_wrong_amount_matches_by_fallback_but_fails_amount_accuracy(manifest):
    rows = three_rows()
    rows[1] = mk("1002", "205.50", "BOLT SUPPLY", date(2024, 3, 2))
    stage(manifest, rows)
    r = score(manifest, three_gold())
    assert r.matched == 3 and r.fallback_matched == 1
    assert r.accuracy("amount") == D(2) / 3 and r.accuracy("vendor_name") == 1
    assert r.strict_recall() == D(2) / 3 and r.recall() == 1
    [m] = r.mismatches
    assert (m["kind"], m["field"], m["gold_amount"], m["found_amount"]) == (
        "wrong_field", "amount", D("250.50"), D("205.50"),
    )  # fmt: skip


def test_amount_is_exact_not_close(manifest):
    stage(manifest, [mk("1001", "100.01")])
    r = score(manifest, [gold_row("1001", "100.00")])
    assert r.matched == 1 and r.correct["amount"] == 0


def test_vendor_ignores_case_and_spaces_but_not_spelling(manifest):
    stage(manifest, [mk("1", "1.00", "acme   inc"), mk("2", "2.00", "ACME INC.", date(2024, 3, 2))])
    r = score(manifest, [gold_row("1", "1.00", "ACME INC"),
                         gold_row("2", "2.00", "ACME INC", date(2024, 3, 2))])  # fmt: skip
    assert r.correct["vendor_name"] == 1


def test_strict_recall_needs_all_four_fields(manifest):
    stage(manifest, [mk("1001", "100.00", "ACMEE")])
    r = score(manifest, [gold_row("1001", "100.00", "ACME")])
    assert r.recall() == 1 and r.strict_recall() == 0


def test_date_and_amount_alone_never_pair_two_rows(manifest):
    """Same date and amount, different check and vendor: two unrelated payments."""
    stage(manifest, [mk("2002", "100.00", "ZZZ OTHER LTD")])
    r = score(manifest, [gold_row("1001", "100.00", "ACME")])
    assert r.matched == 0 and (r.missing, r.extra) == (1, 1)


def test_same_date_different_everything_else_is_not_matched(manifest):
    stage(manifest, [mk("9999", "5.00", "ZZZ", date(2024, 3, 1))])
    r = score(manifest, [gold_row("1001", "100.00", "ACME")])
    assert r.matched == 0


def test_fallback_pairs_on_check_number_even_with_a_different_vendor(manifest):
    stage(manifest, [mk("1001", "100.00", "TOTALLY DIFFERENT", date(2024, 3, 9))])
    r = score(manifest, [gold_row("1001", "100.00", "ACME")])
    assert r.matched == 1 and r.fallback_matched == 1


def test_one_to_one_with_duplicate_payments(manifest):
    stage(manifest, [mk(), mk(row_id="dup-2")])
    r = score(manifest, [gold_row(), gold_row()])
    assert (r.matched, r.extra, r.missing) == (2, 0, 0)
    stage(manifest, [mk()], sha="f2")
    r = score(manifest, [gold_row(sha="f2"), gold_row(sha="f2")])
    assert (r.matched, r.missing) == (1, 1)


def test_exact_step_orders_identical_keys_by_vendor(manifest):
    """Two printed lines with the same date, check and amount, found in the other order."""
    stage(manifest, [mk("5", "10.00", "BBB"), mk("5", "10.00", "AAA", row_id="x2")])
    r = score(manifest, [gold_row("5", "10.00", "AAA"), gold_row("5", "10.00", "BBB")])
    assert r.matched == 2 and r.accuracy("vendor_name") == 1 and r.mismatches == []


def test_match_page_exact_pairs_the_right_vendors():
    g = [gold_row("5", "10.00", "AAA"), gold_row("5", "10.00", "BBB")]
    f = [gold_row("5", "10.00", "BBB"), gold_row("5", "10.00", "AAA")]
    assert sorted(ev.match_page(g, f)) == [(0, 1, "exact"), (1, 0, "exact")]


def test_truncated_vendor_is_compared_with_the_start_of_the_gold_name(manifest):
    stage(manifest, [mk("1", "1.00", "AMERICAN FIRE PROTECTIO", flags="vendor_truncated")])
    r = score(manifest, [gold_row("1", "1.00", "AMERICAN FIRE PROTECTION INC")])
    assert r.correct["vendor_name"] == 1 and r.strict_recall() == 1


def test_untruncated_short_vendor_is_still_an_error(manifest):
    stage(manifest, [mk("1", "1.00", "AMERICAN FIRE PROTECTIO")])  # no vendor_truncated flag
    r = score(manifest, [gold_row("1", "1.00", "AMERICAN FIRE PROTECTION INC")])
    assert r.correct["vendor_name"] == 0


def test_truncated_vendor_that_is_wrong_in_the_kept_part_still_fails(manifest):
    stage(manifest, [mk("1", "1.00", "AMERICAN FIRE PROTECTIO", flags="x,vendor_truncated")])
    r = score(manifest, [gold_row("1", "1.00", "AMERICAN FIRM PROTECTION INC")])
    assert r.correct["vendor_name"] == 0


def test_leading_zero_only_check_number_is_wrong_but_tallied(manifest):
    stage(manifest, [mk("123")])
    r = score(manifest, [gold_row("00123")])
    assert r.matched == 1 and r.correct["check_number"] == 0 and r.leading_zero_only == 1
    assert r.mismatches[0]["field"] == "check_number_leading_zero_only"


# ---- which pages and rows count -------------------------------------------------------------


def test_pages_outside_the_gold_set_are_ignored(manifest):
    stage(manifest, [*three_rows(), mk("7", "7.00", "OTHER", page=2)])
    r = score(manifest, three_gold())
    assert r.found_rows == 3 and r.precision() == 1


def test_page_comes_from_row_sources_not_from_the_first_file(manifest):
    """The same payment printed in two files: each file's own page counts."""
    stage(manifest, [mk(page=1)], sha="fa")
    stage(manifest, [mk(page=5)], sha="fb")  # row shared; rows_extracted.page stays 1
    r = score(manifest, [gold_row(page=5, sha="fb")])
    assert r.pages == 1 and r.matched == 1 and r.precision() == 1


def test_links_without_a_page_are_skipped_and_counted(manifest):
    stage(manifest, three_rows())
    manifest.con.execute(
        "UPDATE row_sources SET page = NULL, seq = NULL WHERE row_id IN "
        "(SELECT row_id FROM rows_extracted WHERE check_number = '1003')"
    )
    r = score(manifest, three_gold())
    assert r.legacy_links == 1 and r.matched == 2
    report = ev.run_eval(manifest.con, three_gold(), ["text"], None, None)
    assert any("no page" in n for n in report.notes)


def test_a_duplicate_file_is_scored_through_the_file_it_duplicates(manifest):
    stage(manifest, three_rows(), sha="canon")
    stage(manifest, [], sha="dup", status="duplicate", duplicate_of="canon")
    gold = [ev.Row("dup", 1, date(2024, 3, 1), "1001", "ACME", D("100.00"))]
    r = score(manifest, gold)
    assert r.pages == 1 and r.matched == 1 and r.found_rows == 3 and r.precision() == D(1) / 3
    report = ev.run_eval(manifest.con, gold, ["text"], None, None)
    assert any("duplicate of canon" in n for n in report.notes)


def test_a_skipped_file_is_not_scored(manifest):
    stage(manifest, [], status="skipped")
    r = score(manifest, three_gold())
    assert r.pages == 0 and r.gold_rows == 0 and r.recall() is None
    assert r.scope.skipped == [(SHA, 1)]
    report = ev.run_eval(manifest.con, three_gold(), ["text"], None, None)
    assert any("skipped" in n and "not scored" in n for n in report.notes)


def test_partial_file_page_without_rows_is_unread_not_missed(manifest):
    stage(manifest, [mk(page=1)], status="partial")
    r = score(manifest, [gold_row(page=1), gold_row("7", "7.00", "SCAN", page=2)])
    assert r.pages == 1 and r.scope.unread == [(SHA, 2)]
    assert r.recall() == 1 and r.missing == 0


def test_page_without_rows_in_a_done_file_counts_as_missed(manifest):
    stage(manifest, [mk(page=1)], status="done")
    r = score(manifest, [gold_row(page=1), gold_row("7", "7.00", "X", page=2)])
    assert r.pages == 2 and r.recall() == D(1) / 2


def test_text_gold_pages_of_a_file_never_extracted_are_not_scored(manifest):
    Staging(manifest.con)
    add_file(manifest, SHA, None)
    r = score(manifest, three_gold())
    assert r.pages == 0 and r.scope.not_run == [(SHA, 1)]


def test_ocr_is_scored_only_on_pages_it_read(manifest):
    stage(manifest, [mk(page=1)], method="ocr", ocr_pages=[(1, 300, 2.0)])
    r = score(manifest, [gold_row(page=1), gold_row("7", "7.00", "X", page=2)], "ocr")
    assert r.pages == 1 and r.recall() == 1 and r.scope.not_run == [(SHA, 2)]


def test_llm_scope_is_the_latest_run_of_each_file(manifest):
    calls = [call("r1", 1, minutes=0), call("r1", 2, minutes=0), call("r2", 1, minutes=10)]
    stage(manifest, [mk(page=1)], method="llm", llm_calls=calls)
    r = score(manifest, [gold_row(page=1), gold_row("7", "7.00", "X", page=2)], "llm")
    assert r.pages == 1 and r.scope.not_run == [(SHA, 2)]  # page 2 was only in the older run


# ---- voids ----------------------------------------------------------------------------------


def test_void_gold_rows_define_the_page_but_are_scored_apart(manifest):
    stage(manifest, [mk()], rejects=[reject_void(), reject_void()])
    gold = [
        gold_row(),
        gold_row("2", "5.00", "V1", notes="void"),
        gold_row("3", "6.00", "V2", notes="void"),
    ]
    r = score(manifest, gold)
    assert (r.gold_rows, r.found_rows, r.recall(), r.precision()) == (1, 1, 1, 1)
    assert (r.gold_voids, r.found_voids) == (2, 2)
    row = ev.table_row(r)
    assert (row["gold_voids"], row["found_voids"]) == (2, 2)


def test_a_page_of_only_voids_is_a_scored_page(manifest):
    stage(manifest, [mk(page=2)], rejects=[reject_void(page=1)])
    r = score(manifest, [gold_row("2", "5.00", "V", notes="void", page=1)])
    assert (r.pages, r.gold_rows, r.found_rows) == (1, 0, 0)
    assert (r.gold_voids, r.found_voids) == (1, 1)


# ---- cost -----------------------------------------------------------------------------------


def llm_stage(manifest, calls, rows=None, **kw):
    rows = [mk(page=1), mk("2", "2.00", "B", page=2)] if rows is None else rows
    stage(manifest, rows, method="llm", llm_calls=calls, **kw)


def test_llm_cost_sums_chunks_of_the_latest_run_only(manifest):
    calls = [
        call("old", 1, tin=9000, tout=9000, minutes=0),
        call("new", 1, 1, tin=1_000_000, tout=0, minutes=5),
        call("new", 1, 2, tin=1_000_000, tout=0, minutes=5),
        call("new", 2, 1, tin=0, tout=1_000_000, minutes=5),
    ]
    llm_stage(manifest, calls)
    pages = {(SHA, 1), (SHA, 2)}
    use = ev.llm_use(manifest.con, pages, D(2), D(10))
    assert use.pages == 2 and use.calls == 3
    assert use.dollars == D(2) * 2 + D(10)  # chunks of page 1 summed, old run ignored
    cost = ev.method_cost(manifest.con, "llm", pages, D(2), D(10))
    assert cost[:2] == ("7.00000", "USD per page")


def test_cost_usd_wins_over_tokens_times_price(manifest):
    llm_stage(manifest, [call(page=1, cost="0.5", tin=10**6), call(page=2, cost="0.25", tin=10**6)])
    value, unit, _ = ev.method_cost(manifest.con, "llm", {(SHA, 1), (SHA, 2)}, D(100), D(100))
    assert (value, unit) == ("0.37500", "USD per page")


def test_null_tokens_do_not_crash_and_fall_back_to_latency(manifest):
    llm_stage(manifest, [
        call(page=1, tin=None, tout=None, secs=4.0), call(page=2, tin=None, tout=None, secs=2.0),
    ])  # fmt: skip
    value, unit, tokens = ev.method_cost(manifest.con, "llm", {(SHA, 1), (SHA, 2)}, D(3), D(15))
    assert value == "3.00" and "seconds per page" in unit and tokens == "n/a"


def test_local_model_reports_seconds_and_tokens_not_price_not_set(manifest):
    llm_stage(manifest, [
        call(page=1, tin=1000, tout=100, secs=10.0), call(page=2, tin=3000, tout=300, secs=30.0),
    ])  # fmt: skip
    value, unit, tokens = ev.method_cost(manifest.con, "llm", {(SHA, 1), (SHA, 2)}, None, None)
    assert value == "20.00" and "price not set" not in unit
    assert unit.startswith("seconds per page") and tokens == "2000 in / 200 out"


def test_a_null_cost_call_does_not_give_a_partial_dollar_figure(manifest):
    llm_stage(manifest, [call(page=1, cost="1.0"), call(page=2, tin=None, tout=None, secs=5.0)])
    value, unit, _ = ev.method_cost(manifest.con, "llm", {(SHA, 1), (SHA, 2)}, None, None)
    assert "seconds" in unit and value == "3.50"


def test_provider_and_model_of_the_latest_run_are_reported(manifest):
    calls = [call("r1", 1, model="old-model"), call("r2", 1, model="new-model", minutes=9)]
    llm_stage(manifest, calls, rows=[mk()])
    report = ev.run_eval(manifest.con, [gold_row()], ["llm"], None, None)
    assert report.table[0]["model"] == "ollama/new-model"


def test_total_spend_counts_every_call_errors_and_old_runs(manifest):
    calls = [
        call("r1", 1, cost="1.0", minutes=0),
        call("r2", 1, 1, cost="2.0", minutes=5),
        call("r2", 1, 2, cost="3.0", minutes=5, error="timeout", tin=None, tout=None),
    ]
    llm_stage(manifest, calls, rows=[mk()])
    text = ev.llm_total_spend(manifest.con, {(SHA, 1)}, None, None)
    assert text.startswith("6.00000 USD") and "3 calls (1 with errors)" in text


def test_total_spend_without_prices_shows_calls_and_tokens(manifest):
    llm_stage(manifest, [call(page=1, tin=10, tout=5)], rows=[mk()])
    text = ev.llm_total_spend(manifest.con, {(SHA, 1)}, None, None)
    assert "1 calls" in text and "10 in / 5 out" in text and "no cost" in text


def test_ocr_cost_is_seconds_per_page_and_text_is_about_zero(manifest):
    stage(manifest, [mk()], method="ocr", ocr_pages=[(1, 300, 3.0), (2, 300, 5.0)])
    pages = {(SHA, 1), (SHA, 2)}
    ocr = ev.method_cost(manifest.con, "ocr", pages, None, None)
    assert ocr == ("4.00", "seconds per page", "")
    assert ev.method_cost(manifest.con, "text", pages, None, None)[0] == "~0"
    assert ev.method_cost(manifest.con, "llm", set(), None, None)[0] == "n/a"


# ---- tiered estimate (file-level) -------------------------------------------------------------


def two_file_corpus(manifest, b_status="suspect"):
    """File A passes the gate (text rows right); file B is routed (text wrong, llm right)."""
    stage(manifest, [mk("1", "1.00", "A ONE"), mk("2", "2.00", "A TWO")], sha="fa", pages=6)
    stage(manifest, [mk("3", "3.00", "WRONG")], sha="fb", pages=2, status=b_status)
    llm_rows = [mk("3", "3.00", "B THREE"), mk("4", "4.00", "B FOUR")]
    stage(manifest, llm_rows, method="llm", sha="fb", add=False,
          llm_calls=[call(page=1, cost="0.10")])  # fmt: skip
    return [
        gold_row("1", "1.00", "A ONE", sha="fa"), gold_row("2", "2.00", "A TWO", sha="fa"),
        gold_row("3", "3.00", "B THREE", sha="fb"), gold_row("4", "4.00", "B FOUR", sha="fb"),
    ]  # fmt: skip


def test_tiered_estimate_is_file_level_from_the_gate(manifest):
    gold = two_file_corpus(manifest)
    infos = ev.file_infos(manifest.con)
    assert ev.corpus_routing(infos) == (1, 2, 2, 8)  # routed files, files, routed pages, pages
    tier, info = ev.tiered_estimate(manifest.con, gold, infos, None, None)
    # text rows for A (2 of 2 right), llm rows for B (2 of 2 right); B's wrong text rows unused
    assert (tier.gold_rows, tier.matched, tier.strict, tier.found_rows) == (4, 4, 4, 4)
    assert info["routed_pages"] == 2 and info["pages"] == 8
    assert D(info["cost"]) == D("0.10") * 2 / 8  # routed share of all pages x llm cost per page
    assert info["unit"] == "USD per page, estimate"


def test_tiered_row_in_the_report_and_text_alone_is_worse(manifest):
    gold = two_file_corpus(manifest)
    report = ev.run_eval(manifest.con, gold, ["text", "llm"], None, None)
    by = {r["method"]: r for r in report.table}
    assert by["tiered_estimate"]["recall"] == "100.0%"
    assert by["text"]["strict_recall"] == "50.0%"
    assert any("1 of 2 files" in n and "2 of 8 pages (25.0%)" in n for n in report.notes)
    assert any("Silent errors in files with status done" in n for n in report.notes)


def test_tiered_estimate_without_llm_run_on_routed_pages_says_so(manifest):
    stage(manifest, [mk()], sha="fa", pages=3)
    stage(manifest, [mk("3", "3.00", "B")], sha="fb", pages=1, status="failed")
    gold = [gold_row(sha="fa"), gold_row("3", "3.00", "B", sha="fb")]
    tier, info = ev.tiered_estimate(manifest.con, gold, ev.file_infos(manifest.con), None, None)
    assert info["cost"] == "n/a" and info["llm_scored_pages"] == 0
    assert tier.gold_rows == 1  # only file A can be scored


def test_corpus_routing_ignores_skipped_and_duplicate_files(manifest):
    stage(manifest, [mk()], sha="fa", pages=4)
    stage(manifest, [], sha="fs", pages=10, status="skipped")
    stage(manifest, [], sha="fd", pages=4, status="duplicate", duplicate_of="fa")
    stage(manifest, [], sha="fp", pages=6, status="partial")
    assert ev.corpus_routing(ev.file_infos(manifest.con)) == (1, 2, 6, 10)


# ---- commands -------------------------------------------------------------------------------


def test_eval_command_writes_both_csvs_and_expands_a_prefix(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    m = Manifest(tmp_path / "data" / "state.duckdb")
    stage(m, three_rows()[:2], sha="abcdef0123")
    m.close()
    gold = tmp_path / "gold.csv"
    write_gold(gold, [
        ["a1", "abcdef", 1, "2024-03-01", "1001", "ACME", "100.00", ""],
        ["a1", "abcdef", 1, "2024-03-02", "1002", "BOLT SUPPLY", "250.50", ""],
        ["a1", "abcdef", 1, "2024-03-03", "1003", "CITY WATER", "75.00", ""],
    ])  # fmt: skip
    result = CliRunner().invoke(app, ["eval", "--method", "text", "--gold", str(gold)])
    assert result.exit_code == 0, result.output
    assert "66.7%" in result.output and "Tiered estimate" in result.output
    [table] = (tmp_path / "data" / "eval").glob("eval_*.csv")
    [miss] = (tmp_path / "data" / "eval").glob("mismatches_*.csv")
    assert "tiered_estimate" in table.read_text() and "missing" in miss.read_text()


def test_eval_command_refuses_an_empty_gold_file_and_unverified_rows(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Manifest(tmp_path / "data" / "state.duckdb").close()
    gold = tmp_path / "gold.csv"
    write_gold(gold, [])
    assert CliRunner().invoke(app, ["eval", "--gold", str(gold)]).exit_code == 2
    m = Manifest(tmp_path / "data" / "state.duckdb")
    add_file(m, "abc")
    m.close()
    write_gold(gold, [["a1", "abc", 1, "2024-03-01", "1", "ACME", "1.00", "UNVERIFIED"]])
    result = CliRunner().invoke(app, ["eval", "--gold", str(gold)])
    assert result.exit_code != 0 and "UNVERIFIED" in result.output


# ---- gold draft and check ---------------------------------------------------------------------

POTTER_SHA = "b0" * 32
needs_pdftotext = pytest.mark.skipif(
    shutil.which("pdftotext") is None, reason="pdftotext (poppler) not installed"
)


def potter_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    raw = tmp_path / "data" / "raw" / "potter_tx"
    raw.mkdir(parents=True)
    shutil.copy(REAL / "potter_p3.pdf", raw / f"{POTTER_SHA}.pdf")
    m = Manifest(tmp_path / "data" / "state.duckdb")
    m.add(
        url="http://x/p.pdf", agency_id="potter_tx", sha256=POTTER_SHA, content_type="pdf",
        size_bytes=1, etag=None, last_modified=None, raw_path=raw / f"{POTTER_SHA}.pdf",
    )  # fmt: skip
    return m


@needs_pdftotext
def test_gold_draft_command_writes_unverified_rows_from_the_real_page(tmp_path, monkeypatch):
    potter_env(tmp_path, monkeypatch).close()
    result = CliRunner().invoke(app, ["gold", "draft", "--file", "b0b0b0", "--page", "1"])
    assert result.exit_code == 0, result.output
    out = tmp_path / "data" / "gold" / "draft_b0b0b0b0_p1.csv"
    rows = list(csv.DictReader(out.open()))
    assert list(rows[0]) == list(ev.GOLD_COLUMNS)
    assert len(rows) == 27 and all(r["notes"].startswith("UNVERIFIED") for r in rows)
    assert {r["source_sha256"] for r in rows} == {POTTER_SHA} and {r["page"] for r in rows} == {"1"}
    first = rows[0]
    assert (first["agency_id"], first["payment_date"], first["check_number"],
            first["vendor_name"], first["amount"]) == (
        "potter_tx", "2020-09-10", "192282", "RANDALL COUNTY", "90.00",
    )  # fmt: skip
    assert sum(D(r["amount"]) for r in rows if r["check_number"] == "192287") == D("265.93")
    assert "27 lines drafted (0 unparsed)" in result.output and "UNVERIFIED" in result.output
    verdict = CliRunner().invoke(app, ["eval", "--gold", str(out)])  # refused until verified
    assert verdict.exit_code != 0 and "UNVERIFIED" in verdict.output


def test_gold_draft_unknown_or_ambiguous_file_is_an_error(tmp_path, monkeypatch):
    m = potter_env(tmp_path, monkeypatch)
    add_file(m, "b0" + "1" * 62, agency="potter_tx")
    m.close()
    assert CliRunner().invoke(app, ["gold", "draft", "--file", "zz", "--page", "1"]).exit_code != 0
    bad = CliRunner().invoke(app, ["gold", "draft", "--file", "b0", "--page", "1"])
    assert bad.exit_code != 0 and "2 files" in bad.output


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("  192300  9/15/2020  SOME VENDOR   12.50  X",
         ("2020-09-15", "192300", "SOME VENDOR", "12.50")),
        ("AAA CO   07 2026 010-1 STUFF   04/21/2026 163456V   1,059.00",
         ("2026-04-21", "163456", "AAA CO", "1059.00")),
        ("SOME VENDOR   04/21/2026 163456    11.69-",
         ("2026-04-21", "163456", "SOME VENDOR", "-11.69")),
    ],
)  # fmt: skip
def test_draft_line_picks_date_check_vendor_and_amount(line, expected):
    d = goldmod.draft_line(line)
    assert (d["payment_date"], d["check_number"], d["vendor_name"], d["amount"]) == expected
    assert d["notes"].startswith("UNVERIFIED")


def test_draft_line_void_and_unparsed_lines():
    assert goldmod.draft_line("X CO  04/21/2026 163456V   5.00")["notes"] == "UNVERIFIED void"
    odd = goldmod.draft_line("  192300  9/15/2020  SOME VENDOR  no amount here")
    assert odd["payment_date"] == "" and odd["amount"] == ""
    assert odd["notes"] == "UNVERIFIED unparsed:192300  9/15/2020  SOME VENDOR  no amount here"
    assert goldmod.draft_line("  Total - Wire / Check # 192287 (5 detail records)  265.93") is None
    assert goldmod.draft_line("Wire/Check #   Date   Vendor    Page 2 of 27") is None
    assert goldmod.draft_line("   ") is None


def verified_potter_gold(tmp_path, monkeypatch):
    m = potter_env(tmp_path, monkeypatch)
    pdf = goldmod.resolve_file(m.con, "b0b0", tmp_path / "data" / "raw")
    rows, totals = goldmod.draft_page(pdf, 1)
    assert totals == 15
    gold = [
        ev.Row(r["source_sha256"], 1, date.fromisoformat(r["payment_date"]), r["check_number"],
               r["vendor_name"], D(r["amount"]))
        for r in rows
    ]  # fmt: skip
    return m, gold


@needs_pdftotext
def test_gold_check_compares_each_check_with_its_printed_total(tmp_path, monkeypatch):
    m, gold = verified_potter_gold(tmp_path, monkeypatch)
    lines, bad = goldmod.check_gold(m.con, gold, tmp_path / "data" / "raw")
    assert bad == 0
    assert lines[0].startswith("b0b0b0b0 p1: 27 rows, sum 34,199.62; check totals: 14 of 15 agree")
    assert any("check 192282: 1 of 2 records on this page (spans pages" in ln for ln in lines)
    # change one amount of check 192287: its printed total no longer agrees
    i = next(i for i, g in enumerate(gold) if g.check_number == "192287")
    g = gold[i]
    gold[i] = ev.Row(g.sha, 1, g.payment_date, "192287", g.vendor_name, D("113.00"))
    lines, bad = goldmod.check_gold(m.con, gold, tmp_path / "data" / "raw")
    assert bad == 1 and any("check 192287: gold sum 264.96 != printed 265.93" in ln for ln in lines)
    m.close()


@needs_pdftotext
def test_gold_check_command_reports_pages_and_exit_code(tmp_path, monkeypatch):
    potter_env(tmp_path, monkeypatch).close()
    gold = tmp_path / "gold.csv"
    write_gold(gold, [
        ["potter_tx", "b0b0b0", 1, "2020-09-10", "192283", "RANDALL COUNTY CLERK", "32.00", ""],
        ["potter_tx", "b0b0b0", 1, "2020-09-10", "192284", "RANDALL COUNTY CONSTABLE", "99.00", ""],
    ])  # fmt: skip
    result = CliRunner().invoke(app, ["gold", "check", "--gold", str(gold)])
    assert result.exit_code == 1
    assert "p1: 2 rows, sum 131.00" in result.output
    assert "check 192284: gold sum 99.00 != printed 90.00" in result.output
    assert "NO gold rows" in result.output  # the other printed checks have no gold rows
    unverified = ["potter_tx", "b0b0b0", 1, "2020-09-10", "192283", "X", "32.00", "UNVERIFIED"]
    write_gold(gold, [unverified])
    assert CliRunner().invoke(app, ["gold", "check", "--gold", str(gold)]).exit_code != 0


def no_pdftotext(monkeypatch):
    real = shutil.which
    monkeypatch.setattr(
        goldmod.shutil, "which", lambda name, *a, **k: None if name == "pdftotext" else real(name)
    )


def test_gold_check_without_pdftotext_warns_and_exits_2(tmp_path, monkeypatch):
    potter_env(tmp_path, monkeypatch).close()
    gold = tmp_path / "gold.csv"
    write_gold(gold, [
        ["potter_tx", "b0b0b0", 1, "2020-09-10", "192283", "RANDALL COUNTY CLERK", "32.00", ""],
    ])  # fmt: skip
    no_pdftotext(monkeypatch)
    result = CliRunner().invoke(app, ["gold", "check", "--gold", str(gold)])
    assert result.exit_code == 2
    assert "p1: 1 rows, sum 32.00" in result.output
    assert "SKIPPED" in result.output and "poppler" in result.output


def test_gold_check_no_totals_passes_without_pdftotext(tmp_path, monkeypatch):
    potter_env(tmp_path, monkeypatch).close()
    gold = tmp_path / "gold.csv"
    write_gold(gold, [
        ["potter_tx", "b0b0b0", 1, "2020-09-10", "192283", "RANDALL COUNTY CLERK", "32.00", ""],
    ])  # fmt: skip
    no_pdftotext(monkeypatch)
    result = CliRunner().invoke(app, ["gold", "check", "--gold", str(gold), "--no-totals"])
    assert result.exit_code == 0, result.output
    assert "SKIPPED" not in result.output and "check totals:" not in result.output


def test_gold_draft_without_pdftotext_gives_the_install_hint(tmp_path, monkeypatch):
    potter_env(tmp_path, monkeypatch).close()
    no_pdftotext(monkeypatch)
    result = CliRunner().invoke(app, ["gold", "draft", "--file", "b0b0b0", "--page", "1"])
    assert result.exit_code != 0
    assert "brew install poppler" in str(result.output) + str(result.exception)
    assert "poppler-utils" in str(result.output) + str(result.exception)


# ---- circularity ------------------------------------------------------------------------------


def test_gold_helpers_do_not_import_the_extractor():
    root = Path(ev.__file__).parent
    for name in ("evaluate.py", "gold.py"):
        tree = ast.parse((root / name).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("crp.extract"), (name, mod)
                assert not (mod == "crp" and "extract" in {a.name for a in node.names}), name
            elif isinstance(node, ast.Import):
                assert not any(a.name.startswith("crp.extract") for a in node.names), name


def test_importing_the_gold_modules_does_not_load_the_text_extractor():
    code = (
        "import sys, crp.evaluate, crp.gold\n"
        "bad = [m for m in ('crp.extract.text_pdf', 'crp.extract.layouts') if m in sys.modules]\n"
        "assert not bad, bad\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
