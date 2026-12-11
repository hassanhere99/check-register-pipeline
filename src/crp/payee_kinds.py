"""Payee kinds: tag payroll and account-category pseudo-payees, never remove them (decision 63).

The rules live in payee_kinds.csv so they can be edited without touching code. A row stays in
rows_final whatever its kind, so totals do not change.
"""

import csv
import re
from dataclasses import dataclass
from pathlib import Path

KINDS = ("vendor", "payroll", "tax_benefit", "government")
MATCHES = ("exact", "prefix", "contains", "regex")
DEFAULT = "vendor"
COLUMNS = ("agency_id", "match", "pattern", "payee_kind")


@dataclass(frozen=True)
class Rule:
    agency_id: str  # "*" = every agency
    match: str
    pattern: str
    payee_kind: str

    def applies(self, agency_id: str, name: str) -> bool:
        if self.agency_id not in ("*", agency_id):
            return False
        if self.match == "exact":
            return name == self.pattern
        if self.match == "prefix":
            return name.startswith(self.pattern)
        if self.match == "contains":
            return self.pattern in name
        return re.search(self.pattern, name) is not None


def read_rules(path: Path) -> list[Rule]:
    """Rules in file order. Lines starting with # are comments. A bad row stops the run."""
    with path.open(newline="", encoding="utf-8") as f:
        lines = (line for line in f if not line.lstrip().startswith("#"))
        reader = csv.DictReader(lines)
        missing = set(COLUMNS) - set(reader.fieldnames or [])
        if missing:
            raise SystemExit(f"{path}: missing columns {sorted(missing)}")
        rules = []
        for r in reader:
            rule = Rule(
                (r["agency_id"] or "").strip(),
                (r["match"] or "").strip().lower(),
                r["pattern"] or "",
                (r["payee_kind"] or "").strip().lower(),
            )
            if rule.match != "regex":  # a regex keeps its case: \b is not \B
                rule = Rule(rule.agency_id, rule.match, rule.pattern.upper(), rule.payee_kind)
            if not rule.agency_id or not rule.pattern:
                raise SystemExit(f"{path}: rule {r} needs agency_id and pattern")
            if rule.match not in MATCHES:
                raise SystemExit(f"{path}: match must be one of {MATCHES}, got {rule.match!r}")
            if rule.payee_kind not in KINDS or rule.payee_kind == DEFAULT:
                raise SystemExit(f"{path}: payee_kind must be one of {KINDS[1:]}, got {rule!r}")
            if rule.match == "regex":
                try:
                    re.compile(rule.pattern)
                except re.error as e:
                    raise SystemExit(f"{path}: bad regex {rule.pattern!r}: {e}") from None
            rules.append(rule)
    return rules


def payee_kind(rules: list[Rule], agency_id: str, name_norm: str) -> str:
    for rule in rules:
        if rule.applies(agency_id, name_norm):
            return rule.payee_kind
    return DEFAULT
