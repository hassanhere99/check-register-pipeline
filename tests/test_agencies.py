from pathlib import Path

from crp.agencies import check_agencies, read_agencies


def write(tmp_path, text):
    p = tmp_path / "agencies.csv"
    p.write_text("agency_id,name,aliases\n" + text)
    return p


def test_aliases_are_split_on_semicolons(tmp_path):
    [a] = read_agencies(write(tmp_path, "a1,Alpha County,Alpha Co; Alpha County TX;\n"))
    assert a["aliases"] == ["Alpha Co", "Alpha County TX"]


def test_a_good_master_has_no_problems(tmp_path):
    ags = read_agencies(write(tmp_path, "a1,Alpha County,Alpha Co\na2,Beta ISD,\n"))
    assert check_agencies(ags, {"a1", "a2"}, {"a1"}) == []


def test_duplicate_ids(tmp_path):
    ags = read_agencies(write(tmp_path, "a1,Alpha,\na1,Beta,\n"))
    assert any("duplicate agency_id 'a1'" in p for p in check_agencies(ags, set(), set()))


def test_missing_id_and_name(tmp_path):
    ags = read_agencies(write(tmp_path, ",Alpha,\na2,,\n"))
    problems = check_agencies(ags, set(), set())
    assert any("no agency_id" in p for p in problems)
    assert any("'a2' has no name" in p for p in problems)


def test_alias_shared_by_two_agencies(tmp_path):
    ags = read_agencies(write(tmp_path, "a1,Alpha,Springfield\na2,Beta,springfield\n"))
    assert any("several agencies" in p for p in check_agencies(ags, set(), set()))


def test_source_agency_missing_from_master(tmp_path):
    ags = read_agencies(write(tmp_path, "a1,Alpha,\n"))
    problems = check_agencies(ags, {"a1", "a9"}, set())
    assert problems == ["sources.csv uses agency_id 'a9', not in agencies.csv"]


def test_rows_final_agency_missing_from_master(tmp_path):
    ags = read_agencies(write(tmp_path, "a1,Alpha,\n"))
    problems = check_agencies(ags, set(), {"a1", "zz"})
    assert problems == ["rows_final has agency_id 'zz', not in agencies.csv"]


def test_the_real_master_matches_the_real_sources():
    from crp.crawl import read_sources

    root = Path(__file__).parent.parent
    ags = read_agencies(root / "agencies.csv")
    ids = {s.agency_id for s in read_sources(root / "sources.csv")}
    assert check_agencies(ags, ids, set()) == []
