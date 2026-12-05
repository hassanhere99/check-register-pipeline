"""Polite crawler: fetch each source, follow links to data files on index pages, save by hash."""

import csv
import hashlib
import io
import logging
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx
from pydantic import BaseModel
from tenacity import Retrying, retry_if_exception_type, stop_after_attempt, wait_exponential

from crp.manifest import Manifest

log = logging.getLogger("crp.crawl")

FILE_EXTENSIONS = (".pdf", ".xlsx", ".csv")
# What the bytes must look like for each extension, and what we store the file as.
SNIFF_FOR_EXT = {".pdf": "pdf", ".xlsx": "xlsx", ".csv": "text"}
STORE_AS = {"pdf": "pdf", "xlsx": "xlsx", "text": "csv"}
EXT_FOR_FORMAT = {"pdf_text": ".pdf", "pdf_scanned": ".pdf", "xlsx": ".xlsx", "csv": ".csv"}
MAX_REDIRECTS = 3
ROBOTS_MAX_REDIRECTS = 5  # RFC 9309
MAX_RETRY_AFTER = 60.0
REDIRECT_CODES = (301, 302, 303, 307, 308)


class Source(BaseModel):
    agency_id: str
    agency_name: str
    state: str
    url: str
    expected_format: str  # pdf_text, pdf_scanned, xlsx, csv or html_index
    verified: str
    # Extra hosts (semicolon-separated, host[:port]) whose file links may be followed.
    file_hosts: str = ""

    def allowed_hosts(self) -> set[str]:
        hosts = {urlparse(self.url).netloc.lower()}
        hosts |= {h.strip().lower() for h in self.file_hosts.split(";") if h.strip()}
        return hosts


def read_sources(path: Path) -> list[Source]:
    with path.open(newline="") as f:
        return [Source(**row) for row in csv.DictReader(f)]


@dataclass
class Summary:
    fetched: int = 0  # new URL, stored
    unchanged: int = 0  # 304, or 200 with bytes we already hold
    new_versions: int = 0  # known URL, different bytes
    skipped: int = 0  # robots.txt, or wrong kind of content
    failed: int = 0  # errors after retries
    offhost_links: int = 0  # file links on hosts not allowed for the source, not fetched

    def line(self) -> str:
        return (
            f"fetched={self.fetched} unchanged={self.unchanged} "
            f"new_versions={self.new_versions} skipped={self.skipped} failed={self.failed} "
            f"offhost_links={self.offhost_links}"
        )


class Disallowed(Exception):
    pass


class Retryable(Exception):
    """429 or 5xx. Worth another try."""

    def __init__(self, message: str, retry_after: float = 0):
        super().__init__(message)
        self.retry_after = retry_after


def sniff(data: bytes) -> str:
    """Real file type from the bytes: pdf, xlsx, zip, html, text or unknown."""
    head = data[:2048].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head.startswith(b"%PDF"):
        return "pdf"
    if head[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                return "xlsx" if "xl/workbook.xml" in z.namelist() else "zip"
        except zipfile.BadZipFile:
            return "unknown"
    low = head.lower()
    if low.startswith(b"<!doctype html") or b"<html" in low or b"<head" in low:
        return "html"
    if b"\x00" not in data[:2048]:
        try:
            data[:2048].decode("utf-8")
            return "text"
        except UnicodeDecodeError:
            pass
    return "unknown"


class _LinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.hrefs.append(href)


def file_links(
    html: bytes, base_url: str, allowed_hosts: set[str] | None = None
) -> tuple[list[str], list[str]]:
    """Split the file links on a page into (followed, off-host), in page order, no repeats.

    A link is followed only if its host is the page's own host or one of allowed_hosts.
    """
    parser = _LinkParser()
    parser.feed(html.decode("utf-8", errors="replace"))
    hosts = {urlparse(base_url).netloc.lower()} | (allowed_hosts or set())
    follow: dict[str, None] = {}
    offhost: dict[str, None] = {}
    for href in parser.hrefs:
        url = urldefrag(urljoin(base_url, href.strip()))[0]
        p = urlparse(url)
        if p.scheme in ("http", "https") and p.path.lower().endswith(FILE_EXTENSIONS):
            (follow if p.netloc.lower() in hosts else offhost)[url] = None
    return list(follow), list(offhost)


def _retry_after(r: httpx.Response) -> float:
    """Seconds from a numeric Retry-After on 429/503, capped. HTTP-date form is ignored."""
    if r.status_code not in (429, 503):
        return 0
    value = r.headers.get("retry-after", "").strip()
    return min(float(value), MAX_RETRY_AFTER) if value.isdigit() else 0


class Crawler:
    def __init__(
        self,
        manifest: Manifest,
        raw_dir: Path,
        user_agent: str,
        *,
        delay: float = 2.0,
        backoff: float = 2.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        client: httpx.Client | None = None,
    ):
        self.manifest = manifest
        self.raw_dir = raw_dir
        self.user_agent = user_agent
        self.delay = delay  # injectable so tests do not wait
        self.backoff = backoff
        self.sleep = sleep
        self.clock = clock
        self.client = client or httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0))
        self.last_request: dict[str, float] = {}
        self.robots: dict[str, RobotFileParser] = {}
        self.summary = Summary()

    # ---- politeness -------------------------------------------------------

    def _wait_turn(self, host: str) -> None:
        last = self.last_request.get(host)
        if last is not None:
            wait = last + self.delay - self.clock()
            if wait > 0:
                self.sleep(wait)
        self.last_request[host] = self.clock()

    def _allowed(self, url: str) -> bool:
        p = urlparse(url)
        origin = f"{p.scheme}://{p.netloc}"
        if origin not in self.robots:
            self.robots[origin] = self._load_robots(origin)
        return self.robots[origin].can_fetch("check-register-pipeline", url)

    def _load_robots(self, origin: str) -> RobotFileParser:
        rp = RobotFileParser()
        url = origin + "/robots.txt"
        try:
            # Up to 5 redirects, followed by hand so each hop is rate limited (RFC 9309).
            for _ in range(ROBOTS_MAX_REDIRECTS + 1):
                self._wait_turn(urlparse(url).netloc.lower())
                r = self.client.get(
                    url, headers={"User-Agent": self.user_agent}, follow_redirects=False
                )
                if r.status_code in REDIRECT_CODES and "location" in r.headers:
                    url = urljoin(url, r.headers["location"])
                    continue
                break
            else:
                r = None  # still redirecting after 5 hops
        except httpx.HTTPError:
            r = None
        if r is None or r.status_code >= 500 or r.status_code in REDIRECT_CODES:
            rp.disallow_all = True  # cannot read the rules, so do not crawl
        elif r.status_code == 200:
            rp.parse(r.text.splitlines())
        else:
            rp.parse([])  # 4xx: no robots.txt, everything allowed
        return rp

    # ---- HTTP -------------------------------------------------------------

    def _request(self, url: str, headers: dict[str, str]) -> httpx.Response:
        self._wait_turn(urlparse(url).netloc.lower())
        r = self.client.get(url, headers=headers, follow_redirects=False)
        if r.status_code == 429 or r.status_code >= 500:
            raise Retryable(f"HTTP {r.status_code} for {url}", _retry_after(r))
        return r

    def _retry_wait(self, state) -> float:
        """Exponential backoff, or the server's Retry-After if that is longer."""
        backoff = wait_exponential(multiplier=self.backoff)(state)
        exc = state.outcome.exception()
        return max(backoff, getattr(exc, "retry_after", 0))

    def _get(self, url: str, etag: str | None, last_modified: str | None) -> httpx.Response:
        headers = {"User-Agent": self.user_agent}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        # Redirects are followed by hand so every hop is checked against robots.txt
        # and rate limited like any other request.
        for _ in range(MAX_REDIRECTS + 1):
            if not self._allowed(url):
                raise Disallowed(url)
            r = Retrying(
                stop=stop_after_attempt(3),
                wait=self._retry_wait,
                retry=retry_if_exception_type((Retryable, httpx.TransportError)),
                sleep=self.sleep,
                reraise=True,
            )(self._request, url, headers)
            if r.status_code in REDIRECT_CODES and "location" in r.headers:
                url = urljoin(url, r.headers["location"])
                continue
            return r
        raise httpx.TooManyRedirects(f"too many redirects for {url}")

    # ---- crawl ------------------------------------------------------------

    def run(self, sources: list[Source]) -> Summary:
        for src in sources:
            log.info("source %s: %s", src.agency_id, src.url)
            expected = EXT_FOR_FORMAT.get(src.expected_format)  # None for html_index
            body = self._visit(src.url, src.agency_id, expected)
            if body is not None:
                follow, offhost = file_links(body, src.url, src.allowed_hosts())
                for link in offhost:
                    host = urlparse(link).netloc
                    log.info("offhost link not followed (%s, add to file_hosts?): %s", host, link)
                self.summary.offhost_links += len(offhost)
                for link in follow:
                    self._visit(link, src.agency_id, Path(urlparse(link).path).suffix.lower())
        return self.summary

    def _visit(self, url: str, agency_id: str, expected_ext: str | None) -> bytes | None:
        """Fetch one URL and record what happened. Returns the body only for an index page."""
        s = self.summary
        try:
            etag, last_modified = self.manifest.validators(url)
            r = self._get(url, etag, last_modified)
        except Disallowed:
            log.warning("skip %s: disallowed by robots.txt", url)
            s.skipped += 1
            return None
        except (Retryable, httpx.HTTPError) as e:
            log.error("failed %s: %s", url, e)
            s.failed += 1
            return None

        if r.status_code == 304:
            s.unchanged += 1
            return None
        if r.status_code != 200:
            log.error("failed %s: HTTP %s", url, r.status_code)
            s.failed += 1
            return None

        data = r.content
        kind = sniff(data)
        if kind == "html" and expected_ext is None:
            return data  # index page: not stored, links are followed by the caller
        wanted = SNIFF_FOR_EXT.get(expected_ext) if expected_ext else None
        if kind not in STORE_AS or (wanted and kind != wanted):
            log.warning("skip %s: expected %s, got %s", url, expected_ext or "a data file", kind)
            s.skipped += 1
            return None

        digest = hashlib.sha256(data).hexdigest()
        if self.manifest.has(url, digest):
            s.unchanged += 1
            return None
        known = self.manifest.known_url(url)
        path = self._save(agency_id, digest, STORE_AS[kind], data)
        self.manifest.add(
            url=url, agency_id=agency_id, sha256=digest, content_type=kind, size_bytes=len(data),
            etag=r.headers.get("etag"), last_modified=r.headers.get("last-modified"),
            raw_path=path,
        )  # fmt: skip
        if known:
            s.new_versions += 1
            log.info("new version %s", url)
        else:
            s.fetched += 1
            log.info("fetched %s", url)
        return None

    def _save(self, agency_id: str, digest: str, ext: str, data: bytes) -> Path:
        path = self.raw_dir / agency_id / f"{digest}.{ext}"
        if not path.exists():  # same bytes, same name: never rewrite a raw file
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".part")
            tmp.write_bytes(data)
            tmp.rename(path)
        return path
