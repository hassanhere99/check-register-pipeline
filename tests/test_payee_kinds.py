from pathlib import Path

import pytest

from crp.payee_kinds import payee_kind, read_rules


def rules_from(tmp_path, text):
    p = tmp_path / "k.csv"
    p.write_text("agency_id,match,pattern,payee_kind,note\n" + text, encoding="utf-8")
    return read_rules(p)


def test_the_four_match_types(tmp_path):
    rules = rules_from(
        tmp_path,
        "a1,exact,RETIREMENT,tax_benefit,\n"
        "a1,prefix,SALARY ,payroll,\n"
        "a1,contains,PAYROLL,payroll,\n"
        'a1,regex,"\\bCOUNTY (SHERIFF|CLERK)",government,\n',
    )
    k = lambda n: payee_kind(rules, "a1", n)  # noqa: E731
    assert k("RETIREMENT") == "tax_benefit" and k("RETIREMENT PLAN") == "vendor"
    assert k("SALARY JUDGE") == "payroll" and k("MY SALARY JUDGE") == "vendor"
    assert k("CASS PAYROLL ACC") == "payroll"
    assert k("RANDALL COUNTY CLERK") == "government" and k("COUNTYCLERK") == "vendor"


def test_agency_scope_and_wildcard(tmp_path):
    rules = rules_from(tmp_path, "a1,prefix,SALARY ,payroll,\n*,prefix,CITY OF ,government,\n")
    assert payee_kind(rules, "a1", "SALARY X") == "payroll"
    assert payee_kind(rules, "a2", "SALARY X") == "vendor"
    assert payee_kind(rules, "a2", "CITY OF LINDEN") == "government"


def test_first_match_wins_and_default_is_vendor(tmp_path):
    rules = rules_from(
        tmp_path, "a1,exact,CASS COUNTY PAYROLL ACC,payroll,\na1,prefix,CASS COUNTY ,government,\n"
    )
    assert payee_kind(rules, "a1", "CASS COUNTY PAYROLL ACC") == "payroll"
    assert payee_kind(rules, "a1", "CASS COUNTY TAX OFFICE") == "government"
    assert payee_kind(rules, "a1", "ACME") == "vendor"


def test_patterns_are_matched_in_upper_case_but_a_regex_keeps_its_case(tmp_path):
    rules = rules_from(tmp_path, "*,prefix,city of ,government,\n*,regex,\\bSHERIFF$,government,\n")
    assert payee_kind(rules, "a1", "CITY OF LINDEN") == "government"
    assert payee_kind(rules, "a1", "WEBB COUNTY SHERIFF") == "government"


@pytest.mark.parametrize(
    "row",
    [
        "a1,fuzzy,X,payroll,",  # unknown match type
        "a1,exact,X,wizard,",  # unknown kind
        "a1,exact,X,vendor,",  # vendor is the default, not a rule
        "a1,regex,(,payroll,",  # bad regex
        ",exact,X,payroll,",  # no agency
    ],
)
def test_bad_rules_stop_the_run(tmp_path, row):
    with pytest.raises(SystemExit):
        rules_from(tmp_path, row + "\n")


def test_comment_lines_are_skipped(tmp_path):
    assert len(rules_from(tmp_path, "# a note, with a comma\na1,exact,X,payroll,\n")) == 1


# The shipped file, against the names the real registers print.
REAL = Path(__file__).parent.parent / "payee_kinds.csv"


@pytest.mark.parametrize(
    "agency, name, kind",
    [
        ("cass_tx", "CASS COUNTY PAYROLL ACC", "payroll"),
        ("potter_tx", "SALARY DEPARTMENT HEAD", "payroll"),
        ("potter_tx", "SALARIES ASSISTANTS", "payroll"),
        ("potter_tx", "GROUP INSURANCE", "tax_benefit"),
        ("potter_tx", "RETIREMENT", "tax_benefit"),
        ("potter_tx", "SOCIAL SECURITY TAX", "tax_benefit"),
        ("potter_tx", "WORKERS COMPENSATION INSURANCE", "tax_benefit"),
        ("cass_tx", "CASS COUNTY TAX OFFICE", "government"),
        ("cass_tx", "CITY OF LINDEN", "government"),
        ("potter_tx", "WEBB COUNTY SHERIFF", "government"),
        ("potter_tx", "RANDALL COUNTY", "vendor"),  # ambiguous: left alone
        ("potter_tx", "POTTER SHERIFF DEPUTY ASSOCIATION", "vendor"),
        ("potter_tx", "AETNA LIFE INSURANCE COMPANY", "vendor"),
        ("cass_tx", "TEXAS ASSOCIATION OF CO", "vendor"),
        ("cass_tx", "H V CAVER", "vendor"),
    ],
)
def test_shipped_rules(agency, name, kind):
    assert payee_kind(read_rules(REAL), agency, name) == kind
