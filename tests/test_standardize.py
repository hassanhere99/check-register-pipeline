import pytest

from crp.standardize import normalize_vendor


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("ACME PAVING LLC", "ACME PAVING"),
        ("Acme Paving, L.L.C.", "ACME PAVING"),
        ("Acme Paving L L C", "ACME PAVING"),
        ("ACME PAVING", "ACME PAVING"),
        ("  acme   paving  inc. ", "ACME PAVING"),
        ("Smith & Sons Inc", "SMITH AND SONS"),
        ("Smith&Sons", "SMITH AND SONS"),
        ("O'Brien Co.", "OBRIEN"),
        ("Allied Waste Svcs", "ALLIED WASTE SERVICES"),
        ("Jones Assoc", "JONES ASSOCIATES"),
        ("City Mgmt Dept", "CITY MANAGEMENT DEPARTMENT"),
        ("Intl Business Svc Corp", "INTERNATIONAL BUSINESS SERVICE"),
        ("Dell Marketing L.P.", "DELL MARKETING"),
        ("Jones Law PLLC", "JONES LAW"),
        ("Foo-Bar/Baz", "FOO BAR BAZ"),
    ],
)
def test_normalize(raw, expected):
    assert normalize_vendor(raw) == expected


def test_suffix_is_only_removed_at_the_end():
    assert normalize_vendor("CO OP SUPPLY") == "CO OP SUPPLY"
    assert normalize_vendor("ACME CORP PAVING") == "ACME CORP PAVING"
    assert normalize_vendor("ACME CO INC") == "ACME"  # two suffixes in a row


def test_a_name_that_is_only_a_suffix_is_kept():
    assert normalize_vendor("LLC") == "LLC"
    assert normalize_vendor("The Company") == "THE"  # one left is fine, not empty


def test_empty_stays_empty():
    assert normalize_vendor("...") == ""
