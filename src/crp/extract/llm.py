"""Extraction with a language model, one provider at a time (decisions 38 to 40).

A provider (Anthropic, Ollama, or an OpenAI-style server) turns one page or one chunk of lines
into JSON rows. Everything else is shared and does not trust the model:

- A page with a text layer is sent as its lines (the word-position lines the text method uses),
  at most `max_lines` per call. Only a page without text is sent as an image, and only to a
  model that can read images. Otherwise the page is left unread.
- Every row is validated with the same pydantic model as the other methods.
- On a text page a row is kept only if its check number, amount and date are all printed on one
  source line. Anything else is rejected as "not found on page".
- The printed total is never asked of the model.

The anthropic package belongs to the `anthropic` extra and is imported only by AnthropicProvider.
"""

import base64
import io
import json
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Protocol

import httpx
import pdfplumber
from pydantic import ValidationError
from tenacity import (
    RetryCallState,
    Retrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from crp.config import Settings
from crp.extract.layouts import Line
from crp.extract.money import DATE_FORM, MONEY, MoneyError, parse_date, parse_money
from crp.extract.text_pdf import (
    VOID_REASON,
    FileResult,
    _Draft,
    drafts_to_rows,
    generic_total_rank,
    is_scanned,
    page_lines,
)
from crp.models import ExtractedRow, RejectedRow
from crp.staging import LlmCall

METHOD = "llm"
MAX_ATTEMPTS = 3
MAX_RETRY_AFTER = 60.0  # seconds: a server asking for longer is treated like any other wait
STOP_AFTER_FAILED_PAGES = 3  # pages in a row lost to API errors: the service is down, stop
TOOL_NAME = "record_rows"

SYSTEM = (
    "You read part of a page of a US local government check register and record its payment "
    "rows. Copy each value exactly as printed. Do not correct, infer or add anything. "
    "One row per payment line. Give the date as YYYY-MM-DD, the amount as a plain decimal "
    "string with a minus sign if the register shows it as negative (no $ or commas), and the "
    "check number as printed (empty if none). Set void to true for a line marked void. "
    "Skip headers, footers and totals. If there are no payment rows, return an empty list."
)
IMAGE_PROMPT = "Record the payment rows on this register page."

# No description field: the model does not need it and every field costs output tokens.
SCHEMA = {
    "type": "object",
    "properties": {
        "rows": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "date": {"type": "string", "description": "YYYY-MM-DD"},
                    "check_number": {"type": "string"},
                    "vendor_name": {"type": "string"},
                    "amount": {"type": "string", "description": "e.g. 1234.56 or -75.50"},
                    "void": {"type": "boolean"},
                },
                "required": ["date", "check_number", "vendor_name", "amount", "void"],
            },
        }
    },
    "required": ["rows"],
}


# ---- the provider interface -----------------------------------------------------------------


@dataclass
class PageInput:
    page: int
    text: str | None  # the page's lines (one chunk of them), or None for an image page
    image_png: bytes | None


@dataclass
class ProviderReply:
    data: object | None  # the parsed JSON answer, None if there was none or it was not JSON
    input_tokens: int | None
    output_tokens: int | None
    truncated: bool  # the reply was cut off by the token limit
    model: str


class RetryableError(Exception):
    """Rate limit, 5xx, timeout or dropped connection. Trying again may work."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class ProviderError(Exception):
    """The service refused the request (bad key, bad model, bad request). Retrying will not help."""


class LlmProvider(Protocol):
    name: str
    model: str
    supports_images: bool

    def complete(self, system: str, page: PageInput, schema: dict) -> ProviderReply: ...


def _retry_after(headers) -> float | None:
    """A numeric Retry-After, capped. An HTTP date or junk gives None."""
    try:
        value = float(headers.get("retry-after", ""))
    except (TypeError, ValueError):
        return None
    return min(max(value, 0.0), MAX_RETRY_AFTER)


def _b64(png: bytes) -> str:
    return base64.standard_b64encode(png).decode()


def _json_content(content) -> object | None:
    if not isinstance(content, str):
        return None
    try:
        return json.loads(content)
    except ValueError:
        return None


def _http_post(client: httpx.Client, url: str, **kwargs) -> dict:
    """POST and decode, mapping failures to RetryableError or ProviderError."""
    try:
        resp = client.post(url, **kwargs)
    except httpx.TimeoutException as e:
        raise RetryableError(f"timeout: {type(e).__name__}") from e
    except httpx.TransportError as e:
        raise RetryableError(f"connection error: {e}") from e
    if resp.status_code == 429 or resp.status_code >= 500:
        raise RetryableError(
            f"HTTP {resp.status_code}: {resp.text[:200]}", _retry_after(resp.headers)
        )
    if resp.status_code >= 400:
        raise ProviderError(f"HTTP {resp.status_code}: {resp.text[:300]}")
    try:
        body = resp.json()
    except ValueError:
        raise ProviderError(f"reply is not JSON: {resp.text[:200]}") from None
    if not isinstance(body, dict):
        raise ProviderError("reply is not a JSON object")
    return body


class OllamaProvider:
    """Ollama's native chat endpoint, with the row schema as the output format."""

    name = "ollama"

    def __init__(
        self,
        model: str,
        base_url: str = "http://localhost:11434",
        *,
        supports_images: bool = False,
        max_tokens: int = 2048,
        num_ctx: int = 8192,
        timeout: float = 900.0,
        client: httpx.Client | None = None,
    ):
        self.model, self.supports_images = model, supports_images
        self.base_url = base_url.rstrip("/")
        self.max_tokens, self.num_ctx = max_tokens, num_ctx
        # Local models can think for minutes: only the read timeout is long.
        self.client = client or httpx.Client(timeout=httpx.Timeout(timeout, connect=10.0))

    def complete(self, system: str, page: PageInput, schema: dict) -> ProviderReply:
        user: dict = {"role": "user", "content": page.text or IMAGE_PROMPT}
        if page.image_png is not None:
            user["images"] = [_b64(page.image_png)]
        body = _http_post(
            self.client,
            f"{self.base_url}/api/chat",
            json={
                "model": self.model,
                "messages": [{"role": "system", "content": system}, user],
                "stream": False,
                "format": schema,
                "options": {
                    "temperature": 0, "num_ctx": self.num_ctx, "num_predict": self.max_tokens,
                },
            },
        )  # fmt: skip
        message = body.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        return ProviderReply(
            data=_json_content(content),
            input_tokens=body.get("prompt_eval_count"),
            output_tokens=body.get("eval_count"),
            truncated=body.get("done_reason") == "length",
            model=body.get("model") or self.model,
        )


class OpenAIProvider:
    """The OpenAI chat completions API, or any server that speaks it."""

    name = "openai"

    def __init__(
        self,
        model: str,
        api_key: str = "",
        base_url: str = "https://api.openai.com/v1",
        *,
        supports_images: bool = True,
        max_tokens: int = 2048,
        timeout: float = 900.0,
        client: httpx.Client | None = None,
    ):
        self.model, self.supports_images = model, supports_images
        self.base_url = base_url.rstrip("/")
        self.max_tokens = max_tokens
        self.headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.client = client or httpx.Client(timeout=httpx.Timeout(timeout, connect=10.0))

    def complete(self, system: str, page: PageInput, schema: dict) -> ProviderReply:
        if page.image_png is not None:
            content: object = [
                {"type": "text", "text": page.text or IMAGE_PROMPT},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64," + _b64(page.image_png)},
                },
            ]
        else:
            content = page.text or IMAGE_PROMPT
        # OpenAI's newer models reject max_tokens; other servers only know it.
        limit = "max_completion_tokens" if "api.openai.com" in self.base_url else "max_tokens"
        body = _http_post(
            self.client,
            f"{self.base_url}/chat/completions",
            headers=self.headers,
            json={
                "model": self.model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": content},
                ],
                "temperature": 0,
                limit: self.max_tokens,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": "register_rows", "schema": schema, "strict": False},
                },
            },
        )  # fmt: skip
        choices = body.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices else {}
        message = choice.get("message") if isinstance(choice, dict) else None
        usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
        return ProviderReply(
            data=_json_content(message.get("content") if isinstance(message, dict) else None),
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
            truncated=isinstance(choice, dict) and choice.get("finish_reason") == "length",
            model=body.get("model") or self.model,
        )


class AnthropicProvider:
    """The Anthropic Messages API with a forced tool call. Needs the `anthropic` extra."""

    name = "anthropic"

    def __init__(
        self,
        model: str,
        api_key: str = "",
        base_url: str = "",
        *,
        supports_images: bool = True,
        max_tokens: int = 2048,
        timeout: float = 900.0,
        client=None,
    ):
        try:
            import anthropic
        except ImportError:
            raise SystemExit(
                "LLM_PROVIDER=anthropic needs the 'anthropic' extra: uv sync --extra anthropic"
            ) from None
        self._anthropic = anthropic
        self.model, self.supports_images, self.max_tokens = model, supports_images, max_tokens
        # max_retries=0: the SDK retries by default, which would stack on our own 3 attempts.
        self.client = client or anthropic.Anthropic(
            api_key=api_key or None, base_url=base_url or None, max_retries=0, timeout=timeout
        )

    def complete(self, system: str, page: PageInput, schema: dict) -> ProviderReply:
        a = self._anthropic
        content: list[dict] = []
        if page.image_png is not None:
            content.append({
                "type": "image",
                "source": {
                    "type": "base64", "media_type": "image/png", "data": _b64(page.image_png),
                },
            })  # fmt: skip
        content.append({"type": "text", "text": page.text or IMAGE_PROMPT})
        try:
            msg = self.client.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                temperature=0,
                system=system,
                tools=[{
                    "name": TOOL_NAME,
                    "description": "Record the payment rows found in this input.",
                    "input_schema": schema,
                }],
                tool_choice={"type": "tool", "name": TOOL_NAME},  # must answer through the tool
                messages=[{"role": "user", "content": content}],
            )  # fmt: skip
        except (a.RateLimitError, a.APIConnectionError) as e:  # timeouts are connection errors
            headers = getattr(getattr(e, "response", None), "headers", {}) or {}
            raise RetryableError(f"{type(e).__name__}: {e}", _retry_after(headers)) from e
        except a.APIStatusError as e:
            if e.status_code >= 500:  # 529 "overloaded" included
                raise RetryableError(
                    f"HTTP {e.status_code}: {e}", _retry_after(e.response.headers)
                ) from e
            raise ProviderError(f"HTTP {e.status_code}: {e}") from e
        blocks = [b for b in msg.content if b.type == "tool_use" and b.name == TOOL_NAME]
        usage = getattr(msg, "usage", None)
        return ProviderReply(
            data=blocks[0].input if blocks else None,
            input_tokens=getattr(usage, "input_tokens", None),
            output_tokens=getattr(usage, "output_tokens", None),
            truncated=getattr(msg, "stop_reason", None) == "max_tokens",
            model=getattr(msg, "model", None) or self.model,
        )


def make_provider(s: Settings) -> LlmProvider:
    """The provider chosen in .env. Stops with a plain message when something is missing."""
    if not s.llm_model:
        raise SystemExit(
            "Set LLM_MODEL in .env or as an environment variable (the model id to call)."
        )
    if s.llm_provider == "ollama":
        return OllamaProvider(
            s.llm_model, s.llm_base_url, supports_images=s.llm_vision,
            max_tokens=s.llm_max_tokens, num_ctx=s.llm_num_ctx, timeout=s.llm_timeout_seconds,
        )  # fmt: skip
    if not s.llm_api_key:
        raise SystemExit(
            f"Set LLM_API_KEY (or {s.llm_provider.upper()}_API_KEY) in .env or as an environment "
            f"variable for LLM_PROVIDER={s.llm_provider}."
        )
    cls = AnthropicProvider if s.llm_provider == "anthropic" else OpenAIProvider
    return cls(
        s.llm_model, s.llm_api_key, s.llm_base_url, supports_images=s.llm_vision,
        max_tokens=s.llm_max_tokens, timeout=s.llm_timeout_seconds,
    )  # fmt: skip


# ---- grounding: is the row really printed on the page? --------------------------------------

LINE_DATE = re.compile(rf"(?<![\d/-]){DATE_FORM}", re.I)
ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


class _Facts:
    """What one source line prints: its text, its amounts (signed) and its dates."""

    def __init__(self, text: str):
        self.text = text
        self.folded = text.casefold()
        self.amounts: set[Decimal] = set()
        for token in text.split():
            if MONEY.match(token):
                try:
                    self.amounts.add(parse_money(token))
                except MoneyError:
                    pass
        self.dates = set()
        for m in LINE_DATE.finditer(text):
            try:
                self.dates.add(parse_date(m.group(1)))
            except ValueError:
                pass

    def has_check(self, check: str) -> bool:
        return bool(
            re.search(rf"(?<![a-z0-9]){re.escape(check.casefold())}(?![a-z0-9])", self.folded)
        )


def find_line(facts: list[_Facts], check: str, amount: Decimal, when, used: set[int]) -> int | None:
    """Index of an unused line that prints this check number, amount (with sign) and date."""
    for i, f in enumerate(facts):
        if i in used or amount not in f.amounts or when not in f.dates:
            continue
        if check and not f.has_check(check):
            continue
        return i
    return None


def parse_amount(value: object) -> Decimal | None:
    """The model's amount string as a Decimal. No floats, no junk."""
    if isinstance(value, bool) or not isinstance(value, str | int):
        return None
    text = str(value).strip().replace("$", "").replace(",", "")
    if not re.fullmatch(r"-?\d+(?:\.\d{1,2})?", text):
        return None
    return Decimal(text)


# ---- the extractor --------------------------------------------------------------------------


@dataclass
class LlmResult(FileResult):
    calls: list[LlmCall] = field(default_factory=list)
    pages_attempted: int = 0  # pages that cost at least one call (counts against the page limit)
    limit_reached: bool = False  # stopped because the page limit ran out
    error: str | None = None  # a non-retryable error that stopped the file


class _FatalError(Exception):
    """Stop the file: the same error would hit every page."""


class _ChunkFailed(Exception):
    """This chunk could not be read. The text is the reason."""


class LlmExtractor:
    def __init__(
        self,
        provider: LlmProvider,
        *,
        wait=None,
        max_lines: int = 30,
        image_dpi: int = 150,
    ):
        self.provider = provider
        self.wait = wait or wait_exponential(multiplier=2, max=30)  # tests pass wait_none()
        self.max_lines = max_lines
        self.image_dpi = image_dpi

    # -- one call, retried --

    def _wait(self, state: RetryCallState) -> float:
        exc = state.outcome.exception() if state.outcome else None
        if isinstance(exc, RetryableError) and exc.retry_after is not None:
            return exc.retry_after
        return self.wait(state)

    def _call(self, result: LlmResult, page: PageInput, chunk: int) -> ProviderReply:
        """One provider call with up to 3 attempts. Every outcome is recorded in result.calls."""
        retrying = Retrying(
            retry=retry_if_exception_type(RetryableError),
            stop=stop_after_attempt(MAX_ATTEMPTS),
            wait=self._wait,
            reraise=True,
        )
        started = time.perf_counter()

        def record(reply: ProviderReply | None, error: str | None):
            result.calls.append(
                LlmCall(
                    run_id="", provider=self.provider.name,
                    model=reply.model if reply else self.provider.model, page=page.page,
                    chunk=chunk,
                    input_tokens=reply.input_tokens if reply else None,
                    output_tokens=reply.output_tokens if reply else None,
                    latency_seconds=time.perf_counter() - started,
                    truncated=bool(reply and reply.truncated), error=error, cost_usd=None,
                    created_at=datetime.now(UTC),
                )
            )  # fmt: skip

        try:
            reply = retrying(self.provider.complete, SYSTEM, page, SCHEMA)
        except RetryableError as e:
            record(None, f"gave up after {MAX_ATTEMPTS} attempts: {e}")
            raise _ChunkFailed(f"API error after {MAX_ATTEMPTS} attempts: {e}") from e
        except Exception as e:  # a bad key, model or request: every page would fail the same
            record(None, f"{type(e).__name__}: {e}")
            raise _FatalError(f"{type(e).__name__}: {e}") from e
        record(reply, None)
        return reply

    # -- reading what came back --

    def _rows_from(
        self,
        result: LlmResult,
        data: object,
        page_no: int,
        agency_id: str,
        sha256: str,
        seen: dict[str, int],
        facts: list[_Facts] | None,
        used: set[int],
    ) -> None:
        """Validate the model's rows and add them to result. Nothing is added without a check."""
        items = data.get("rows") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise _ChunkFailed("reply has no rows list")

        def reject(raw: object, why: str):
            text = raw if isinstance(raw, str) else json.dumps(raw, default=str)
            result.rejects.append(
                RejectedRow(
                    agency_id=agency_id, source_sha256=sha256, page=page_no,
                    raw_line=text.strip() or "<empty>", reason=why, extract_method=METHOD,
                )
            )  # fmt: skip

        drafts: list[_Draft] = []
        for item in items:
            if not isinstance(item, dict):
                reject(item, "row is not an object")
                continue
            amount = parse_amount(item.get("amount"))
            if amount is None:
                reject(item, f"amount is not a plain decimal: {item.get('amount')!r}")
                continue
            if not isinstance(item.get("date"), str) or not ISO_DATE.fullmatch(item["date"]):
                reject(item, f"date is not YYYY-MM-DD: {item.get('date')!r}")
                continue
            try:
                row = ExtractedRow(
                    agency_id=agency_id, source_sha256=sha256, page=page_no,
                    payment_date=item["date"],
                    check_number=_text(item.get("check_number")),
                    vendor_name=_text(item.get("vendor_name")), amount=amount,
                    extract_method=METHOD,
                )  # fmt: skip
            except ValidationError as e:
                reject(item, "; ".join(f"{err['loc'][0]}: {err['msg']}" for err in e.errors()))
                continue
            raw_line = json.dumps(item, default=str)
            if facts is not None:
                at = find_line(facts, row.check_number, row.amount, row.payment_date, used)
                if at is None:
                    reject(item, "not found on page: check number, amount and date are not "
                           "on one line")  # fmt: skip
                    continue
                used.add(at)
                raw_line = facts[at].text
            if item.get("void") is True:
                # Like the text method: a voided check is not a payment, but it is counted.
                result.void_lines += 1
                result.void_total += row.amount
                reject(raw_line, VOID_REASON)
                continue
            drafts.append(
                _Draft(
                    page=page_no, raw_line=raw_line, payment_date=row.payment_date,
                    check_number=row.check_number, vendor=row.vendor_name, amount=row.amount,
                    description=None, flags=[] if facts is not None else ["image_page"],
                )
            )  # fmt: skip
        result.rows += drafts_to_rows(drafts, agency_id, sha256, METHOD, seen)

    def _read_chunk(
        self, result, lines: list[str], page_no, agency_id, sha256, seen, counter, may_split=True
    ) -> bool:
        """One chunk of a text page. A truncated reply is split in half once. False: not read."""
        counter[0] += 1
        try:
            reply = self._call(result, PageInput(page_no, "\n".join(lines), None), counter[0])
        except _ChunkFailed as e:
            result.unread_reason = _add_reason(result.unread_reason, str(e))
            return False
        if reply.truncated:
            if may_split and len(lines) > 1:
                half = len(lines) // 2
                first = self._read_chunk(
                    result, lines[:half], page_no, agency_id, sha256, seen, counter, False
                )
                second = self._read_chunk(
                    result, lines[half:], page_no, agency_id, sha256, seen, counter, False
                )
                return first and second
            result.unread_reason = _add_reason(result.unread_reason, "reply truncated")
            return False
        try:
            self._rows_from(
                result, reply.data, page_no, agency_id, sha256, seen,
                [_Facts(t) for t in lines], set(),
            )  # fmt: skip
        except _ChunkFailed as e:
            result.unread_reason = _add_reason(result.unread_reason, str(e))
            return False
        return True

    def _read_image(self, result, path, page_no, agency_id, sha256, seen) -> bool:
        try:
            from pdf2image import convert_from_path
        except ImportError:
            raise SystemExit(
                "Reading a page image needs the 'ocr' extra (pdf2image): uv sync --extra ocr"
            ) from None
        image = convert_from_path(path, dpi=self.image_dpi, first_page=page_no, last_page=page_no)[
            0
        ]
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        try:
            reply = self._call(result, PageInput(page_no, None, buf.getvalue()), 1)
            if reply.truncated:
                raise _ChunkFailed("reply truncated")
            self._rows_from(result, reply.data, page_no, agency_id, sha256, seen, None, set())
        except _ChunkFailed as e:
            result.unread_reason = _add_reason(result.unread_reason, str(e))
            return False
        return True

    # -- the file --

    def extract_pdf(
        self,
        path: Path,
        agency_id: str,
        sha256: str,
        pages: set[int] | None = None,
        limit_pages: int | None = None,
    ) -> LlmResult:
        """Read the chosen pages (all by default), at most limit_pages of them.

        Pages not chosen or beyond the limit are simply not read: the file is then partial.
        """
        result = LlmResult(method=METHOD)
        seen: dict[str, int] = {}
        failed_in_a_row = 0
        with pdfplumber.open(path) as pdf:
            result.pages = len(pdf.pages)
            for page_no in range(1, result.pages + 1):
                if pages is not None and page_no not in pages:
                    continue
                page = pdf.pages[page_no - 1]
                scanned = is_scanned(page)
                if scanned and not self.provider.supports_images:
                    result.unread_pages.append(page_no)
                    result.unread_reason = _add_reason(
                        result.unread_reason, "model cannot read images"
                    )
                    continue
                if limit_pages is not None and result.pages_attempted >= limit_pages:
                    result.limit_reached = True
                    break
                result.pages_attempted += 1
                try:
                    if scanned:
                        ok = self._read_image(result, path, page_no, agency_id, sha256, seen)
                    else:
                        ok = self._read_text_page(
                            result, page_lines(page), page_no, agency_id, sha256, seen
                        )
                except _FatalError as e:
                    result.error = str(e)
                    result.unread_pages.append(page_no)
                    break
                if ok:
                    result.pages_extracted += 1
                    failed_in_a_row = 0
                else:
                    result.unread_pages.append(page_no)
                    failed_in_a_row += 1
                    if failed_in_a_row >= STOP_AFTER_FAILED_PAGES:
                        result.error = (
                            f"{failed_in_a_row} pages in a row failed: {result.unread_reason}"
                        )
                        break
        return result

    def _read_text_page(self, result, lines: list[Line], page_no, agency_id, sha256, seen) -> bool:
        texts = [ln.text for ln in lines]
        for text in texts:  # printed totals come from the text, never from the model
            rank = generic_total_rank(text)
            tokens = text.split()
            if rank and tokens and MONEY.match(tokens[-1]):
                try:
                    result.offer_total(parse_money(tokens[-1]), rank)
                except MoneyError:
                    pass
        counter = [0]
        ok = True
        for i in range(0, len(texts), self.max_lines):
            chunk = texts[i : i + self.max_lines]
            ok = self._read_chunk(result, chunk, page_no, agency_id, sha256, seen, counter) and ok
        return ok


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _add_reason(existing: str, new: str) -> str:
    parts = [p for p in existing.split("; ") if p]
    if new not in parts:
        parts.append(new)
    return "; ".join(parts)
