from datetime import date
from decimal import Decimal

from crp.finalize import choose_method, finalize
from crp.models import ExtractedRow
from crp.staging import Staging
from crp.validate import validate_all

D = Decimal


def stage(manifest, sha, method, vendors, total):
    """One row per vendor, 10.00 each, check numbers 1.. so ids are distinct."""
    rows = [
        ExtractedRow(
            agency_id="a1", source_sha256=sha, page=1, payment_date=date(2024, 3, 1),
            check_number=str(100 + i), vendor_name=v, amount=D("10.00"), extract_method=method,
        )
        for i, v in enumerate(vendors)
    ]  # fmt: skip
    Staging(manifest.con).replace_file(
        sha, method, rows, [], pages=1, scanned_pages=0, printed_total=D(total) if total else None,
        pages_extracted=1,
    )  # fmt: skip


def final_rows(manifest, sha):
    return manifest.con.execute(
        "SELECT vendor_name_raw, chosen_method, final_status FROM rows_final "
        "WHERE source_sha256 = ? ORDER BY check_number",
        [sha],
    ).fetchall()


def run(manifest):
    validate_all(manifest.con)
    return finalize(manifest.con)


# ---- the rule on its own ----------------------------------------------------------------------


def test_choose_prefers_a_passed_method_in_text_ocr_llm_order():
    counts = {"text": 3, "ocr": 3, "llm": 3}
    assert choose_method(counts, {"text": True, "ocr": True}) == ("text", "verified")
    assert choose_method(counts, {"text": False, "ocr": True, "llm": True}) == ("ocr", "verified")
    assert choose_method(counts, {"llm": True}) == ("llm", "verified")


def test_choose_passed_beats_order():
    assert choose_method({"text": 3, "llm": 3}, {"text": False, "llm": True}) == ("llm", "verified")


def test_choose_none_passed_takes_first_with_rows_as_unverified():
    assert choose_method({"text": 2, "llm": 5}, {}) == ("text", "unverified")
    assert choose_method({"text": 0, "ocr": 2, "llm": 5}, {}) == ("ocr", "unverified")
    assert choose_method({"llm": 5}, {"llm": False}) == ("llm", "unverified")


def test_choose_ignores_a_method_that_passed_with_no_rows():
    assert choose_method({"text": 0, "ocr": 2}, {"text": True}) == ("ocr", "unverified")


def test_choose_nothing_found():
    assert choose_method({}, {}) is None
    assert choose_method({"text": 0}, {"text": True}) is None


# ---- on the tables ----------------------------------------------------------------------------


def test_text_that_matches_the_total_wins(manifest):
    stage(manifest, "f1", "text", ["ACME LLC", "B"], "20.00")
    stage(manifest, "f1", "llm", ["ACME LLC", "B"], "20.00")
    s = run(manifest)
    assert final_rows(manifest, "f1") == [("ACME LLC", "text", "verified")] + [
        ("B", "text", "verified")
    ]
    assert s["verified"] == 1 and s["rows"] == 2


def test_llm_wins_when_text_misses_the_total(manifest):
    stage(manifest, "f1", "text", ["ACME", "B"], "30.00")  # one row short
    stage(manifest, "f1", "llm", ["ACME", "B", "C"], "30.00")
    run(manifest)
    assert {m for _, m, _ in final_rows(manifest, "f1")} == {"llm"}
    assert len(final_rows(manifest, "f1")) == 3


def test_nothing_passes_so_text_is_unverified(manifest):
    stage(manifest, "f1", "text", ["A", "B"], "99.00")
    stage(manifest, "f1", "llm", ["A", "B", "C"], "99.00")
    s = run(manifest)
    assert {(m, st) for _, m, st in final_rows(manifest, "f1")} == {("text", "unverified")}
    assert s["unverified"] == 1


def test_no_printed_total_means_unverified(manifest):
    stage(manifest, "f1", "text", ["A"], None)
    run(manifest)
    assert final_rows(manifest, "f1") == [("A", "text", "unverified")]


def test_each_file_chooses_for_itself(manifest):
    stage(manifest, "f1", "text", ["A", "B"], "20.00")
    stage(manifest, "f2", "text", ["A"], "50.00")
    stage(manifest, "f2", "ocr", ["A", "B", "C", "D", "E"], "50.00")
    s = run(manifest)
    assert {m for _, m, _ in final_rows(manifest, "f1")} == {"text"}
    assert {m for _, m, _ in final_rows(manifest, "f2")} == {"ocr"}
    assert (s["verified"], s["unverified"]) == (2, 0)


def test_a_file_with_no_rows_in_any_method_adds_nothing(manifest):
    stage(manifest, "f1", "text", [], "0.00")
    s = run(manifest)
    assert s["rows"] == 0 and s["verified"] == 0 and s["unverified"] == 0


def test_raw_vendor_is_kept_and_norm_is_added(manifest):
    stage(manifest, "f1", "text", ["Acme Paving, L.L.C."], "10.00")
    run(manifest)
    assert manifest.con.execute(
        "SELECT vendor_name_raw, vendor_name_norm FROM rows_final"
    ).fetchall() == [("Acme Paving, L.L.C.", "ACME PAVING")]


def test_finalize_twice_is_the_same(manifest):
    stage(manifest, "f1", "text", ["A", "B"], "20.00")
    stage(manifest, "f2", "text", ["C"], "99.00")
    first = run(manifest)
    snap = manifest.con.execute("SELECT * FROM rows_final ORDER BY ALL").fetchall()
    assert run(manifest) == first
    assert manifest.con.execute("SELECT * FROM rows_final ORDER BY ALL").fetchall() == snap


def test_rerun_picks_up_a_changed_choice(manifest):
    stage(manifest, "f1", "text", ["A"], "20.00")  # one row short
    run(manifest)
    assert final_rows(manifest, "f1")[0][2] == "unverified"
    stage(manifest, "f1", "text", ["A", "B"], "20.00")  # extraction was fixed and re-run
    run(manifest)
    assert [r[2] for r in final_rows(manifest, "f1")] == ["verified", "verified"]
