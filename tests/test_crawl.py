import hashlib

import httpx
import pytest
from conftest import PDF, UA, Reply, index_page, index_source

from crp.crawl import Crawler, Source, _retry_after, file_links, sniff


def test_second_crawl_downloads_nothing(site, make_crawler, manifest):
    site.set("/index.html", index_page("/a.pdf", "/b.pdf"))
    site.set("/a.pdf", PDF, **{"ETag": '"v1"'})
    site.set("/b.pdf", PDF + b"b")  # no validators: the server resends the bytes

    first = make_crawler().run([index_source(site)])
    assert first.fetched == 2

    second = make_crawler().run([index_source(site)])
    assert (second.fetched, second.new_versions, second.unchanged) == (0, 0, 2)
    assert manifest.con.execute("SELECT count(*) FROM files").fetchone()[0] == 2
    # a.pdf was revalidated with its ETag, so it came back as a 304
    last_a = [h for p, h in site.hits if p == "/a.pdf"][-1]
    assert last_a["If-None-Match"] == '"v1"'


def test_reupload_with_different_bytes_is_a_new_version(site, make_crawler, manifest, tmp_path):
    site.set("/index.html", index_page("/a.pdf"))
    site.set("/a.pdf", PDF)
    make_crawler().run([index_source(site)])

    site.set("/a.pdf", PDF + b" corrected")
    summary = make_crawler().run([index_source(site)])

    assert (summary.fetched, summary.new_versions) == (0, 1)
    assert manifest.con.execute("SELECT count(*) FROM files").fetchone()[0] == 2
    assert len(list((tmp_path / "raw" / "a1").glob("*.pdf"))) == 2  # old copy kept


def test_robots_disallow_is_respected(site, make_crawler, manifest):
    site.set("/robots.txt", b"User-agent: *\nDisallow: /private/\n")
    site.set("/index.html", index_page("/private/a.pdf", "/public/b.pdf"))
    site.set("/private/a.pdf", PDF)
    site.set("/public/b.pdf", PDF)

    summary = make_crawler().run([index_source(site)])

    assert (summary.fetched, summary.skipped) == (1, 1)
    assert "/private/a.pdf" not in site.hit_paths()


def test_503_then_200_is_retried(site, make_crawler):
    site.set("/index.html", index_page("/a.pdf"))
    site.routes["/a.pdf"] = [Reply(503, b"busy"), Reply(200, PDF)]

    summary = make_crawler().run([index_source(site)])

    assert (summary.fetched, summary.failed) == (1, 0)
    assert site.hit_paths().count("/a.pdf") == 2


def test_gives_up_after_three_tries(site, make_crawler):
    site.set("/index.html", index_page("/a.pdf"))
    site.set("/a.pdf", b"busy", status=503)

    summary = make_crawler().run([index_source(site)])

    assert summary.failed == 1
    assert site.hit_paths().count("/a.pdf") == 3


def test_html_error_page_at_pdf_url_is_skipped(site, make_crawler, manifest):
    site.set("/index.html", index_page("/a.pdf"))
    site.set("/a.pdf", b"<!DOCTYPE html><html><body>Please log in</body></html>")

    summary = make_crawler().run([index_source(site)])

    assert (summary.skipped, summary.fetched) == (1, 0)
    assert manifest.con.execute("SELECT count(*) FROM files").fetchone()[0] == 0


def test_rate_limit_delay_is_applied(site, make_crawler):
    now = [0.0]
    slept = []

    def sleep(s):
        slept.append(s)
        now[0] += s

    site.set("/index.html", index_page("/a.pdf", "/b.pdf"))
    site.set("/a.pdf", PDF)
    site.set("/b.pdf", PDF + b"b")

    make_crawler(delay=2.0, sleep=sleep, clock=lambda: now[0]).run([index_source(site)])

    # robots.txt, index, a.pdf, b.pdf: four requests to one host, three gaps of 2 seconds
    assert slept == [2.0, 2.0, 2.0]


def test_user_agent_is_sent(site, make_crawler):
    site.set("/index.html", index_page())
    make_crawler().run([index_source(site)])
    assert {h["User-Agent"] for _, h in site.hits} == {UA}


def test_sniff_uses_bytes_not_names():
    assert sniff(b"%PDF-1.7 ...") == "pdf"
    assert sniff(b"  \n<!DOCTYPE html><html>") == "html"
    assert sniff(b"date,payee,amount\n2024-01-01,ACME,10\n") == "text"
    assert sniff(b"\x00\x01\x02\xff") == "unknown"


def test_file_links_same_host_and_data_files_only():
    html = b"""
      <a href="/a.pdf">a</a> <a href="b.XLSX">b</a> <a href="/a.pdf#page=2">dup</a>
      <a href="/about">page</a> <a href="https://other.example/c.pdf">offsite</a>
      <a href="mailto:x@y.z">mail</a> <a href="/d.csv">d</a>
    """
    links, offhost = file_links(html, "http://site.test/reports/index.html")
    assert offhost == ["https://other.example/c.pdf"]
    assert links == [
        "http://site.test/a.pdf",
        "http://site.test/reports/b.XLSX",
        "http://site.test/d.csv",
    ]


def test_robots_behind_a_redirect_is_followed(site, make_crawler):
    site.routes["/robots.txt"] = Reply(301, headers={"Location": "/real-robots.txt"})
    site.set("/real-robots.txt", b"User-agent: *\nDisallow: /private/\n")
    site.set("/index.html", index_page("/private/a.pdf"))
    site.set("/private/a.pdf", PDF)

    summary = make_crawler().run([index_source(site)])

    assert (summary.skipped, summary.fetched) == (1, 0)
    assert "/private/a.pdf" not in site.hit_paths()


def test_robots_redirect_loop_means_disallowed(site, make_crawler):
    site.routes["/robots.txt"] = Reply(301, headers={"Location": "/robots.txt"})
    site.set("/index.html", index_page("/a.pdf"))
    site.set("/a.pdf", PDF)

    summary = make_crawler().run([index_source(site)])

    assert (summary.robots_unreadable, summary.skipped, summary.fetched) == (1, 0, 0)
    assert "/a.pdf" not in site.hit_paths()
    assert site.hit_paths().count("/robots.txt") == 6  # first request plus 5 redirects


def test_offhost_file_link_is_counted_and_not_fetched(site, site2, make_crawler):
    site.set("/index.html", index_page(f"{site2.base}/docs/a.pdf"))
    site2.set("/docs/a.pdf", PDF)

    summary = make_crawler().run([index_source(site)])

    assert (summary.offhost_links, summary.fetched) == (1, 0)
    assert site2.hits == []


def test_file_hosts_allows_a_second_host_with_robots_and_delay(site, site2, make_crawler):
    now = [0.0]
    slept = []

    def sleep(s):
        slept.append(s)
        now[0] += s

    site.set("/index.html", index_page(f"{site2.base}/docs/a.pdf", f"{site2.base}/docs/b.pdf"))
    site2.set("/robots.txt", b"User-agent: *\nDisallow: /docs/b.pdf\n")
    site2.set("/docs/a.pdf", PDF)
    site2.set("/docs/b.pdf", PDF + b"b")
    host2 = site2.base.removeprefix("http://")

    crawler = make_crawler(delay=2.0, sleep=sleep, clock=lambda: now[0])
    summary = crawler.run([index_source(site, file_hosts=host2)])

    assert (summary.fetched, summary.skipped, summary.offhost_links) == (1, 1, 0)
    assert "/docs/b.pdf" not in site2.hit_paths()  # host 2's robots.txt was read
    # one 2 s gap on host 1 (robots, index) and one on host 2 (robots, a.pdf)
    assert slept == [2.0, 2.0]


def test_retry_after_is_honoured(site, make_crawler):
    slept = []
    site.set("/index.html", index_page("/a.pdf"))
    site.routes["/a.pdf"] = [Reply(429, headers={"Retry-After": "7"}), Reply(200, PDF)]

    summary = make_crawler(sleep=slept.append).run([index_source(site)])

    assert summary.fetched == 1
    assert slept == [7.0]


def test_wait_is_the_longer_of_retry_after_and_backoff(site, make_crawler):
    slept = []
    site.set("/index.html", index_page("/a.pdf"))
    site.routes["/a.pdf"] = [Reply(503, headers={"Retry-After": "3"}), Reply(200, PDF)]

    make_crawler(backoff=10, sleep=slept.append).run([index_source(site)])

    assert slept == [10.0]


def test_retry_after_over_60_seconds_gives_up_at_once(site, make_crawler):
    slept = []
    site.set("/index.html", index_page("/a.pdf", "/b.pdf"))
    site.set("/a.pdf", b"busy", status=503, **{"Retry-After": "9999"})
    site.set("/b.pdf", PDF)

    summary = make_crawler(sleep=slept.append).run([index_source(site)])

    assert (summary.failed, summary.fetched) == (1, 1)  # b.pdf still fetched
    assert site.hit_paths().count("/a.pdf") == 1
    assert slept == []


def test_retry_after_of_exactly_60_is_waited(site, make_crawler):
    slept = []
    site.set("/index.html", index_page("/a.pdf"))
    site.routes["/a.pdf"] = [Reply(429, headers={"Retry-After": "60"}), Reply(200, PDF)]

    summary = make_crawler(sleep=slept.append).run([index_source(site)])

    assert summary.fetched == 1
    assert slept == [60.0]


def test_weird_retry_after_values_are_ignored():
    def r(value):
        return httpx.Response(429, headers=[(b"retry-after", value)])

    assert _retry_after(r(b"\xb2")) == 0  # superscript two: str.isdigit() is True, float() fails
    assert _retry_after(r("\u0663".encode())) == 0  # Arabic-Indic digit
    assert _retry_after(r(b"Wed, 21 Oct 2026 07:28:00 GMT")) == 0
    assert _retry_after(r(b"12")) == 12


def test_weird_retry_after_does_not_kill_the_run(site, make_crawler):
    site.set("/index.html", index_page("/a.pdf", "/b.pdf"))
    site.routes["/a.pdf"] = [Reply(429, headers={"Retry-After": "\xb2"}), Reply(200, PDF)]
    site.set("/b.pdf", PDF + b"b")

    summary = make_crawler().run([index_source(site)])

    assert (summary.fetched, summary.failed) == (2, 0)


# ---- redirects and link base ----------------------------------------------------------


def test_index_redirect_resolves_relative_links_against_final_url(site, make_crawler):
    site.routes["/old"] = Reply(301, headers={"Location": "/dir/"})
    site.set("/dir/", index_page("a.pdf"))
    site.set("/dir/a.pdf", PDF)

    summary = make_crawler().run([index_source(site, "/old")])

    assert (summary.fetched, summary.offhost_links) == (1, 0)
    assert "/dir/a.pdf" in site.hit_paths()
    assert "/a.pdf" not in site.hit_paths()


def test_index_redirect_to_another_host_keeps_links_followable(site, site2, make_crawler):
    site.routes["/index.html"] = Reply(301, headers={"Location": site2.base + "/real/index.html"})
    site2.set("/real/index.html", index_page("/a.pdf", f"{site2.base}/b.pdf"))
    site2.set("/a.pdf", PDF)
    site2.set("/b.pdf", PDF + b"b")

    summary = make_crawler().run([index_source(site)])

    assert (summary.fetched, summary.offhost_links) == (2, 0)


def test_base_href_is_respected(site, make_crawler):
    site.set(
        "/index.html",
        b'<html><head><base href="/files/"></head><body><a href="a.pdf">a</a></body></html>',
    )
    site.set("/files/a.pdf", PDF)

    summary = make_crawler().run([index_source(site)])

    assert summary.fetched == 1
    assert "/files/a.pdf" in site.hit_paths()


def test_only_the_first_base_href_counts_and_it_is_relative_to_the_page():
    html = b'<base href="files/"><base href="/other/"><a href="a.pdf">a</a>'
    links, _ = file_links(html, "http://site.test/reports/index.html")
    assert links == ["http://site.test/reports/files/a.pdf"]


# ---- sniffing -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "page",
    [
        b"<body>Not found</body>",
        b"  <DIV class=err>Sorry, nothing here, try again</div>",
        b"<table><tr><td>a</td><td>b</td></tr></table>",
        b"<p>Gone; moved, sorry</p>",
        b"<!-- cached --> Not found, sorry",
        b'<script>location="/login"</script>',
        b"<TITLE>Error</TITLE>",
        b'Error <a href="/x">go back</a>',
    ],
)
def test_sniff_finds_html_without_doctype(page):
    assert sniff(page) == "html"


def test_sniff_text_must_look_delimited():
    assert sniff(b"Sorry, nothing here") == "unknown"  # one comma is not a table
    assert sniff(b"Page not found.\nPlease try again.\n") == "unknown"
    assert sniff(b"a,b,c\n1,2\n3,4,5,6\n") == "unknown"  # ragged
    assert sniff(b"") == "unknown"


@pytest.mark.parametrize("delim", [",", ";", "\t", "|"])
def test_sniff_accepts_each_delimiter(delim):
    row = delim.join(["2024-01-01", "ACME", "10"])
    assert sniff(("date" + delim + "payee" + delim + "amount\n" + row + "\n").encode()) == "text"


def test_sniff_accepts_quoted_commas():
    assert sniff(b'payee,amount\n"Smith, John",10\n"Doe, Jane",20\n') == "text"


@pytest.mark.parametrize("doc", [b'{"a": 1, "b": 2}', b"[1, 2, 3]\n[4, 5, 6]", b'  {"a,b": "c,d"}'])
def test_sniff_rejects_json(doc):
    assert sniff(doc) == "unknown"


def test_sniff_utf8_character_cut_at_byte_2048_is_still_text():
    data = b"a,b\n" * 510 + b"a,xxxxx" + "\u00e9".encode() + b"\n" + b"a,b\n" * 50
    assert data[2047:2049] == "\u00e9".encode()  # the character straddles the cut
    assert sniff(data) == "text"


def test_sniff_accepts_cp1252_and_latin1():
    assert sniff(b"payee,amount\ncaf\xe9,10\nna\xefve,20\n") == "text"  # valid cp1252
    assert sniff(b"payee,amount\nx\x81,10\n") == "text"  # 0x81 is undefined in cp1252
    assert sniff(b"\x00a,b\n1,2\n") == "unknown"  # NUL bytes mean binary


def test_text_soft_404_at_csv_url_is_skipped(site, make_crawler, manifest):
    site.set("/index.html", index_page("/a.csv", "/b.csv"))
    site.set("/a.csv", b"Sorry, we could not find that page.\nTry the home page.\n")
    site.set("/b.csv", b"payee;amount\ncaf\xe9;10\n")

    summary = make_crawler().run([index_source(site)])

    assert (summary.skipped, summary.fetched) == (1, 1)
    assert manifest.con.execute("SELECT count(*) FROM files").fetchone()[0] == 1


# ---- robots.txt errors ----------------------------------------------------------------


def test_robots_5xx_is_retried_then_unreadable(site, make_crawler):
    site.set("/robots.txt", b"oops", status=503)
    site.set("/index.html", index_page("/a.pdf"))

    summary = make_crawler().run([index_source(site)])

    assert (summary.robots_unreadable, summary.skipped, summary.failed) == (1, 0, 0)
    assert site.hit_paths() == ["/robots.txt"] * 3  # same 3-try policy, nothing else fetched


def test_robots_429_is_treated_like_5xx(site, make_crawler):
    site.set("/robots.txt", b"slow down", status=429)
    site.set("/index.html", index_page("/a.pdf"))

    summary = make_crawler().run([index_source(site)])

    assert (summary.robots_unreadable, summary.skipped) == (1, 0)
    assert site.hit_paths().count("/robots.txt") == 3
    assert "/index.html" not in site.hit_paths()


def test_robots_that_recovers_on_retry_is_used(site, make_crawler):
    site.routes["/robots.txt"] = [
        Reply(429, headers={"Retry-After": "1"}),
        Reply(200, b"User-agent: *\nDisallow: /private/\n"),
    ]
    site.set("/index.html", index_page("/private/a.pdf", "/b.pdf"))
    site.set("/b.pdf", PDF)

    summary = make_crawler().run([index_source(site)])

    assert (summary.fetched, summary.skipped, summary.robots_unreadable) == (1, 1, 0)


@pytest.mark.parametrize("status", [401, 403, 404, 410])
def test_robots_4xx_means_allow_all(site, make_crawler, status):
    site.set("/robots.txt", b"nope", status=status)
    site.set("/index.html", index_page("/a.pdf"))
    site.set("/a.pdf", PDF)

    summary = make_crawler().run([index_source(site)])

    assert (summary.fetched, summary.skipped, summary.robots_unreadable) == (1, 0, 0)
    assert site.hit_paths().count("/robots.txt") == 1  # a 4xx is final, no retry


def test_robots_unreadable_is_in_the_summary_line():
    from crp.crawl import Summary

    assert "robots_unreadable=2" in Summary(robots_unreadable=2).line()


# ---- transport errors (no server: an httpx mock transport) ----------------------------


def mock_crawler(manifest, tmp_path, handler, **kw):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return Crawler(manifest, tmp_path / "raw", UA, delay=0, backoff=0, client=client, **kw)


def csv_source(url="http://site.test/a.pdf"):
    return Source(
        agency_id="a1", agency_name="A", state="XX", url=url, expected_format="pdf_text",
        verified="no",
    )  # fmt: skip


def test_transport_error_is_retried(manifest, tmp_path):
    calls = []

    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("reset", request=request)
        return httpx.Response(200, content=PDF)

    summary = mock_crawler(manifest, tmp_path, handler).run([csv_source()])

    assert (summary.fetched, summary.failed) == (1, 0)
    assert len(calls) == 2


def test_robots_transport_error_is_retried_then_unreadable(manifest, tmp_path):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        raise httpx.ConnectTimeout("slow", request=request)

    summary = mock_crawler(manifest, tmp_path, handler).run([csv_source()])

    assert (summary.robots_unreadable, summary.failed) == (1, 0)
    assert calls == ["/robots.txt"] * 3


# ---- crash isolation ------------------------------------------------------------------


def test_malformed_href_is_skipped_in_extraction():
    html = b'<a href="http://[bad/a.pdf">x</a><a href="/ok.pdf">y</a>'
    links, offhost = file_links(html, "http://site.test/index.html")
    assert links == ["http://site.test/ok.pdf"]
    assert offhost == []


def test_malformed_href_does_not_kill_the_run(site, make_crawler):
    site.set("/index.html", index_page("http://[bad/a.pdf", "/ok.pdf"))
    site.set("/ok.pdf", PDF)

    summary = make_crawler().run([index_source(site)])

    assert (summary.fetched, summary.failed) == (1, 0)


def test_malformed_location_fails_one_url_only(site, make_crawler):
    site.set("/index.html", index_page("/a.pdf", "/b.pdf"))
    site.routes["/a.pdf"] = Reply(302, headers={"Location": "http://[bad/x"})
    site.set("/b.pdf", PDF)

    summary = make_crawler().run([index_source(site)])

    assert (summary.failed, summary.fetched) == (1, 1)


def test_unexpected_error_on_one_url_is_counted_and_the_run_continues(
    site, make_crawler, monkeypatch
):
    site.set("/index.html", index_page("/a.pdf", "/b.pdf"))
    site.set("/a.pdf", PDF)
    site.set("/b.pdf", PDF + b"b")
    crawler = make_crawler()
    real_save = crawler._save

    def flaky_save(agency_id, digest, ext, data):
        if data == PDF:
            raise OSError("disk full")
        return real_save(agency_id, digest, ext, data)

    monkeypatch.setattr(crawler, "_save", flaky_save)

    summary = crawler.run([index_source(site)])

    assert (summary.failed, summary.fetched) == (1, 1)


# ---- plain HTTP behaviour -------------------------------------------------------------


def test_404_fails_at_once_without_retry(site, make_crawler):
    site.set("/index.html", index_page("/missing.pdf"))

    summary = make_crawler().run([index_source(site)])

    assert summary.failed == 1
    assert site.hit_paths().count("/missing.pdf") == 1


def test_last_modified_only_revalidation_sends_if_modified_since(site, make_crawler):
    site.set("/index.html", index_page("/a.pdf"))
    site.set("/a.pdf", PDF, **{"Last-Modified": "Mon, 01 Jan 2024 00:00:00 GMT"})
    make_crawler().run([index_source(site)])

    second = make_crawler().run([index_source(site)])

    last = [h for p, h in site.hits if p == "/a.pdf"][-1]
    assert last["If-Modified-Since"] == "Mon, 01 Jan 2024 00:00:00 GMT"
    assert "If-None-Match" not in last
    assert (second.fetched, second.unchanged) == (0, 1)  # same bytes, nothing new stored


def test_raw_file_is_written_at_hash_path_with_exact_bytes(site, make_crawler, tmp_path):
    site.set("/index.html", index_page("/a.pdf"))
    site.set("/a.pdf", PDF)

    make_crawler().run([index_source(site)])

    path = tmp_path / "raw" / "a1" / f"{hashlib.sha256(PDF).hexdigest()}.pdf"
    assert path.read_bytes() == PDF
    assert list((tmp_path / "raw").rglob("*.part")) == []
    assert [p.name for p in (tmp_path / "raw" / "a1").iterdir()] == [path.name]
