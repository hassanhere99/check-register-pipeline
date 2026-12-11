"""Group vendor name variants into vendors (decisions 57-62).

Names are compared only inside a scope: one agency (default) or all agencies together.
Inside a scope, only names that share a blocking key are compared, so the work stays small.
"""

import hashlib
from bisect import bisect_left
from collections import defaultdict
from datetime import UTC, datetime
from itertools import combinations

import duckdb
from rapidfuzz import fuzz

from crp import staging
from crp.staging import Staging
from crp.standardize import TRUNCATED

BIG_BLOCK = 500  # `crp match` warns above this many names in one block
GLOBAL = "global"  # scope key used when agencies are not kept apart
# Words that say little about which business a name is. They never make a blocking key.
STOP_WORDS = frozenset(
    "AND OF THE CITY COUNTY TEXAS CO INC LLC DEPARTMENT DEPT".split()
)  # fmt: skip
REASON_SIMILAR = "similar name"
REASON_TRUNCATION = "truncation prefix"


def block_keys(name: str) -> set[str]:
    """Every key the name is filed under. Two names are compared when they share a key.

    s: the first 4 characters of the name with its words sorted, so "PAVING ACME" meets
       "ACME PAVING" (the scorer sorts words too).
    t: the first 4 characters of the first sorted word that is 3+ letters and not a stop word.
       "SNYDER JUDITH" and "SNYDER JUDITH F" sort differently ("F JUDITH SNYDER") but both start
       their sorted words that count with JUDITH.
    f: the same, for the first such word as printed. A person is "LAST FIRST MIDDLE", so
       "JONES T THERESA" meets "JONES T THERESA GALINDO", which sorts GALINDO first.
    """
    tokens = name.split()
    keys = {"s:" + " ".join(sorted(tokens))[:4]}
    for tag, order in (("t", sorted(tokens)), ("f", tokens)):
        for tok in order:
            if len(tok) >= 3 and tok not in STOP_WORDS:
                keys.add(f"{tag}:{tok[:4]}")
                break
    return keys


def digit_tokens(name: str) -> tuple[str, ...]:
    """Words with a digit in them. "PRECINCT 1" and "PRECINCT 2" differ here, however they score."""
    return tuple(sorted(t for t in name.split() if any(c.isdigit() for c in t)))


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
        for key in block_keys(name):
            blocks[key].append(name)
    return blocks


def candidate_pairs(names) -> tuple[dict[str, list[str]], set[tuple[str, str]]]:
    """The blocks, and every pair of names that share one (each pair once, a < b)."""
    blocks = make_blocks(names)
    pairs = set()
    for block in blocks.values():
        pairs.update(combinations(block, 2))  # blocks are sorted, so a < b
    return blocks, pairs


def block_stats(names) -> dict:
    """Blocks with 2+ names (the only ones that make pairs), the largest, and pairs scored."""
    blocks, pairs = candidate_pairs(names)
    key, members = max(blocks.items(), key=lambda kv: (len(kv[1]), kv[0]), default=("", []))
    return {
        "blocks": sum(len(b) > 1 for b in blocks.values()),
        "largest_key": key,
        "largest_size": len(members),
        "pairs_scored": len(pairs),
    }


def truncation_pairs(names, truncated) -> set[tuple[str, str]]:
    """(a, b) with a a cut name that is a prefix of another name b. Found without blocking."""
    ordered = sorted(names)
    found = set()
    for a in sorted(truncated):
        i = bisect_left(ordered, a)
        while i < len(ordered) and ordered[i].startswith(a):
            if ordered[i] != a:
                found.add((a, ordered[i]))
            i += 1
    return found


def cluster_names(
    names: dict[str, int], merge_at: float, review_at: float, truncated=frozenset()
) -> tuple[list[list[str]], list[tuple[str, str, float, str]]]:
    """names maps a normalised name to its row count; truncated is the set of cut names.

    Returns (clusters, review_pairs). Each cluster is a list of names, the first is the canonical
    one: the most frequent, ties broken alphabetically. Review pairs (a, b, score, reason) are:
    scores in [review_at, merge_at) ("similar name"), and every cut name that is a prefix of
    another name, whatever the score ("truncation prefix"). Neither is merged directly. Names
    whose digit words differ are not compared at all. A "similar name" pair whose two names
    ended up merged anyway through a third name is dropped, there is nothing left to decide.
    """
    _, pairs = candidate_pairs(names)
    cut = {
        p for p in truncation_pairs(names, truncated) if digit_tokens(p[0]) == digit_tokens(p[1])
    }

    uf = UnionFind()
    scored = []
    for a, b in sorted(pairs - cut):
        if digit_tokens(a) != digit_tokens(b):
            continue
        score = fuzz.token_sort_ratio(a, b)
        if score >= merge_at:
            uf.union(a, b)
        elif score >= review_at:
            scored.append((a, b, score, REASON_SIMILAR))
    for a, b in sorted(cut):
        scored.append((a, b, fuzz.token_sort_ratio(a, b), REASON_TRUNCATION))

    groups = defaultdict(list)
    for name in names:
        groups[uf.find(name)].append(name)
    clusters = [sorted(g, key=lambda n: (-names[n], n)) for g in groups.values()]
    clusters.sort(key=lambda c: c[0])
    review = [p for p in scored if p[3] == REASON_TRUNCATION or uf.find(p[0]) != uf.find(p[1])]
    return clusters, review


def mint_vendor_id(scope_key: str, members: list[str]) -> str:
    """A new id: hash of the scope and the sorted member names, 16 hex characters."""
    return hashlib.sha256(f"{scope_key}|{'|'.join(sorted(members))}".encode()).hexdigest()[:16]


def assign_ids(
    scope_key: str,
    clusters: list[list[str]],
    names: dict[str, int],
    known: dict[str, str],
) -> list[str]:
    """One vendor_id per cluster, in the order of clusters (decision 61).

    known maps a name to the id it had in an earlier run. A cluster takes the smallest id any
    of its members had. If another cluster already took that id (a cluster that split), the
    one with more rows keeps it and the other gets a new id.
    """
    order = sorted(
        range(len(clusters)),
        key=lambda i: (-sum(names[n] for n in clusters[i]), clusters[i][0]),
    )
    taken: set[str] = set()
    ids = [""] * len(clusters)
    for i in order:
        members = clusters[i]
        old = sorted({known[n] for n in members if n in known} - taken)
        vid = old[0] if old else mint_vendor_id(scope_key, members)
        salt = 0
        while vid in taken:  # a hash collision, in practice never
            salt += 1
            vid = mint_vendor_id(f"{scope_key}#{salt}", members)
        taken.add(vid)
        ids[i] = vid
    return ids


def match_vendors(
    con: duckdb.DuckDBPyConnection, merge_at: float = 92, review_at: float = 80,
    scope: str = "agency",
) -> dict:  # fmt: skip
    """Rebuild vendors, vendor_aliases and vendor_review_pairs, and set rows_final.vendor_id.

    vendor_ids is kept: it is how a vendor keeps its id when the data changes.
    """
    if scope not in ("agency", "global"):
        raise ValueError(f"scope must be 'agency' or 'global', got {scope!r}")
    if review_at > merge_at:
        raise ValueError(f"review_at ({review_at}) must not be above merge_at ({merge_at})")
    Staging(con)

    # scope key -> {name: rows}. In global scope every agency shares one key.
    by_scope: dict[str, dict[str, int]] = defaultdict(dict)
    amounts: dict[tuple[str, str], object] = defaultdict(int)
    kinds: dict[tuple[str, str], dict[str, int]] = defaultdict(dict)
    cut: dict[str, set[str]] = defaultdict(set)
    for agency, name, kind, n, total, truncated in con.execute(
        "SELECT agency_id, vendor_name_norm, payee_kind, count(*), sum(amount), "
        f"bool_or(list_contains(string_split(coalesce(flags, ''), ','), '{TRUNCATED}')) "
        "FROM rows_final GROUP BY ALL"
    ).fetchall():
        key = agency if scope == "agency" else GLOBAL
        by_scope[key][name] = by_scope[key].get(name, 0) + n
        amounts[key, name] += total
        kinds[key, name][kind] = kinds[key, name].get(kind, 0) + n
        if truncated:
            cut[key].add(name)

    known_all: dict[str, dict[str, str]] = defaultdict(dict)
    for k, name, vid in con.execute(
        "SELECT scope_key, vendor_name_norm, vendor_id FROM vendor_ids"
    ).fetchall():
        known_all[k][name] = vid

    vendors, aliases, review, mapping, merged = [], [], [], [], []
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
        clusters, pairs = cluster_names(names, merge_at, review_at, cut[key])
        ids = assign_ids(key, clusters, names, known_all[key])
        for cluster, vid in zip(clusters, ids, strict=True):
            kind_rows: dict[str, int] = defaultdict(int)
            for n in cluster:
                for k, c in kinds[key, n].items():
                    kind_rows[k] += c
            kind = max(sorted(kind_rows), key=lambda k: kind_rows[k])
            vendors.append(
                [vid, agency_id, cluster[0], len(cluster), sum(names[n] for n in cluster),
                 sum(amounts[key, n] for n in cluster), kind]
            )  # fmt: skip
            if len(cluster) > 1:
                merged.append((key, vid, cluster))
            for n in cluster:
                aliases.append([agency_id, n, vid, names[n]])
                mapping.append([key, n, vid])
        review += [[agency_id, a, b, s, why] for a, b, s, why in pairs]

    now = datetime.now(UTC)
    con.execute("BEGIN")
    try:
        staging.recreate(con, "vendors", "vendor_aliases", "vendor_review_pairs")
        if vendors:
            con.executemany(
                "INSERT INTO vendors (vendor_id, agency_id, canonical_name, n_aliases, n_rows, "
                "total_amount, payee_kind) VALUES (?,?,?,?,?,?,?)",
                vendors,
            )
            con.executemany(
                "INSERT INTO vendor_aliases (agency_id, vendor_name_norm, vendor_id, n_rows) "
                "VALUES (?,?,?,?)",
                aliases,
            )
            con.executemany(
                "INSERT INTO vendor_ids (scope_key, vendor_name_norm, vendor_id, first_seen_at) "
                "VALUES (?,?,?,?) ON CONFLICT (scope_key, vendor_name_norm) "
                "DO UPDATE SET vendor_id = excluded.vendor_id",
                [[k, n, v, now] for k, n, v in mapping],
            )
        if review:
            con.executemany(
                "INSERT INTO vendor_review_pairs (agency_id, name_a, name_b, score, reason) "
                "VALUES (?,?,?,?,?)",
                review,
            )
        con.execute("CREATE TEMP TABLE vendor_map (k VARCHAR, name VARCHAR, vid VARCHAR)")
        if mapping:
            con.executemany("INSERT INTO vendor_map VALUES (?,?,?)", mapping)
        con.execute("UPDATE rows_final SET vendor_id = NULL")
        con.execute(
            "UPDATE rows_final SET vendor_id = m.vid FROM vendor_map m "
            "WHERE m.name = rows_final.vendor_name_norm "
            "AND m.k = CASE WHEN ? = 'agency' THEN rows_final.agency_id ELSE ? END",
            [scope, GLOBAL],
        )
        con.execute("DROP TABLE vendor_map")
        con.execute(
            "INSERT INTO pipeline_meta VALUES ('vendor_scope', ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            [scope],
        )
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    n_reason = defaultdict(int)
    for r in review:
        n_reason[r[4]] += 1
    return {
        "names": names_before,
        "vendors": len(vendors),
        "review_pairs": len(review),
        "review_by_reason": dict(n_reason),
        "merged": merged,
        "rows": sum(v[4] for v in vendors),
        **stats,
    }
