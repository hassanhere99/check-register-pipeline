from conftest import PDF, UA, Reply, index_page, index_source

from crp.crawl import file_links, sniff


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

    assert (summary.skipped, summary.fetched) == (1, 0)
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


def test_retry_after_is_honoured_and_capped(site, make_crawler):
    slept = []
    site.set("/index.html", index_page("/a.pdf", "/b.pdf"))
    site.routes["/a.pdf"] = [Reply(429, headers={"Retry-After": "7"}), Reply(200, PDF)]
    site.routes["/b.pdf"] = [Reply(503, headers={"Retry-After": "9999"}), Reply(200, PDF + b"b")]

    summary = make_crawler(sleep=slept.append).run([index_source(site)])

    assert summary.fetched == 2
    assert slept == [7.0, 60.0]
