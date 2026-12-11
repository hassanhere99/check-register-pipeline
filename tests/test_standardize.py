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
        ("Beta Electric, Inc. (Voided)", "BETA ELECTRIC"),
        ("BETA ELECTRIC VOID INC", "BETA ELECTRIC"),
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


def test_na_is_a_bank_suffix():
    assert normalize_vendor("Wells Fargo Bank, N.A.") == "WELLS FARGO BANK"
    assert normalize_vendor("TEXANA BANK NA") == "TEXANA BANK"
    assert normalize_vendor("NA") == "NA"  # a name that is only a suffix is kept


def test_a_cut_name_keeps_its_last_fragment():
    flag = "vendor_truncated"
    # "CO" here is the start of COUNTIES, not a suffix.
    assert normalize_vendor("TEXAS ASSOCIATION OF CO", flag) == "TEXAS ASSOCIATION OF CO"
    assert normalize_vendor("TEXAS ASSOCIATION OF CO") == "TEXAS ASSOCIATION OF"  # uncut: stripped
    # No abbreviation expansion: the name would grow past the cut and stop being a prefix.
    assert normalize_vendor("TEXAS DEPT OF STATE HEA", flag) == "TEXAS DEPT OF STATE HEA"
    assert normalize_vendor("TEXAS DEPT OF STATE HEALTH") == "TEXAS DEPARTMENT OF STATE HEALTH"


def test_a_cut_name_still_gets_case_and_punctuation_steps():
    assert normalize_vendor("o'brien & s", "x,vendor_truncated") == "OBRIEN AND S"


def test_other_flags_do_not_count_as_cut():
    assert normalize_vendor("ACME INC", "fiduciary_star") == "ACME"
    assert normalize_vendor("ACME INC", "") == "ACME"
    assert normalize_vendor("ACME INC", None) == "ACME"


def test_void_is_dropped_only_from_the_end_and_never_leaves_nothing():
    assert normalize_vendor("VOID") == "VOID"
    assert normalize_vendor("VOID ACME") == "VOID ACME"
    assert normalize_vendor("AVOIDANCE SERVICES") == "AVOIDANCE SERVICES"
    assert normalize_vendor("TEXAS ASSOCIATION OF VOID", "vendor_truncated") == (
        "TEXAS ASSOCIATION OF VOID"
    )
