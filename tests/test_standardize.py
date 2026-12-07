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
        ("BETA ELECTRIC VOID", "BETA ELECTRIC"),
        ("Beta Electric (Void)", "BETA ELECTRIC"),
        ("BETA ELECTRIC VOIDED", "BETA ELECTRIC"),
        ("BETA ELECTRIC LLC VOID", "BETA ELECTRIC"),
        ("VOID BETA ELECTRIC", "VOID BETA ELECTRIC"),  # only a trailing VOID is a marker
        ("VOID", "VOID"),  # nothing left otherwise
        ("AVOID CO", "AVOID"),  # a word that contains void is not the token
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


def test_void_names_match_the_plain_name():
    assert normalize_vendor("BETA ELECTRIC VOID") == normalize_vendor("BETA ELECTRIC")


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("BETA ELECTRIC VOID", True),
        ("Beta Electric - VOIDED", True),
        ("BETA ELECTRIC", False),
        ("VOID BETA ELECTRIC", False),
        ("AVOID", False),
        ("", False),
    ],
)
def test_has_void_token(raw, expected):
    from crp.standardize import has_void_token

    assert has_void_token(raw) is expected
