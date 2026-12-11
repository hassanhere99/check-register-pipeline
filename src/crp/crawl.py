"""Polite crawler: fetch each source, follow links to data files on index pages, save by hash."""

import codecs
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
    # Optional: force an extraction layout for this agency (see crp.extract.layouts). Empty
    # means detect it from each file's header.
    layout: str = ""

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
    skipped: int = 0  # robots.txt disallows it, or wrong kind of content
    robots_unreadable: int = 0  # robots.txt could not be read after retries, host not crawled
    failed: int = 0  # errors after retries, or any unexpected error on one URL
    offhost_links: int = 0  # file links on hosts not allowed for the source, not fetched

    def line(self) -> str:
        return (
            f"fetched={self.fetched} unchanged={self.unchanged} "
            f"new_versions={self.new_versions} skipped={self.skipped} "
            f"robots_unreadable={self.robots_unreadable} failed={self.failed} "
            f"offhost_links={self.offhost_links}"
        )


class Disallowed(Exception):
    pass


class RobotsUnreadable(Exception):
    """robots.txt could not be read (5xx, 429, network error, redirect loop): do not crawl."""


class RetryAfterTooLong(Exception):
    """The server asked us to wait longer than we are willing to. Give up until the next run."""

    def __init__(self, url: str, seconds: float):
        super().__init__(f"server asked to wait {seconds:g} s for {url}")
        self.seconds = seconds


class Retryable(Exception):
    """429 or 5xx. Worth another try."""

    def __init__(self, message: str, retry_after: float = 0):
        super().__init__(message)
        self.retry_after = retry_after


_HTML_MARKERS = (
    b"<!doctype html", b"<html", b"<head", b"<body", b"<a ", b"<div", b"<table",
    b"<p>", b"<script", b"<title", b"<!--",
)  # fmt: skip
_DELIMITERS = (",", ";", "\t", "|")
_SNIFF_BYTES = 2048


def _decode_head(chunk: bytes) -> str | None:
    """Decode the start of a file as text, or None. UTF-8 first (a character cut off at the
    end of the chunk is ignored), then cp1252 and latin-1, which government exports often use."""
    try:
        return codecs.getincrementaldecoder("utf-8")().decode(chunk, final=False)
    except UnicodeDecodeError:
        pass
    for enc in ("cp1252", "latin-1"):
        try:
            return chunk.decode(enc)
        except UnicodeDecodeError:
            pass
    return None


def _looks_delimited(text: str, truncated: bool) -> bool:
    """True if the first few (at least 2) non-empty lines split into the same number (>= 2) of
    fields."""
    if text.lstrip().startswith(("{", "[")):
        return False  # JSON
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if truncated and len(lines) > 1:
        lines = lines[:-1]  # the last line was probably cut off
    lines = lines[:5]
    if len(lines) < 2 and not truncated:
        return False  # one line of prose with a comma in it is not a table
    for delim in _DELIMITERS:
        try:
            counts = {len(row) for row in csv.reader(lines, delimiter=delim)}
        except csv.Error:
            continue
        if len(counts) == 1 and counts.pop() >= 2:
            return True
    return False


def sniff(data: bytes) -> str:
    """Real file type from the bytes: pdf, xlsx, zip, html, text (delimited) or unknown."""
    head = data[:_SNIFF_BYTES].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head.startswith(b"%PDF"):
        return "pdf"
    if head[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                return "xlsx" if "xl/workbook.xml" in z.namelist() else "zip"
        except zipfile.BadZipFile:
            return "unknown"
    low = head.lower()
    if any(marker in low for marker in _HTML_MARKERS):
        return "html"
    if b"\x00" in head or any(b < 9 or 13 < b < 32 for b in head):
        return "unknown"  # binary
    text = _decode_head(head)
    if text is not None and _looks_delimited(text, truncated=len(data) > _SNIFF_BYTES):
        return "text"
    return "unknown"


class _LinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs: list[str] = []
        self.base_href: str | None = None  # the first <base href> only

    def handle_starttag(self, tag, attrs):
        href = dict(attrs).get("href")
        if not href:
            return
        if tag == "a":
            self.hrefs.append(href)
        elif tag == "base" and self.base_href is None:
            self.base_href = href


def file_links(
    html: bytes, base_url: str, allowed_hosts: set[str] | None = None
) -> tuple[list[str], list[str]]:
    """Split the file links on a page into (followed, off-host), in page order, no repeats.

    base_url is the page's final URL. Links resolve against its <base href> if it has one.
    A link is followed only if its host is the page's own host or one of allowed_hosts.
    Links that cannot be parsed are skipped.
    """
    parser = _LinkParser()
    parser.feed(html.decode("utf-8", errors="replace"))
    hosts = {urlparse(base_url).netloc.lower()} | (allowed_hosts or set())
    base = base_url
    if parser.base_href:
        try:
            base = urljoin(base_url, parser.base_href.strip())
        except ValueError:
            log.warning("ignoring malformed <base href> %r on %s", parser.base_href, base_url)
    follow: dict[str, None] = {}
    offhost: dict[str, None] = {}
    for href in parser.hrefs:
        try:
            url = urldefrag(urljoin(base, href.strip()))[0]
            p = urlparse(url)
        except ValueError:
            log.warning("skipping unparsable link %r on %s", href, base_url)
            continue
        if p.scheme in ("http", "https") and p.path.lower().endswith(FILE_EXTENSIONS):
            (follow if p.netloc.lower() in hosts else offhost)[url] = None
    return list(follow), list(offhost)


def _retry_after(r: httpx.Response) -> float:
    """Seconds from a Retry-After of ASCII digits on 429/503. HTTP-date form is ignored."""
    if r.status_code not in (429, 503):
        return 0
    value = r.headers.get("retry-after", "").strip()
    return float(value) if value.isascii() and value.isdigit() else 0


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
        """True if robots.txt allows url. Raises RobotsUnreadable if the rules are unknown."""
        p = urlparse(url)
        origin = f"{p.scheme}://{p.netloc}"
        if origin not in self.robots:
            self.robots[origin] = self._load_robots(origin)
        rp = self.robots[origin]
        if rp is None:
            raise RobotsUnreadable(origin)
        return rp.can_fetch("check-register-pipeline", url)

    def _load_robots(self, origin: str) -> RobotFileParser | None:
        """Parsed rules, or None if robots.txt cannot be read (then the host is not crawled)."""
        url = origin + "/robots.txt"
        r = None
        try:
            # Up to 5 redirects, followed by hand so each hop is rate limited (RFC 9309).
            # Each hop is retried like any other request.
            for _ in range(ROBOTS_MAX_REDIRECTS + 1):
                r = self._fetch(url, {"User-Agent": self.user_agent})
                if r.status_code in REDIRECT_CODES and "location" in r.headers:
                    url = urljoin(url, r.headers["location"])
                    r = None
                    continue
                break
        except (Retryable, RetryAfterTooLong, httpx.HTTPError, ValueError) as e:
            log.warning("robots.txt for %s: %s", origin, e)
            return None
        if r is None or r.status_code in REDIRECT_CODES:
            return None  # redirect loop
        rp = RobotFileParser()
        if r.status_code == 200:
            rp.parse(r.text.splitlines())
        else:
            rp.parse([])  # other 4xx: no robots.txt, everything allowed (RFC 9309)
        return rp

    # ---- HTTP -------------------------------------------------------------

    def _request(self, url: str, headers: dict[str, str]) -> httpx.Response:
        self._wait_turn(urlparse(url).netloc.lower())
        r = self.client.get(url, headers=headers, follow_redirects=False)
        if r.status_code == 429 or r.status_code >= 500:
            wait = _retry_after(r)
            if wait > MAX_RETRY_AFTER:
                raise RetryAfterTooLong(url, wait)
            raise Retryable(f"HTTP {r.status_code} for {url}", wait)
        return r

    def _retry_wait(self, state) -> float:
        """Exponential backoff, or the server's Retry-After if that is longer."""
        backoff = wait_exponential(multiplier=self.backoff)(state)
        exc = state.outcome.exception()
        return max(backoff, getattr(exc, "retry_after", 0))

    def _fetch(self, url: str, headers: dict[str, str]) -> httpx.Response:
        """One GET with up to 3 tries on 429, 5xx and transport errors. No redirects."""
        return Retrying(
            stop=stop_after_attempt(3),
            wait=self._retry_wait,
            retry=retry_if_exception_type((Retryable, httpx.TransportError)),
            sleep=self.sleep,
            reraise=True,
        )(self._request, url, headers)

    def _get(
        self, url: str, etag: str | None, last_modified: str | None
    ) -> tuple[httpx.Response, str]:
        """GET following redirects by hand. Returns the response and the final URL."""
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
            r = self._fetch(url, headers)
            if r.status_code in REDIRECT_CODES and "location" in r.headers:
                url = urljoin(url, r.headers["location"])
                continue
            return r, url
        raise httpx.TooManyRedirects(f"too many redirects for {url}")

    # ---- crawl ------------------------------------------------------------

    def run(self, sources: list[Source]) -> Summary:
        for src in sources:
            log.info("source %s: %s", src.agency_id, src.url)
            expected = EXT_FOR_FORMAT.get(src.expected_format)  # None for html_index
            page = self._visit(src.url, src.agency_id, expected)
            if page is not None:
                body, final_url = page
                # Links resolve against where the page really ended up, and that host is
                # as good as the source's own host.
                hosts = src.allowed_hosts() | {urlparse(final_url).netloc.lower()}
                follow, offhost = file_links(body, final_url, hosts)
                for link in offhost:
                    host = urlparse(link).netloc
                    log.info("offhost link not followed (%s, add to file_hosts?): %s", host, link)
                self.summary.offhost_links += len(offhost)
                for link in follow:
                    self._visit(link, src.agency_id, Path(urlparse(link).path).suffix.lower())
        return self.summary

    def _visit(
        self, url: str, agency_id: str, expected_ext: str | None
    ) -> tuple[bytes, str] | None:
        """Fetch one URL. One bad URL never stops the run: any error is logged and counted."""
        try:
            return self._visit_one(url, agency_id, expected_ext)
        except Exception:
            log.exception("failed %s: unexpected error", url)
            self.summary.failed += 1
            return None

    def _visit_one(
        self, url: str, agency_id: str, expected_ext: str | None
    ) -> tuple[bytes, str] | None:
        """Record what happened. Returns (body, final URL) only for an index page."""
        s = self.summary
        try:
            etag, last_modified = self.manifest.validators(url)
            r, final_url = self._get(url, etag, last_modified)
        except Disallowed:
            log.warning("skip %s: disallowed by robots.txt", url)
            s.skipped += 1
            return None
        except RobotsUnreadable:
            log.warning("skip %s: robots.txt unreadable", url)
            s.robots_unreadable += 1
            return None
        except RetryAfterTooLong as e:
            log.error("failed %s: %s; giving up, the next run will try again", url, e)
            s.failed += 1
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
            return data, final_url  # index page: not stored, links are followed by the caller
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
