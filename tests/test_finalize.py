from datetime import date
from decimal import Decimal

from crp.finalize import finalize, pick_pages
from crp.models import ExtractedRow
from crp.staging import Staging
from crp.validate import Rules, validate_all

D = Decimal


def stage(manifest, sha, method, vendors, total, *, page=1, pages=1, start=0, read=None):
    """One row per vendor on one page, 10.00 each, check numbers 100+start.. so ids are distinct.

    read lists the pages the method read (default: just `page`).
    """
    rows = [
        ExtractedRow(
            agency_id="a1", source_sha256=sha, page=page, payment_date=date(2024, 3, 1),
            check_number=str(100 + start + i), vendor_name=v, amount=D("10.00"),
            extract_method=method,
        )
        for i, v in enumerate(vendors)
    ]  # fmt: skip
    Staging(manifest.con).replace_file(
        sha, method, rows, [], pages=pages, scanned_pages=0,
        printed_total=D(total) if total else None,
        pages_extracted=len(read) if read is not None else 1,
        pages_read=[page] if read is None else read,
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


def test_pick_pages_takes_the_first_method_that_read_each_page():
    read = {"text": {1, 3}, "ocr": {2, 3}, "llm": {1, 2, 3, 4}}
    assert pick_pages(read, 4) == ({1: "text", 2: "ocr", 3: "text", 4: "llm"}, [])


def test_pick_pages_reports_pages_nobody_read():
    chosen, missing = pick_pages({"text": {1}, "ocr": {3}}, 4)
    assert chosen == {1: "text", 3: "ocr"} and missing == [2, 4]


def test_pick_pages_with_no_methods():
    assert pick_pages({}, 2) == ({}, [1, 2])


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


# ---- a file read by more than one method, page by page -----------------------------------------


def mixed_file(manifest, sha="m1", total="30.00"):
    """3 pages. Text read pages 1 and 2 (skipped the scan, page 3). OCR read only page 3."""
    stage(manifest, sha, "text", ["A", "B"], total, page=1, pages=3, read=[1, 2])
    stage(manifest, sha, "ocr", ["C"], total, page=3, pages=3, start=10, read=[3])


def test_text_page_and_scanned_page_are_both_kept_and_verified(manifest):
    mixed_file(manifest)
    s = run(manifest)
    assert final_rows(manifest, "m1") == [
        ("A", "text", "verified"), ("B", "text", "verified"), ("C", "ocr", "verified"),
    ]  # fmt: skip
    assert (s["verified"], s["unverified"], s["rows"], s["missing"]) == (1, 0, 3, {})


def test_mixed_file_is_unverified_when_the_combined_sum_is_off(manifest):
    mixed_file(manifest, total="40.00")
    s = run(manifest)
    assert [r[2] for r in final_rows(manifest, "m1")] == ["unverified"] * 3
    assert (s["verified"], s["unverified"], s["rows"]) == (0, 1, 3)


def test_total_found_only_by_ocr_is_used_for_the_combined_rows(manifest):
    stage(manifest, "m1", "text", ["A", "B"], None, page=1, pages=2, read=[1])
    stage(manifest, "m1", "ocr", ["C"], "30.00", page=2, pages=2, start=10, read=[2])
    run(manifest)
    assert {r[2] for r in final_rows(manifest, "m1")} == {"verified"}


def test_a_page_nobody_read_is_unverified_and_reported(manifest):
    stage(manifest, "g1", "text", ["A", "B"], "20.00", page=1, pages=3, read=[1, 3])
    s = run(manifest)  # rows sum to the total, but page 2 was never read
    assert [r[2] for r in final_rows(manifest, "g1")] == ["unverified"] * 2
    assert s["missing"] == {"g1": [2]} and s["unverified"] == 1


def test_a_page_with_rows_counts_as_read_even_if_not_listed(manifest):
    stage(manifest, "g1", "text", ["A"], "10.00", page=1, pages=1, read=[])
    s = run(manifest)
    assert s["verified"] == 1 and s["missing"] == {}


def test_same_payment_on_a_text_page_and_a_scanned_page_gets_two_ids(manifest):
    # Each method counts repeats on its own, so both rows start with the same plain id.
    stage(manifest, "m1", "text", ["A"], "20.00", page=1, pages=2, read=[1])
    stage(manifest, "m1", "ocr", ["A"], "20.00", page=2, pages=2, read=[2])
    run(manifest)
    ids = manifest.con.execute("SELECT row_id FROM rows_final").fetchall()
    assert len(ids) == 2 and len(set(ids)) == 2


def test_mixed_file_twice_is_the_same(manifest):
    mixed_file(manifest)
    first = run(manifest)
    snap = manifest.con.execute("SELECT * FROM rows_final ORDER BY ALL").fetchall()
    assert run(manifest) == first
    assert manifest.con.execute("SELECT * FROM rows_final ORDER BY ALL").fetchall() == snap


def test_a_full_text_file_that_matches_is_text_only_as_before(manifest):
    stage(manifest, "f1", "text", ["A", "B"], "20.00")
    stage(manifest, "f1", "llm", ["A", "B"], "20.00")
    run(manifest)
    assert {m for _, m, _ in final_rows(manifest, "f1")} == {"text"}


def test_chosen_method_is_per_row(manifest):
    mixed_file(manifest)
    run(manifest)
    assert manifest.con.execute(
        "SELECT chosen_method, count(*) FROM rows_final GROUP BY ALL ORDER BY ALL"
    ).fetchall() == [("ocr", 1), ("text", 2)]


# ---- row flags ----------------------------------------------------------------------------------


def stage_rows(manifest, sha, specs, total=None):
    """specs: (check_number, payment_date, amount, vendor)."""
    rows = [
        ExtractedRow(
            agency_id="a1", source_sha256=sha, page=1, payment_date=d, check_number=c,
            vendor_name=v, amount=D(a), extract_method="text",
        )
        for c, d, a, v in specs
    ]  # fmt: skip
    Staging(manifest.con).replace_file(
        sha, "text", rows, [], pages=1, scanned_pages=0, printed_total=total, pages_extracted=1
    )


def flags(manifest):
    return dict(
        manifest.con.execute("SELECT check_number, validation_flags FROM rows_final").fetchall()
    )


def test_future_date_and_zero_amount_are_flagged_but_kept(manifest):
    stage_rows(
        manifest,
        "f1",
        [
            ("101", date(2024, 3, 1), "10.00", "ACME"),
            ("102", date(2999, 1, 1), "10.00", "BETA"),
            ("103", date(2024, 3, 1), "0.00", "GAMMA"),
            ("104", date(2999, 1, 1), "0.00", "DELTA"),
        ],
    )
    s = run(manifest)
    assert s["rows"] == 4
    assert flags(manifest) == {
        "101": "",
        "102": "date_plausible",
        "103": "amount_nonzero",
        "104": "amount_nonzero,date_plausible",
    }


def test_a_zero_amount_void_is_not_flagged(manifest):
    stage_rows(manifest, "f1", [("101", date(2024, 3, 1), "0.00", "ACME VOID")])
    run(manifest)
    assert flags(manifest) == {"101": ""}


def test_the_flags_follow_the_rules_given_to_finalize(manifest):
    stage_rows(manifest, "f1", [("101", date(2024, 3, 1), "10.00", "ACME")])
    validate_all(manifest.con)
    finalize(manifest.con, Rules(min_date=date(2025, 1, 1)))
    assert flags(manifest) == {"101": "date_plausible"}


# ---- voids --------------------------------------------------------------------------------------


def test_void_marker_comes_off_norm_but_not_raw_and_is_void_is_set(manifest):
    stage_rows(
        manifest,
        "f1",
        [
            ("101", date(2024, 3, 1), "10.00", "BETA ELECTRIC"),
            ("102", date(2024, 3, 1), "10.00", "BETA ELECTRIC VOID"),
            ("103", date(2024, 3, 1), "-10.00", "BETA ELECTRIC"),
            ("104", date(2024, 3, 1), "10.00", "GAMMA PAVING"),
        ],
    )
    run(manifest)
    got = manifest.con.execute(
        "SELECT check_number, vendor_name_raw, vendor_name_norm, is_void FROM rows_final "
        "ORDER BY check_number"
    ).fetchall()
    assert got == [
        ("101", "BETA ELECTRIC", "BETA ELECTRIC", False),
        ("102", "BETA ELECTRIC VOID", "BETA ELECTRIC", True),
        ("103", "BETA ELECTRIC", "BETA ELECTRIC", True),
        ("104", "GAMMA PAVING", "GAMMA PAVING", False),
    ]


def test_void_and_plain_name_become_one_vendor_and_is_void_reaches_the_parquet(manifest, tmp_path):
    import duckdb

    from crp.export import export_all
    from crp.match import match_vendors

    stage_rows(
        manifest,
        "f1",
        [
            ("101", date(2024, 3, 1), "10.00", "BETA ELECTRIC"),
            ("102", date(2024, 3, 1), "10.00", "BETA ELECTRIC VOID"),
        ],
    )
    run(manifest)
    match_vendors(manifest.con)
    assert manifest.con.execute("SELECT count(*) FROM vendors").fetchone() == (1,)
    files = export_all(manifest.con, tmp_path / "out", {})
    got = duckdb.sql(
        f"SELECT check_number, is_void FROM '{files['payments'][0]}' ORDER BY 1"
    ).fetchall()
    assert got == [("101", False), ("102", True)]
