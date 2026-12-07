"""Group vendor name variants into vendors (decisions 39-43).

Names are compared only inside a scope: one agency (default) or all agencies together.
Inside a scope, only names that share a blocking key are compared, so the work stays small.
"""

import hashlib
from collections import defaultdict
from itertools import combinations

import duckdb
from rapidfuzz import fuzz

from crp.staging import Staging

BIG_BLOCK = 500  # `crp match` warns above this many names in one block
GLOBAL = "global"  # scope key used when agencies are not kept apart


def block_key(name: str) -> str:
    """First 4 characters of the name with its words sorted.

    Sorting first keeps "PAVING ACME" in the same block as "ACME PAVING", the same reason
    token_sort_ratio sorts words before scoring. Names that differ in their first 4 letters
    (typos, "THE ACME" vs "ACME") never meet. Decision 40 says what that costs.
    """
    return " ".join(sorted(name.split()))[:4]


class UnionFind:
    def __init__(self):
        self.parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]  # path halving
            x = self.parent[x]
        return x

    def union(self, a: str, b: str) -> None:
        self.parent[self.find(a)] = self.find(b)


def make_blocks(names) -> dict[str, list[str]]:
    blocks = defaultdict(list)
    for name in sorted(names):
        blocks[block_key(name)].append(name)
    return blocks


def block_stats(names) -> dict:
    """Blocks, the largest one, and how many pairs the scorer will see (n*(n-1)/2 per block)."""
    blocks = make_blocks(names)
    key, members = max(blocks.items(), key=lambda kv: (len(kv[1]), kv[0]), default=("", []))
    return {
        "blocks": len(blocks),
        "largest_key": key,
        "largest_size": len(members),
        "pairs_scored": sum(len(b) * (len(b) - 1) // 2 for b in blocks.values()),
    }


def cluster_names(
    names: dict[str, int], merge_at: float, review_at: float
) -> tuple[list[list[str]], list[tuple[str, str, float]]]:
    """names maps a normalised name to its row count.

    Returns (clusters, review_pairs). Each cluster is a list of names, the first is the canonical
    one: the most frequent, ties broken alphabetically. Review pairs are in [review_at, merge_at)
    and are not merged. A review pair whose two names ended up merged anyway through a third
    name is dropped, there is nothing left to decide.
    """
    blocks = make_blocks(names)

    uf = UnionFind()
    scored = []
    for block in blocks.values():
        for a, b in combinations(block, 2):  # block is sorted, so a < b
            score = fuzz.token_sort_ratio(a, b)
            if score >= merge_at:
                uf.union(a, b)
            elif score >= review_at:
                scored.append((a, b, score))

    groups = defaultdict(list)
    for name in names:
        groups[uf.find(name)].append(name)
    clusters = [sorted(g, key=lambda n: (-names[n], n)) for g in groups.values()]
    clusters.sort(key=lambda c: c[0])
    review = [(a, b, s) for a, b, s in scored if uf.find(a) != uf.find(b)]
    return clusters, review


def make_vendor_id(scope_key: str, canonical_name: str) -> str:
    """Same canonical name in the same scope always gives the same id, in any row order."""
    return hashlib.sha256(f"{scope_key}|{canonical_name}".encode()).hexdigest()[:16]


def match_vendors(
    con: duckdb.DuckDBPyConnection, merge_at: float = 92, review_at: float = 80,
    scope: str = "agency",
) -> dict[str, int]:  # fmt: skip
    """Rebuild vendors, vendor_aliases and vendor_review_pairs, and set rows_final.vendor_id."""
    if scope not in ("agency", "global"):
        raise ValueError(f"scope must be 'agency' or 'global', got {scope!r}")
    if review_at > merge_at:
        raise ValueError(f"review_at ({review_at}) must not be above merge_at ({merge_at})")
    Staging(con)

    # scope key -> {name: rows}. In global scope every agency shares one key.
    by_scope: dict[str, dict[str, int]] = defaultdict(dict)
    for agency, name, n in con.execute(
        "SELECT agency_id, vendor_name_norm, count(DISTINCT row_id) FROM rows_final GROUP BY ALL"
    ).fetchall():
        key = agency if scope == "agency" else GLOBAL
        by_scope[key][name] = by_scope[key].get(name, 0) + n

    vendors, aliases, review, mapping = [], [], [], []
    names_before = 0
    stats = {"blocks": 0, "largest_key": "", "largest_size": 0, "pairs_scored": 0}
    for key in sorted(by_scope):
        names = by_scope[key]
        names_before += len(names)
        st = block_stats(names)
        stats["blocks"] += st["blocks"]
        stats["pairs_scored"] += st["pairs_scored"]
        if st["largest_size"] > stats["largest_size"]:
            stats["largest_key"], stats["largest_size"] = st["largest_key"], st["largest_size"]
        agency_id = key if scope == "agency" else None
        clusters, pairs = cluster_names(names, merge_at, review_at)
        for cluster in clusters:
            vid = make_vendor_id(key, cluster[0])
            vendors.append(
                [vid, cluster[0], agency_id, len(cluster), sum(names[n] for n in cluster)]
            )
            for n in cluster:
                aliases.append([vid, n, names[n]])
                mapping.append([key, n, vid])
        review += [[a, b, s, agency_id] for a, b, s in pairs]

    con.execute("BEGIN")
    try:
        for table in ("vendors", "vendor_aliases", "vendor_review_pairs"):
            con.execute(f"DELETE FROM {table}")
        if vendors:
            con.executemany("INSERT INTO vendors VALUES (?,?,?,?,?)", vendors)
            con.executemany("INSERT INTO vendor_aliases VALUES (?,?,?)", aliases)
        if review:
            con.executemany("INSERT INTO vendor_review_pairs VALUES (?,?,?,?)", review)
        con.execute(
            "CREATE OR REPLACE TEMP TABLE vendor_map (k VARCHAR, name VARCHAR, vid VARCHAR)"
        )
        if mapping:
            con.executemany("INSERT INTO vendor_map VALUES (?,?,?)", mapping)
        con.execute(
            "UPDATE rows_final SET vendor_id = m.vid FROM vendor_map m "
            "WHERE m.name = rows_final.vendor_name_norm "
            "AND m.k = CASE WHEN ? = 'agency' THEN rows_final.agency_id ELSE ? END",
            [scope, GLOBAL],
        )
        con.execute("DROP TABLE vendor_map")
        con.execute("INSERT OR REPLACE INTO pipeline_meta VALUES ('vendor_scope', ?)", [scope])
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return {
        "names": names_before,
        "vendors": len(vendors),
        "review_pairs": len(review),
        "rows": sum(v[4] for v in vendors),
        **stats,
    }
