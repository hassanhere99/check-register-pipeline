"""A tiny local HTTP server. Tests never touch a real site."""

import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from crp.crawl import Crawler, Source
from crp.manifest import Manifest

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF"
UA = "check-register-pipeline (learning project; test@example.com)"


@dataclass
class Reply:
    status: int = 200
    body: bytes = b""
    headers: dict = field(default_factory=dict)


class MockSite:
    """Maps path -> Reply, or a list of Replies served in order (the last one repeats)."""

    def __init__(self):
        self.routes: dict[str, Reply | list[Reply]] = {}
        self.hits: list[tuple[str, dict]] = []  # (path, request headers)
        self.base = ""

    def set(self, path, body=b"", status=200, **headers):
        self.routes[path] = Reply(status, body, headers)

    def hit_paths(self):
        return [p for p, _ in self.hits]


def start_site():
    site = MockSite()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            site.hits.append((self.path, dict(self.headers)))
            route = site.routes.get(self.path)
            if route is None:
                reply = Reply(404, b"not found")
            elif isinstance(route, list):
                reply = route.pop(0) if len(route) > 1 else route[0]
            else:
                reply = route
            etag = reply.headers.get("ETag")
            if etag and self.headers.get("If-None-Match") == etag:
                reply = Reply(304)
            self.send_response(reply.status)
            for k, v in reply.headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(reply.body)))
            self.end_headers()
            self.wfile.write(reply.body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    site.base = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return site, server


@pytest.fixture
def site():
    site, server = start_site()
    yield site
    server.shutdown()


@pytest.fixture
def site2():
    """A second host (different port) for cross-host tests."""
    site, server = start_site()
    yield site
    server.shutdown()


@pytest.fixture
def manifest():
    m = Manifest(":memory:")
    yield m
    m.close()


@pytest.fixture
def make_crawler(manifest, tmp_path):
    def make(**kwargs):
        kwargs.setdefault("delay", 0)
        kwargs.setdefault("backoff", 0)
        return Crawler(manifest, tmp_path / "raw", UA, **kwargs)

    return make


def index_source(site, path="/index.html", file_hosts=""):
    return Source(
        agency_id="a1", agency_name="Agency One", state="XX", url=site.base + path,
        expected_format="html_index", verified="no", file_hosts=file_hosts,
    )  # fmt: skip


def index_page(*links: str) -> bytes:
    return (
        "<html><body>" + "".join(f'<a href="{x}">f</a>' for x in links) + "</body></html>"
    ).encode()
