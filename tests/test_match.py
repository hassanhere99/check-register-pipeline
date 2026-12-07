from rapidfuzz import fuzz

from crp.match import (
    UnionFind,
    block_key,
    block_stats,
    cluster_names,
    make_vendor_id,
    match_vendors,
)
from crp.staging import Staging
from crp.standardize import normalize_vendor


def final(manifest, rows):
    """rows: (agency_id, raw vendor name). Fills rows_final directly, one payment per tuple."""
    Staging(manifest.con)
    for i, (agency, raw) in enumerate(rows):
        manifest.con.execute(
            "INSERT INTO rows_final (row_id, agency_id, source_sha256, payment_date, "
            "check_number, vendor_name_raw, vendor_name_norm, amount, chosen_method, "
            "final_status) VALUES (?, ?, 'f', '2024-01-01', '1', ?, ?, 1.00, 'text', 'verified')",
            [f"r{i}", agency, raw, normalize_vendor(raw)],
        )


def vendors_of(manifest):
    return manifest.con.execute(
        "SELECT canonical_name, agency_id, n_names, n_rows FROM vendors ORDER BY ALL"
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
    assert block_key("ACME PAVING") == block_key("PAVING ACME")
    final(manifest, [("a1", "ACME PAVING"), ("a1", "PAVING ACME")])
    assert match_vendors(manifest.con)["vendors"] == 1


def test_pair_in_the_review_band_is_listed_not_merged(manifest):
    a, b = "ACME PAVING AND SEALING", "ACME PAVING AND STRIPING"
    assert 80 <= fuzz.token_sort_ratio(a, b) < 92
    final(manifest, [("a1", a), ("a1", b)])
    s = match_vendors(manifest.con)
    assert (s["vendors"], s["review_pairs"]) == (2, 1)
    pair = manifest.con.execute("SELECT a, b, score, agency_id FROM vendor_review_pairs").fetchone()
    assert pair[:2] == (a, b) and 85 < pair[2] < 86 and pair[3] == "a1"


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
    # Known miss, see decision 40: the pair would merge if it were scored, but the blocking key
    # never sends it to the scorer.
    a, b = "AMARICAN PAVING", "AMERICAN PAVING"
    assert block_key(a) != block_key(b)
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
    assert first[("a1", "ACME PAVING")] == make_vendor_id("a1", "ACME PAVING")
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
    # ACME block: 3 names (3 pairs). ZETA and BOLT blocks have one name each.
    assert block_stats(names) == {
        "blocks": 3, "largest_key": "ACME", "largest_size": 3, "pairs_scored": 3,
    }  # fmt: skip
    assert block_stats([])["blocks"] == 0


def test_match_returns_block_numbers_per_scope(manifest):
    final(manifest, [("a1", "ACME PAVING"), ("a1", "ACME PAVERS"), ("a2", "ACME PAVING")])
    s = match_vendors(manifest.con)  # agency scope: a1 has 1 block of 2, a2 has 1 block of 1
    assert (s["blocks"], s["largest_size"], s["pairs_scored"]) == (2, 2, 1)
    s = match_vendors(manifest.con, scope="global")  # all in one block of 2 distinct names
    assert (s["blocks"], s["largest_key"], s["largest_size"], s["pairs_scored"]) == (
        1, "ACME", 2, 1,
    )  # fmt: skip


def scope_of(manifest):
    return manifest.con.execute(
        "SELECT value FROM pipeline_meta WHERE key = 'vendor_scope'"
    ).fetchall()


def test_match_records_the_scope_it_used(manifest):
    final(manifest, [("a1", "ACME PAVING")])
    match_vendors(manifest.con)
    assert scope_of(manifest) == [("agency",)]
    match_vendors(manifest.con, scope="global")
    assert scope_of(manifest) == [("global",)]  # replaced, not added
