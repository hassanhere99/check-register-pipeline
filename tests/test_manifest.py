from pathlib import Path

from crp.manifest import Manifest


def add(m, url, sha):
    return m.add(
        url=url, agency_id="a1", sha256=sha, content_type="pdf", size_bytes=1,
        etag=None, last_modified=None, raw_path=Path("x"),
    )  # fmt: skip


def test_same_url_and_hash_is_never_inserted_twice():
    m = Manifest(":memory:")
    assert add(m, "http://x/a.pdf", "h1") is True
    assert add(m, "http://x/a.pdf", "h1") is False
    assert m.con.execute("SELECT count(*) FROM files").fetchone()[0] == 1


def test_same_url_new_hash_keeps_both_rows():
    m = Manifest(":memory:")
    add(m, "http://x/a.pdf", "h1")
    add(m, "http://x/a.pdf", "h2")
    assert m.con.execute("SELECT count(*) FROM files").fetchone()[0] == 2


def test_stage_status_columns_start_null():
    m = Manifest(":memory:")
    add(m, "http://x/a.pdf", "h1")
    row = m.con.execute("SELECT extract_status, ocr_status, llm_status FROM files").fetchone()
    assert row == (None, None, None)
