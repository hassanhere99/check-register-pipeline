from datetime import date
from decimal import Decimal
from pathlib import Path

from crp.finalize import choose_method, finalize
from crp.models import ExtractedRow
from crp.payee_kinds import Rule
from crp.staging import Staging

D = Decimal
COLUMN = {"text": "extract_status", "ocr": "ocr_status", "llm": "llm_status"}


def add_file(manifest, sha, agency="a1"):
    manifest.add(
        url=f"https://x/{sha}.pdf", agency_id=agency, sha256=sha, content_type="application/pdf",
        size_bytes=1, etag=None, last_modified=None, raw_path=Path(f"{sha}.pdf"),
    )  # fmt: skip


def stage(manifest, sha, method, checks, status="done", total="x", agency="a1", vendor="V",
          flags=""):  # fmt: skip
    """Stage one file's rows for one method and give the method a gate status.

    checks: check numbers, one 10.00 payment each. Two files that share a check number share
    that payment (same row_id). total: printed total, None for a register that prints none.
    """
    if not manifest.con.execute("SELECT 1 FROM files WHERE sha256 = ?", [sha]).fetchone():
        add_file(manifest, sha, agency)
    rows = [
        ExtractedRow(
            agency_id=agency, source_sha256=sha, page=1, payment_date=date(2024, 3, 1),
            check_number=str(c), vendor_name=vendor, amount=D("10.00"), extract_method=method,
            flags=flags,
        )
        for c in checks
    ]  # fmt: skip
    Staging(manifest.con).replace_file(
        sha, method, rows, [], pages=1, scanned_pages=0,
        printed_total=None if total is None else D("10.00") * len(checks), pages_extracted=1,
    )  # fmt: skip
    if status:
        manifest.set_status(f"https://x/{sha}.pdf", sha, COLUMN[method], status)


def final(manifest):
    return manifest.con.execute(
        "SELECT check_number, extract_method, final_status, n_sources FROM rows_final "
        "ORDER BY check_number"
    ).fetchall()


# ---- the rule on its own ----------------------------------------------------------------------


def test_choose_first_done_in_text_ocr_llm_order():
    assert choose_method({"text": "done", "ocr": "done", "llm": "done"}) == "text"
    assert choose_method({"text": "suspect", "ocr": "done", "llm": "done"}) == "ocr"
    assert choose_method({"text": "failed", "llm": "done"}) == "llm"


def test_choose_done_beats_suspect_beats_partial_then_order():
    assert choose_method({"text": "partial", "ocr": "suspect"}) == "ocr"
    assert choose_method({"text": "partial", "ocr": "partial", "llm": "suspect"}) == "llm"
    assert choose_method({"text": "suspect", "ocr": "suspect"}) == "text"
    assert choose_method({"text": "partial"}) == "text"


def test_choose_nothing_usable():
    assert choose_method({}) is None
    for status in ("failed", "skipped", "duplicate", None):
        assert choose_method({"text": status, "ocr": status, "llm": status}) is None


# ---- on the tables ----------------------------------------------------------------------------


def test_done_text_with_a_printed_total_is_verified(manifest):
    stage(manifest, "f1", "text", [1, 2])
    s = finalize(manifest.con)
    assert final(manifest) == [("1", "text", "verified", 1), ("2", "text", "verified", 1)]
    assert s["rows"] == 2 and s["files"] == {"text": 1, "ocr": 0, "llm": 0}


def test_done_without_a_printed_total_is_unverified(manifest):
    stage(manifest, "f1", "text", [1], total=None)
    finalize(manifest.con)
    assert final(manifest) == [("1", "text", "unverified", 1)]


def test_suspect_and_partial_files_are_unverified_but_kept(manifest):
    stage(manifest, "f1", "text", [1], status="suspect")
    stage(manifest, "f2", "text", [2], status="partial")
    finalize(manifest.con)
    assert [(c, st) for c, _, st, _ in final(manifest)] == [
        ("1", "unverified"),
        ("2", "unverified"),
    ]


def test_skipped_duplicate_and_failed_files_add_nothing(manifest):
    for i, status in enumerate(("skipped", "duplicate", "failed"), start=1):
        stage(manifest, f"f{i}", "text", [i], status=status)
    s = finalize(manifest.con)
    assert final(manifest) == [] and s["unused_files"] == 3


def test_a_file_without_a_status_adds_nothing(manifest):
    stage(manifest, "f1", "text", [1], status=None)
    assert finalize(manifest.con)["rows"] == 0


def test_method_choice_text_then_ocr_then_llm(manifest):
    stage(manifest, "f1", "text", [1, 2])
    stage(manifest, "f1", "ocr", [1, 2, 3])
    stage(manifest, "f2", "text", [11], status="suspect")
    stage(manifest, "f2", "ocr", [11, 12])
    stage(manifest, "f3", "text", [21], status="failed")
    stage(manifest, "f3", "ocr", [21], status="failed")
    stage(manifest, "f3", "llm", [21, 22, 23])
    stage(manifest, "f4", "text", [31], status="suspect")
    stage(manifest, "f4", "llm", [31, 32], status="partial")
    s = finalize(manifest.con)
    by = {c: m for c, m, _, _ in final(manifest)}
    assert {by[c] for c in ("1", "2")} == {"text"} and "3" not in by
    assert {by[c] for c in ("11", "12")} == {"ocr"}
    assert {by[c] for c in ("21", "22", "23")} == {"llm"}
    assert {by[c] for c in ("31",)} == {"text"} and "32" not in by
    assert s["files"] == {"text": 2, "ocr": 1, "llm": 1}


def test_a_payment_in_two_files_is_one_row(manifest):
    # Year-to-date registers repeat old payments: checks 2 and 3 are in both files.
    stage(manifest, "f1", "text", [1, 2, 3])
    stage(manifest, "f2", "text", [2, 3, 4])
    s = finalize(manifest.con)
    assert [(c, n) for c, _, _, n in final(manifest)] == [("1", 1), ("2", 2), ("3", 2), ("4", 1)]
    assert s["rows"] == 4 and s["multi_source"] == 2
    first = manifest.con.execute(
        "SELECT first_source_sha256 FROM rows_final WHERE check_number = '2'"
    ).fetchone()
    assert first == ("f1",)


def test_a_shared_row_gets_the_best_status_of_its_files(manifest):
    stage(manifest, "f1", "text", [1, 2], total=None)  # unverified
    stage(manifest, "f2", "text", [2, 3])  # verified
    finalize(manifest.con)
    assert [(c, st) for c, _, st, _ in final(manifest)] == [
        ("1", "unverified"), ("2", "verified"), ("3", "verified"),
    ]  # fmt: skip


def test_rows_of_unchosen_methods_and_files_do_not_leak_in(manifest):
    stage(manifest, "f1", "text", [1])
    stage(manifest, "f1", "llm", [1, 9])  # text is done, so llm adds nothing
    stage(manifest, "f2", "text", [2], status="skipped")
    finalize(manifest.con)
    assert [c for c, *_ in final(manifest)] == ["1"]


def test_raw_vendor_is_kept_and_norm_is_added(manifest):
    stage(manifest, "f1", "text", [1], vendor="Acme Paving, L.L.C.")
    finalize(manifest.con)
    assert manifest.con.execute(
        "SELECT vendor_name_raw, vendor_name_norm FROM rows_final"
    ).fetchall() == [("Acme Paving, L.L.C.", "ACME PAVING")]


def test_a_cut_vendor_is_not_stripped_or_expanded(manifest):
    stage(
        manifest, "f1", "text", [10001], vendor="TEXAS ASSOCIATION OF CO", flags="vendor_truncated"
    )
    finalize(manifest.con)
    assert manifest.con.execute("SELECT vendor_name_norm, flags FROM rows_final").fetchone() == (
        "TEXAS ASSOCIATION OF CO", "vendor_truncated",
    )  # fmt: skip


def flags_by_check(manifest):
    return dict(
        manifest.con.execute("SELECT check_number, flags FROM rows_final ORDER BY 1").fetchall()
    )


def test_failed_row_checks_are_added_to_flags_and_the_rows_stay(manifest):
    stage(manifest, "f1", "text", [10001, 10002], vendor="ACME", flags="")
    stage(manifest, "f2", "text", [10003], vendor="12345", flags="fiduciary_star")
    manifest.con.execute("UPDATE rows_extracted SET payment_date = DATE '2999-01-01' "
                         "WHERE check_number = '10002'")
    manifest.con.execute("UPDATE rows_extracted SET check_number = 'x/9' "
                         "WHERE check_number = '10003'")
    s = finalize(manifest.con)
    assert s["rows"] == 3
    assert flags_by_check(manifest) == {
        "10001": "",
        "10002": "date_plausible",
        "x/9": "fiduciary_star,check_number_pattern,vendor_present",
    }


def test_a_zero_amount_row_is_flagged_and_kept(manifest):
    stage(manifest, "f1", "text", [10001])
    manifest.con.execute("UPDATE rows_extracted SET amount = 0")
    finalize(manifest.con)
    assert flags_by_check(manifest) == {"10001": "amount_nonzero"}


def test_a_negative_amount_is_not_a_failed_check(manifest):
    stage(manifest, "f1", "text", [10001])
    manifest.con.execute("UPDATE rows_extracted SET amount = -10")
    finalize(manifest.con)
    assert flags_by_check(manifest) == {"10001": ""}


def test_check_flags_do_not_pile_up_on_a_second_run(manifest):
    stage(manifest, "f1", "text", [10001])
    manifest.con.execute("UPDATE rows_extracted SET amount = 0")
    finalize(manifest.con)
    finalize(manifest.con)
    assert flags_by_check(manifest) == {"10001": "amount_nonzero"}
    assert manifest.con.execute("SELECT flags FROM rows_extracted").fetchone() == ("",)


def test_a_void_marked_vendor_and_its_plain_name_are_one_vendor(manifest):
    from crp.match import match_vendors

    stage(manifest, "f1", "text", [10001], vendor="BETA ELECTRIC")
    stage(manifest, "f2", "text", [10002], vendor="BETA ELECTRIC VOID")
    finalize(manifest.con)
    match_vendors(manifest.con, 92, 80, "agency")
    assert manifest.con.execute("SELECT count(*) FROM vendors").fetchone() == (1,)
    raw = manifest.con.execute("SELECT vendor_name_raw FROM rows_final ORDER BY 1").fetchall()
    assert raw == [("BETA ELECTRIC",), ("BETA ELECTRIC VOID",)]  # the raw name is kept


def test_payee_kind_comes_from_the_rules_and_rows_stay(manifest):
    stage(manifest, "f1", "text", [1, 2, 3], vendor="SALARY- JUDGE")
    stage(manifest, "f2", "text", [7], vendor="ACME")
    rules = [Rule("a1", "prefix", "SALARY ", "payroll")]
    s = finalize(manifest.con, rules)
    assert s["groups"] == [
        ("a1", "verified", "payroll", 3, D("30.00")),
        ("a1", "verified", "vendor", 1, D("10.00")),
    ]  # fmt: skip


def test_finalize_twice_is_the_same(manifest):
    stage(manifest, "f1", "text", [1, 2])
    stage(manifest, "f2", "text", [2, 3], status="suspect")
    first = finalize(manifest.con)
    snap = manifest.con.execute("SELECT * FROM rows_final ORDER BY ALL").fetchall()
    assert finalize(manifest.con) == first
    assert manifest.con.execute("SELECT * FROM rows_final ORDER BY ALL").fetchall() == snap


def test_rerun_picks_up_a_changed_status(manifest):
    stage(manifest, "f1", "text", [1], status="suspect")
    finalize(manifest.con)
    assert final(manifest)[0][2] == "unverified"
    manifest.set_status("https://x/f1.pdf", "f1", "extract_status", "done")
    finalize(manifest.con)
    assert final(manifest)[0][2] == "verified"


def test_finalize_empties_the_vendor_tables(manifest):
    stage(manifest, "f1", "text", [1])
    finalize(manifest.con)
    manifest.con.execute(
        "INSERT INTO vendors VALUES ('v', 'a1', 'X', 1, 1, 1.00, 'vendor')"
    )  # as if match had run
    finalize(manifest.con)
    assert manifest.con.execute("SELECT count(*) FROM vendors").fetchone() == (0,)


def test_a_failure_leaves_the_old_table(manifest):
    stage(manifest, "f1", "text", [1])
    finalize(manifest.con)
    try:
        finalize(manifest.con, rules=[Rule("a1", "regex", "(", "payroll")])
    except Exception:  # noqa: BLE001
        pass
    assert manifest.con.execute("SELECT count(*) FROM rows_final").fetchone() == (1,)
