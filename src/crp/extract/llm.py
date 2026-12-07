"""Extraction with a language model, one API call per page.

The model reads the page (its text if there is a text layer, else a picture of it) and must
answer through a tool whose input schema is the row schema. We still validate every row
ourselves with the pydantic model: the schema steers the model, it is not a guarantee.
"""

import base64
import io
import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import anthropic
import pdfplumber
from pdf2image import convert_from_path
from pydantic import ValidationError
from tenacity import Retrying, retry_if_exception, stop_after_attempt, wait_exponential

from crp.extract.text_pdf import FileResult, count_occurrence, is_scanned
from crp.models import ExtractedRow, RejectedRow

METHOD = "llm"
MAX_ATTEMPTS = 3
MAX_TOKENS = 4096
IMAGE_DPI = 150  # A4 at 150 dpi is ~1750 px on the long side, see decision 26
TOOL_NAME = "record_rows"

SYSTEM = (
    "You read one page of a US local government check register and record its payment rows. "
    "Copy each value exactly as printed. Do not correct, infer or add anything. "
    "One row per payment line. A vendor name that wraps onto the next line is one vendor_name. "
    "Skip headers, footers and subtotals. Voids and credits have a negative amount. "
    "Set printed_total only if the page prints a grand or report total, not a page subtotal."
)

TOOL = {
    "name": TOOL_NAME,
    "description": "Record the payment rows found on this page.",
    "input_schema": {
        "type": "object",
        "properties": {
            "rows": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "payment_date": {"type": "string", "description": "ISO date, YYYY-MM-DD"},
                        "check_number": {"type": "string", "description": "empty if none printed"},
                        "vendor_name": {"type": "string", "description": "as printed"},
                        "amount": {
                            "type": "string",
                            "description": "plain decimal with 2 places, no $ or commas, "
                            "minus sign for voids, e.g. 1234.56 or -75.50",
                        },
                        "description": {"type": "string"},
                    },
                    "required": ["payment_date", "check_number", "vendor_name", "amount"],
                },
            },
            "printed_total": {"type": "string", "description": "same format as amount"},
        },
        "required": ["rows"],
    },
}

ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
AMOUNT = re.compile(r"-?\d+\.\d{2}")


@dataclass
class LlmCall:
    page: int
    input_kind: str  # "text" or "image"
    model: str
    input_tokens: int
    output_tokens: int
    latency_seconds: float
    created_at: datetime


@dataclass
class LlmResult(FileResult):
    calls: list[LlmCall] = field(default_factory=list)
    failed_pages: list[int] = field(default_factory=list)  # API gave up after the retries


def is_retryable(e: BaseException) -> bool:
    """Rate limits, dropped connections and 5xx (529 "overloaded" included). Not 400/401."""
    return isinstance(e, anthropic.RateLimitError | anthropic.APIConnectionError) or (
        isinstance(e, anthropic.APIStatusError) and e.status_code >= 500
    )


TOKEN = re.compile(r"[a-z0-9&](?:[a-z0-9.&'/-]*[a-z0-9])?")


def _tokens(text: str) -> set[str]:
    """Lowercase words and numbers. "$1,500.00", "(75.50)" and "75.50-" give 1500.00 and 75.50.

    Matching whole tokens is what keeps 500.00 from being found inside 1500.00.
    """
    text = re.sub(r"(?<=\d),(?=\d)", "", text.replace("$", "")).casefold()
    return set(TOKEN.findall(text))


def parse_item(
    item, page: int, agency_id: str, sha256: str, page_text: str | None
) -> ExtractedRow | str:
    """One row from the model's reply. Returns the row, or the reason it was refused."""
    if not isinstance(item, dict):
        return "row is not an object"
    for key in ("payment_date", "check_number", "vendor_name", "amount"):
        if not isinstance(item.get(key), str):
            return f"{key} missing or not a string"
    if not ISO_DATE.fullmatch(item["payment_date"]):
        return f"payment_date not YYYY-MM-DD: {item['payment_date']!r}"
    if not AMOUNT.fullmatch(item["amount"]):
        return f"amount not a plain 2-decimal string: {item['amount']!r}"
    description = item.get("description")
    if description is not None and not isinstance(description, str):
        return "description not a string"
    try:
        row = ExtractedRow(
            agency_id=agency_id, source_sha256=sha256, page=page,
            payment_date=item["payment_date"], check_number=item["check_number"].strip(),
            vendor_name=item["vendor_name"].strip(), amount=Decimal(item["amount"]),
            description=description or None, extract_method=METHOD,
        )  # fmt: skip
    except ValidationError as e:
        return "; ".join(f"{err['loc'][0]}: {err['msg']}" for err in e.errors())
    if page_text is not None:
        # The model may not invent a row on a page where we can check: its amount, vendor and
        # check number must all appear in the text layer as whole tokens. Image pages cannot be
        # checked this way.
        found = _tokens(page_text)
        missing = []
        if f"{abs(row.amount):.2f}" not in found:
            missing.append("amount")
        if row.check_number and not _tokens(row.check_number) <= found:
            missing.append("check_number")
        # Word by word: a wrapped vendor has the amount printed between its two lines.
        if not _tokens(row.vendor_name) <= found:
            missing.append("vendor_name")
        if missing:
            return f"{' and '.join(missing)} not found in page text"
    return row


class LlmExtractor:
    def __init__(
        self,
        client,
        model: str,
        *,
        wait=None,
        image_dpi: int = IMAGE_DPI,
    ):
        self.client = client
        self.model = model
        self.wait = wait or wait_exponential(multiplier=2, max=30)  # tests pass wait_none()
        self.image_dpi = image_dpi

    def _create(self, content):
        """One API call, retried on rate limits and 5xx."""
        retrying = Retrying(
            retry=retry_if_exception(is_retryable),
            stop=stop_after_attempt(MAX_ATTEMPTS),
            wait=self.wait,
            reraise=True,
        )
        return retrying(
            self.client.messages.create,
            model=self.model,
            max_tokens=MAX_TOKENS,
            system=SYSTEM,
            tools=[TOOL],
            tool_choice={"type": "tool", "name": TOOL_NAME},  # must answer through the tool
            messages=[{"role": "user", "content": content}],
        )

    def _page_content(self, path: Path, page_no: int, page) -> tuple[list[dict], str, str | None]:
        """What to send for a page: (content blocks, kind, text layer or None)."""
        if not is_scanned(page):
            text = page.extract_text() or ""
            return [{"type": "text", "text": f"Register page text:\n\n{text}"}], "text", text
        image = convert_from_path(path, dpi=self.image_dpi, first_page=page_no, last_page=page_no)[
            0
        ]
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        data = base64.standard_b64encode(buf.getvalue()).decode()
        block = {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": data},
        }
        return (
            [block, {"type": "text", "text": "Record the rows on this register page."}],
            "image",
            None,
        )

    def extract_pdf(
        self,
        path: Path,
        agency_id: str,
        sha256: str,
        on_call: Callable[[LlmCall], None] | None = None,
    ) -> LlmResult:
        """Read every page. on_call gets each LlmCall as soon as its API call returns.

        A file can fail on page 3 after pages 1 and 2 were paid for. The caller records the calls
        through on_call, so they are kept even when this method raises and no result comes back.
        """
        result = LlmResult()
        seen: dict[str, int] = {}
        with pdfplumber.open(path) as pdf:
            for page_no, page in enumerate(pdf.pages, start=1):
                result.pages += 1
                content, kind, page_text = self._page_content(path, page_no, page)
                if kind == "image":
                    result.scanned_pages.append(page_no)
                self._read_page(
                    result, content, kind, page_text, page_no, agency_id, sha256, seen, on_call
                )
        return result

    def _read_page(
        self, result, content, kind, page_text, page_no, agency_id, sha256, seen, on_call=None
    ):
        def reject(raw: str, reason: str):
            result.rejects.append(
                RejectedRow(
                    agency_id=agency_id, source_sha256=sha256, page=page_no,
                    raw_line=raw, reason=reason, extract_method=METHOD,
                )
            )  # fmt: skip

        started = time.perf_counter()
        try:
            reply = self._create(content)
        except Exception as e:
            if not is_retryable(e):
                raise  # a bad key or a bad request will fail on every page: stop the file
            result.failed_pages.append(page_no)
            reject(f"<page {page_no}>", f"API failed after {MAX_ATTEMPTS} attempts: {e}")
            return
        call = LlmCall(
                page=page_no, input_kind=kind, model=getattr(reply, "model", None) or self.model,
                input_tokens=reply.usage.input_tokens, output_tokens=reply.usage.output_tokens,
                latency_seconds=time.perf_counter() - started, created_at=datetime.now(UTC),
        )  # fmt: skip
        result.calls.append(call)
        if on_call:
            on_call(call)  # recorded now: the rest of the file may still fail

        blocks = [b for b in reply.content if b.type == "tool_use" and b.name == TOOL_NAME]
        if getattr(reply, "stop_reason", None) == "max_tokens" or not blocks:
            # A cut-off reply loses rows without any sign in the data, so say so loudly.
            result.failed_pages.append(page_no)
            reject(
                f"<page {page_no}>",
                f"no usable reply (stop_reason={getattr(reply, 'stop_reason', None)!r})",
            )
            return
        payload = blocks[0].input
        items = payload.get("rows") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            result.failed_pages.append(page_no)
            reject(json.dumps(payload, default=str)[:500], "reply has no rows list")
            return

        for item in items:
            row = parse_item(item, page_no, agency_id, sha256, page_text)
            if isinstance(row, str):
                reject(json.dumps(item, default=str), row)
                continue
            count_occurrence(row, seen)
            result.rows.append(row)

        total = payload.get("printed_total")
        if total is not None:
            if isinstance(total, str) and AMOUNT.fullmatch(total):
                result.printed_total = Decimal(total)
            else:
                reject(json.dumps({"printed_total": total}, default=str), "printed_total malformed")


def make_extractor(model: str) -> LlmExtractor:
    if not model:
        raise SystemExit(
            "Set LLM_MODEL in .env or as an environment variable (the model id to call)."
        )
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise SystemExit("Set ANTHROPIC_API_KEY in .env or as an environment variable.")
    # max_retries=0: the SDK retries by default, which would stack on our own 3 attempts.
    return LlmExtractor(anthropic.Anthropic(max_retries=0), model)
