"""Small helpers shared by the extraction tests."""

from . import make_pdfs as fx


def add_file(manifest, tmp_path, name, pages, url="http://x/register.pdf", agency="a1"):
    path = fx.write_pdf(tmp_path / name, pages)
    manifest.add(
        url=url, agency_id=agency, sha256="sha-" + name, content_type="pdf",
        size_bytes=1, etag=None, last_modified=None, raw_path=path,
    )  # fmt: skip
    return "sha-" + name


def count(manifest, table):
    return manifest.con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def status(manifest, sha, column="extract_status"):
    sql = f"SELECT {column} FROM files WHERE sha256 = ?"
    return manifest.con.execute(sql, [sha]).fetchone()[0]
