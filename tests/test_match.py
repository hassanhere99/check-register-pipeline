from rapidfuzz import fuzz

from crp.match import (
    UnionFind,
    block_keys,
    block_stats,
    candidate_pairs,
    cluster_names,
    digit_tokens,
    match_vendors,
    mint_vendor_id,
)
from crp.staging import Staging
from crp.standardize import normalize_vendor


def final(manifest, rows):
    """rows: (agency_id, raw vendor name[, flags[, payee_kind]]). Fills rows_final directly."""
    Staging(manifest.con)
    start = manifest.con.execute("SELECT count(*) FROM rows_final").fetchone()[0]
    for i, (agency, raw, *more) in enumerate(rows, start=start):
        flags, kind = (more + ["", "vendor"][len(more) :])[:2]
        manifest.con.execute(
            "INSERT INTO rows_final (row_id, extract_method, agency_id, payment_date, "
            "check_number, vendor_name_raw, vendor_name_norm, amount, flags, n_sources, "
            "first_source_sha256, final_status, payee_kind) "
            "VALUES (?, 'text', ?, '2024-01-01', '1', ?, ?, 1.00, ?, 1, 'f', 'verified', ?)",
            [f"r{i}", agency, raw, normalize_vendor(raw, flags), flags, kind],
        )


def vendors_of(manifest):
    return manifest.con.execute(
        "SELECT canonical_name, agency_id, n_aliases, n_rows FROM vendors ORDER BY ALL"
    ).fetchall()


def vendor_ids(manifest):
    sql = "SELECT vendor_name_raw, vendor_id FROM rows_final ORDER BY row_id"
    return manifest.con.execute(sql).fetchall()


# ---- the clustering function ------------------------------------------------------------------


def test_suffix_and_punctuation_variants_merge(manifest):
    final(
        manifest, [("a1", "ACME PAVING LLC"), ("a1", "Acme Paving, L.L.C."), ("a1", "ACME PAVING")]
    )
    s = match_vendors(manifest.con)
    assert (s["names"], s["vendors"]) == (1, 1)
    assert vendors_of(manifest) == [("ACME PAVING", "a1", 1, 3)]


def test_word_order_merges_through_the_block_key(manifest):
    assert block_keys("ACME PAVING") & block_keys("PAVING ACME")
    final(manifest, [("a1", "ACME PAVING"), ("a1", "PAVING ACME")])
    assert match_vendors(manifest.con)["vendors"] == 1


def test_pair_in_the_review_band_is_listed_not_merged(manifest):
    a, b = "ACME PAVING AND SEALING", "ACME PAVING AND STRIPING"
    assert 80 <= fuzz.token_sort_ratio(a, b) < 92
    final(manifest, [("a1", a), ("a1", b)])
    s = match_vendors(manifest.con)
    assert (s["vendors"], s["review_pairs"]) == (2, 1)
    pair = manifest.con.execute(
        "SELECT name_a, name_b, score, agency_id, reason FROM vendor_review_pairs"
    ).fetchone()
    assert pair[:2] == (a, b) and 85 < pair[2] < 86 and pair[3:] == ("a1", "similar name")


def test_a_pair_below_the_review_band_is_ignored():
    clusters, review = cluster_names({"ACME PAVING": 1, "ACME PAVERS": 1}, 92, 80)
    assert len(clusters) == 2 and review == []


def test_chain_merges_a_and_c_and_the_review_pair_disappears():
    a, b, c = "MIDWESTPAVEAB", "MIDWESTPAVEAX", "MIDWESTPAVXAX"
    assert fuzz.ratio(a, b) >= 92 and fuzz.ratio(b, c) >= 92
    assert 80 <= fuzz.ratio(a, c) < 92  # on its own this pair would only be reviewed
    clusters, review = cluster_names({a: 1, b: 1, c: 1}, 92, 80)
    assert len(clusters) == 1 and sorted(clusters[0]) == [a, b, c]
    assert review == []


def test_union_find_is_transitive():
    uf = UnionFind()
    uf.union("a", "b")
    uf.union("b", "c")
    assert uf.find("a") == uf.find("c") != uf.find("d")


def test_canonical_is_the_most_frequent_name_then_alphabetical():
    clusters, _ = cluster_names({"ACME PAVING": 1, "ACME PAVINGS": 5}, 92, 80)
    assert clusters == [["ACME PAVINGS", "ACME PAVING"]]
    clusters, _ = cluster_names({"ACME PAVINGS": 2, "ACME PAVING": 2}, 92, 80)
    assert clusters[0][0] == "ACME PAVING"


def test_a_typo_in_the_first_letters_is_never_compared():
    # Known miss, see decision 58: the pair would merge if it were scored, but the blocking key
    # never sends it to the scorer.
    a, b = "AMARICAN PAVING", "AMERICAN PAVING"
    assert not block_keys(a) & block_keys(b)
    assert fuzz.token_sort_ratio(a, b) >= 92
    clusters, _ = cluster_names({a: 1, b: 1}, 92, 80)
    assert len(clusters) == 2


# ---- scope ------------------------------------------------------------------------------------


def test_same_name_in_two_agencies_stays_apart_in_agency_scope(manifest):
    final(manifest, [("a1", "SMITH CONSTRUCTION"), ("a2", "Smith Construction LLC")])
    s = match_vendors(manifest.con)  # default scope
    assert s["vendors"] == 2
    ids = {v for _, v in vendor_ids(manifest)}
    assert len(ids) == 2
    assert [v[1] for v in vendors_of(manifest)] == ["a1", "a2"]


def test_same_name_in_two_agencies_merges_in_global_scope(manifest):
    final(manifest, [("a1", "SMITH CONSTRUCTION"), ("a2", "Smith Construction LLC")])
    s = match_vendors(manifest.con, scope="global")
    assert s["vendors"] == 1
    assert vendors_of(manifest) == [("SMITH CONSTRUCTION", None, 1, 2)]
    assert len({v for _, v in vendor_ids(manifest)}) == 1


def test_bad_arguments(manifest):
    final(manifest, [("a1", "X")])
    for kwargs in ({"scope": "county"}, {"merge_at": 70, "review_at": 80}):
        try:
            match_vendors(manifest.con, **kwargs)
        except ValueError:
            continue
        raise AssertionError(f"{kwargs} should have been refused")


# ---- ids and reruns ---------------------------------------------------------------------------

ROWS = [
    ("a1", "ACME PAVING LLC"), ("a1", "ACME PAVING"), ("a1", "ACME PAVING"),
    ("a1", "Zeta Supply"), ("a2", "ACME PAVING INC"),
]  # fmt: skip


def test_vendor_id_is_stable_across_row_order_and_differs_by_agency(manifest):
    def ids():
        match_vendors(manifest.con)
        rows = manifest.con.execute(
            "SELECT agency_id, vendor_name_norm, vendor_id FROM rows_final"
        ).fetchall()
        return {(a, n): v for a, n, v in rows}

    final(manifest, ROWS)
    first = ids()
    manifest.con.execute("DELETE FROM rows_final")
    final(manifest, list(reversed(ROWS)))
    assert ids() == first
    assert first[("a1", "ACME PAVING")] == mint_vendor_id("a1", ["ACME PAVING"])
    assert first[("a1", "ACME PAVING")] != first[("a2", "ACME PAVING")]


def test_match_twice_gives_the_same_tables(manifest):
    final(manifest, ROWS)
    match_vendors(manifest.con)
    snapshot = (
        vendors_of(manifest),
        manifest.con.execute("SELECT * FROM vendor_aliases ORDER BY ALL").fetchall(),
        vendor_ids(manifest),
    )
    match_vendors(manifest.con)
    assert snapshot == (
        vendors_of(manifest),
        manifest.con.execute("SELECT * FROM vendor_aliases ORDER BY ALL").fetchall(),
        vendor_ids(manifest),
    )


def test_aliases_and_counts(manifest):
    final(manifest, ROWS)
    match_vendors(manifest.con)
    aliases = manifest.con.execute(
        "SELECT vendor_name_norm, a.n_rows FROM vendor_aliases a JOIN vendors v USING (vendor_id) "
        "WHERE v.agency_id = 'a1' ORDER BY 1"
    ).fetchall()
    assert aliases == [("ACME PAVING", 3), ("ZETA SUPPLY", 1)]


def test_raw_name_is_never_changed(manifest):
    final(manifest, ROWS)
    match_vendors(manifest.con)
    raws = {r for r, _ in vendor_ids(manifest)}
    assert "ACME PAVING LLC" in raws


def test_block_stats():
    names = ["ACME PAVING", "PAVING ACME", "ACME PAVERS", "ZETA SUPPLY", "BOLT CO"]
    # The ACME names meet under three keys (sorted words, first sorted word, first word), but
    # the pairs are counted once. ZETA and BOLT never meet anything.
    assert block_stats(names) == {
        "blocks": 3, "largest_key": "t:ACME", "largest_size": 3, "pairs_scored": 3,
    }  # fmt: skip
    assert block_stats([])["blocks"] == 0


def test_match_returns_block_numbers_per_scope(manifest):
    final(manifest, [("a1", "ACME PAVING"), ("a1", "ACME PAVERS"), ("a2", "ACME PAVING")])
    s = match_vendors(manifest.con)  # agency scope: a1 has 3 blocks of 2, a2 has none
    assert (s["blocks"], s["largest_size"], s["pairs_scored"]) == (3, 2, 1)
    s = match_vendors(manifest.con, scope="global")  # all in one scope: 2 distinct names
    assert (s["blocks"], s["largest_key"], s["largest_size"], s["pairs_scored"]) == (
        3, "t:ACME", 2, 1,
    )  # fmt: skip


# ---- blocking ---------------------------------------------------------------------------------


def pairs(*names):
    return candidate_pairs(names)[1]


def test_a_trailing_initial_does_not_hide_a_pair():
    # Sorted words put the initial first ("F JUDITH SNYDER"), so the first key alone misses it.
    a, b = "SNYDER JUDITH", "SNYDER JUDITH F"
    assert not any(k.startswith("s:") for k in block_keys(a) & block_keys(b))
    assert (a, b) in pairs(a, b)
    assert 92 <= fuzz.token_sort_ratio(a, b) < 93
    clusters, _ = cluster_names({a: 3, b: 3}, 92, 80)
    assert len(clusters) == 1


def test_a_person_with_an_extra_last_word_still_meets_the_short_name():
    a, b = "JONES T THERESA", "JONES T THERESA GALINDO"  # GALINDO sorts first
    assert (a, b) in pairs(a, b)


def test_stop_words_and_short_words_make_no_key():
    keys = block_keys("THE CITY OF LINDEN")
    assert {"t:LIND", "f:LIND"} <= keys
    assert not {"t:CITY", "f:CITY", "t:THE", "f:THE"} & keys
    assert not pairs("CITY OF LINDEN", "CITY OF AVINGER") - {("CITY OF AVINGER", "CITY OF LINDEN")}
    keys = block_keys("TEXAS COUNTY")  # only stop words: no t/f key, the sorted-words key stays
    assert keys == {"s:COUN"}


def test_pairs_are_listed_once_however_many_keys_they_share():
    assert pairs("ACME PAVING", "ACME PAVERS") == {("ACME PAVERS", "ACME PAVING")}


# ---- digits -----------------------------------------------------------------------------------


def test_digit_tokens():
    assert digit_tokens("PRECINCT 1 CONSTABLE") == ("1",)
    assert digit_tokens("ACME") == ()


def test_names_with_different_numbers_never_merge_or_enter_review():
    for a, b in (("CONSTABLE PRECINCT 1", "CONSTABLE PRECINCT 2"), ("MUD 1", "MUD 2")):
        assert fuzz.token_sort_ratio(a, b) >= 80  # without the guard they would be a pair
        clusters, review = cluster_names({a: 1, b: 1}, 92, 80)
        assert len(clusters) == 2 and review == []


def test_a_number_on_one_side_only_is_also_a_difference():
    clusters, review = cluster_names({"ACME PAVING 2": 1, "ACME PAVING": 1}, 92, 80)
    assert len(clusters) == 2 and review == []


# ---- cut names --------------------------------------------------------------------------------


def test_a_cut_name_that_is_a_prefix_goes_to_review_never_merged():
    cut, full = "TEXAS ASSOCIATION OF CO", "TEXAS ASSOCIATION OF COUNTIES"
    assert fuzz.token_sort_ratio(cut, full) < 90
    clusters, review = cluster_names({cut: 5, full: 2}, 92, 80, {cut})
    assert len(clusters) == 2
    assert [(a, b, why) for a, b, _, why in review] == [(cut, full, "truncation prefix")]


def test_a_cut_prefix_is_reviewed_even_when_the_score_would_merge_it():
    cut, full = "SOUTHWESTERN ELECTRIC P", "SOUTHWESTERN ELECTRIC PW"
    assert fuzz.token_sort_ratio(cut, full) >= 92
    clusters, review = cluster_names({cut: 5, full: 2}, 92, 80, {cut})
    assert len(clusters) == 2 and review[0][3] == "truncation prefix"
    clusters, review = cluster_names({cut: 5, full: 2}, 92, 80)  # same names, not flagged cut
    assert len(clusters) == 1 and review == []


def test_a_cut_name_is_found_even_without_a_shared_block():
    cut, full = "THE ACME PAVING AND SEAL", "THE ACME PAVING AND SEALING"
    clusters, review = cluster_names({cut: 1, full: 1}, 92, 80, {cut})
    assert len(clusters) == 2 and len(review) == 1


def test_a_cut_prefix_with_different_numbers_is_ignored():
    _, review = cluster_names({"PRECINCT 1 CON": 1, "PRECINCT 12 CONSTABLE": 1}, 92, 80,
                              {"PRECINCT 1 CON"})  # fmt: skip
    assert review == []


def test_match_vendors_reads_the_cut_flag_from_rows(manifest):
    final(manifest, [
        ("a1", "TEXAS ASSOCIATION OF CO", "vendor_truncated"),
        ("a1", "TEXAS ASSOCIATION OF COUNTIES"),
        ("a2", "TEXAS ASSOCIATION OF CO", "vendor_truncated"),  # no full name in a2
    ])  # fmt: skip
    s = match_vendors(manifest.con)
    assert s["vendors"] == 3 and s["review_by_reason"] == {"truncation prefix": 1}
    assert manifest.con.execute(
        "SELECT agency_id, name_a, name_b, reason FROM vendor_review_pairs"
    ).fetchall() == [
        ("a1", "TEXAS ASSOCIATION OF CO", "TEXAS ASSOCIATION OF COUNTIES", "truncation prefix")
    ]


# ---- persisted vendor ids ---------------------------------------------------------------------


def ids_by_name(manifest):
    return dict(
        manifest.con.execute(
            "SELECT vendor_name_norm, vendor_id FROM rows_final GROUP BY ALL"
        ).fetchall()
    )


def test_vendor_id_survives_a_change_of_the_most_frequent_spelling(manifest):
    final(manifest, [("a1", "RIVER VALLEY TRACTOR")] * 3 + [("a1", "RIVER VALLEY TRACTOR-TE")] * 2)
    match_vendors(manifest.con)
    first = ids_by_name(manifest)
    assert first["RIVER VALLEY TRACTOR"] == first["RIVER VALLEY TRACTOR TE"]
    assert manifest.con.execute("SELECT canonical_name FROM vendors").fetchone() == (
        "RIVER VALLEY TRACTOR",
    )
    final(manifest, [("a1", "RIVER VALLEY TRACTOR-TE")] * 4)  # the next register tips the count
    match_vendors(manifest.con)
    assert manifest.con.execute("SELECT canonical_name FROM vendors").fetchone() == (
        "RIVER VALLEY TRACTOR TE",
    )
    assert ids_by_name(manifest) == first


def test_a_merge_takes_the_smallest_existing_id(manifest):
    final(manifest, [("a1", "ACME PAVING"), ("a1", "ACME PAVINGS")])
    match_vendors(manifest.con, merge_at=99, review_at=99)  # kept apart
    ids = ids_by_name(manifest)
    assert ids["ACME PAVING"] != ids["ACME PAVINGS"]
    match_vendors(manifest.con)  # now they merge
    assert set(ids_by_name(manifest).values()) == {min(ids.values())}


def test_a_split_cluster_keeps_the_id_with_the_larger_part_and_ids_stay_unique(manifest):
    final(manifest, [("a1", "ACME PAVING")] * 3 + [("a1", "ACME PAVINGS")])
    match_vendors(manifest.con)
    ids = ids_by_name(manifest)
    assert ids["ACME PAVING"] == ids["ACME PAVINGS"]
    old = ids["ACME PAVING"]
    match_vendors(manifest.con, merge_at=99, review_at=99)  # stricter: they now split
    ids = ids_by_name(manifest)
    assert ids["ACME PAVING"] == old and ids["ACME PAVINGS"] != old


def test_vendor_ids_table_is_kept_and_keeps_first_seen(manifest):
    final(manifest, [("a1", "ACME PAVING")])
    match_vendors(manifest.con)
    first = manifest.con.execute("SELECT * FROM vendor_ids").fetchall()
    final(manifest, [("a1", "ZETA SUPPLY")])
    match_vendors(manifest.con)
    after = manifest.con.execute("SELECT * FROM vendor_ids ORDER BY vendor_name_norm").fetchall()
    assert len(after) == 2 and first[0] in after  # same id, same first_seen_at


def test_global_scope_has_its_own_ids(manifest):
    final(manifest, [("a1", "SMITH CONSTRUCTION"), ("a2", "SMITH CONSTRUCTION")])
    match_vendors(manifest.con)
    match_vendors(manifest.con, scope="global")
    keys = {k for (k,) in manifest.con.execute("SELECT scope_key FROM vendor_ids").fetchall()}
    assert keys == {"a1", "a2", "global"}


# ---- payee kind on vendors --------------------------------------------------------------------


def test_vendor_payee_kind_and_totals(manifest):
    final(manifest, [("a1", "SALARY JUDGE", "", "payroll")] * 2 + [("a1", "ACME")])
    match_vendors(manifest.con)
    assert manifest.con.execute(
        "SELECT canonical_name, payee_kind, n_rows, total_amount FROM vendors ORDER BY 1"
    ).fetchall() == [("ACME", "vendor", 1, 1), ("SALARY JUDGE", "payroll", 2, 2)]
