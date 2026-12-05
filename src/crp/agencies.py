"""The agency master (agencies.csv) and its checks (decision 44)."""

import csv
from collections import Counter
from pathlib import Path

import duckdb

COLUMNS = ("agency_id", "name", "aliases")


def read_agencies(path: Path) -> list[dict]:
    """Each agency as a dict with aliases already split on ';'."""
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        missing = set(COLUMNS) - set(reader.fieldnames or [])
        if missing:
            raise SystemExit(f"{path}: missing columns {sorted(missing)}")
        return [
            {
                "agency_id": (r["agency_id"] or "").strip(),
                "name": (r["name"] or "").strip(),
                "aliases": [a.strip() for a in (r["aliases"] or "").split(";") if a.strip()],
            }
            for r in reader
        ]


def check_agencies(agencies: list[dict], source_ids: set[str], final_ids: set[str]) -> list[str]:
    """Return one line per problem. An empty list means the master is fine."""
    problems = []
    for a in agencies:
        if not a["agency_id"]:
            problems.append(f"agency with name {a['name']!r} has no agency_id")
        if not a["name"]:
            problems.append(f"agency {a['agency_id']!r} has no name")
    ids = Counter(a["agency_id"] for a in agencies if a["agency_id"])
    problems += [f"duplicate agency_id {i!r} ({n} times)" for i, n in sorted(ids.items()) if n > 1]

    # An alias is how an agency refers to itself, so it must point at one agency only.
    owners: dict[str, set[str]] = {}
    for a in agencies:
        for text in [a["name"], *a["aliases"]]:
            owners.setdefault(text.casefold(), set()).add(a["agency_id"])
    problems += [
        f"name or alias {t!r} belongs to several agencies: {', '.join(sorted(o))}"
        for t, o in sorted(owners.items())
        if len(o) > 1
    ]

    known = set(ids)
    problems += [
        f"sources.csv uses agency_id {i!r}, not in agencies.csv" for i in sorted(source_ids - known)
    ]
    problems += [
        f"rows_final has agency_id {i!r}, not in agencies.csv" for i in sorted(final_ids - known)
    ]
    return problems


def final_agency_ids(con: duckdb.DuckDBPyConnection) -> set[str]:
    return {a for (a,) in con.execute("SELECT DISTINCT agency_id FROM rows_final").fetchall()}
