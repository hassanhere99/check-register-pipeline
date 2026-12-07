"""The LLM path, with a fake client. No test here calls the real API."""

import base64
import json
import shutil
from decimal import Decimal
from types import SimpleNamespace

import anthropic
import httpx
import pytest
from fixtures import make_pdfs as fx
from fixtures.helpers import add_file, count, status
from tenacity import wait_none

from crp.extract.llm import LlmExtractor, make_extractor, parse_item
from crp.extract.runner import run_llm

D = Decimal
needs_poppler = pytest.mark.skipif(not shutil.which("pdftoppm"), reason="needs poppler")


def reply(rows, printed_total=None, *, tokens=(100, 20), stop="tool_use", tool="record_rows"):
    payload = {"rows": rows}
    if printed_total is not None:
        payload["printed_total"] = printed_total
    block = SimpleNamespace(type="tool_use", name=tool, input=payload)
    return SimpleNamespace(
        content=[block], stop_reason=stop, model="fake-model-1",
        usage=SimpleNamespace(input_tokens=tokens[0], output_tokens=tokens[1]),
    )  # fmt: skip


def api_error(cls, status_code):
    req = httpx.Request("POST", "https://api.invalid/v1/messages")
    return cls("boom", response=httpx.Response(status_code, request=req), body=None)


class FakeClient:
    """Plays back a script. An item that is an exception is raised, anything else is returned."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def extractor(*script):
    client = FakeClient(*script)
    return LlmExtractor(client, "fake-model-1", wait=wait_none()), client


def row(date, check, vendor, amount, **extra):
    return {
        "payment_date": date, "check_number": check, "vendor_name": vendor, "amount": amount,
        **extra,
    }  # fmt: skip


GOOD = [
    row("2024-01-05", "10234", "ACME OFFICE SUPPLY", "1234.56"),
    row("2024-01-05", "10235", "CITY WATER DEPARTMENT", "89.10"),
    row("2024-01-08", "10236", "SMITH & SONS CONSTRUCTION LLC", "125000.00"),
    row("2024-01-09", "", "TEXAS COMPTROLLER OF PUBLIC ACCOUNTS", "4310.00"),
    row("2024-01-10", "10237", "J. DOE", "50.00"),
]


def run(tmp_path, ex, pages=fx.CLEAN):
    path = fx.write_pdf(tmp_path / "f.pdf", pages)
    return ex.extract_pdf(path, "a1", "sha-f")


def test_good_rows_become_rows_with_decimal_amounts(tmp_path):
    ex, client = extractor(reply(GOOD, "130684.66"))
    result = run(tmp_path, ex)
    assert [(r.check_number, r.amount) for r in result.rows] == [
        ("10234", D("1234.56")), ("10235", D("89.10")), ("10236", D("125000.00")),
        ("", D("4310.00")), ("10237", D("50.00")),
    ]  # fmt: skip
    assert all(r.extract_method == "llm" and isinstance(r.amount, Decimal) for r in result.rows)
    assert result.rejects == []
    assert result.printed_total == D("130684.66")


def test_request_forces_the_tool_and_sends_the_page_text(tmp_path):
    ex, client = extractor(reply(GOOD))
    run(tmp_path, ex)
    [call] = client.calls
    assert call["model"] == "fake-model-1"
    assert call["tool_choice"] == {"type": "tool", "name": "record_rows"}
    [tool] = call["tools"]
    assert set(tool["input_schema"]["properties"]) == {"rows", "printed_total"}
    [block] = call["messages"][0]["content"]
    assert block["type"] == "text" and "ACME OFFICE SUPPLY" in block["text"]


def test_token_usage_and_latency_are_recorded_per_call(tmp_path):
    ex, _ = extractor(reply(GOOD, tokens=(1500, 300)))
    [call] = run(tmp_path, ex).calls
    assert (call.page, call.input_kind, call.model) == (1, "text", "fake-model-1")
    assert (call.input_tokens, call.output_tokens) == (1500, 300)
    assert call.latency_seconds >= 0


def test_malformed_values_become_rejects_with_the_raw_json(tmp_path):
    bad = [
        row("2024-01-05", "10234", "ACME OFFICE SUPPLY", "$1,234.56"),  # not a plain decimal
        row("2024-01-05", "10235", "CITY WATER DEPARTMENT", "89.1"),  # not 2 places
        row("01/09/2024", "", "TEXAS COMPTROLLER OF PUBLIC ACCOUNTS", "4310.00"),  # not ISO
        row("2024-02-30", "10236", "SMITH & SONS CONSTRUCTION LLC", "125000.00"),  # no such day
        row("2024-01-10", "10237", "J. DOE", 50.0),  # a number, not a string
        {"payment_date": "2024-01-10", "vendor_name": "J. DOE", "amount": "50.00"},  # no check key
        "just a string",
    ]
    result = run(tmp_path, extractor(reply([*bad, GOOD[4]]))[0])
    assert [r.check_number for r in result.rows] == ["10237"]
    assert len(result.rejects) == 7
    assert [r.reason.split(":")[0] for r in result.rejects[:2]] == [
        "amount not a plain 2-decimal string",
        "amount not a plain 2-decimal string",
    ]
    assert json.loads(result.rejects[0].raw_line)["amount"] == "$1,234.56"
    assert "payment_date" in result.rejects[3].reason  # pydantic's message for Feb 30
    assert result.rejects[4].reason.startswith("amount")  # the 50.0 float


def test_row_not_on_the_page_is_rejected(tmp_path):
    invented = row("2024-01-11", "10238", "PHANTOM CONSULTING INC", "999.99")
    wrong_amount = row("2024-01-10", "10237", "J. DOE", "51.00")  # real row, misread amount
    result = run(tmp_path, extractor(reply([*GOOD, invented, wrong_amount]))[0])
    assert len(result.rows) == 5
    assert [r.reason for r in result.rejects] == [
        "amount and check_number and vendor_name not found in page text",
        "amount not found in page text",
    ]
    assert json.loads(result.rejects[0].raw_line)["vendor_name"] == "PHANTOM CONSULTING INC"


def test_wrapped_vendor_on_the_page_is_still_found(tmp_path):
    rows = [row("2024-02-01", "20001", "NORTHEAST REGIONAL EDUCATION SERVICE CENTER", "2500.00")]
    result = run(tmp_path, extractor(reply(rows))[0], fx.WRAPPED[:1])
    assert [r.vendor_name for r in result.rows] == [rows[0]["vendor_name"]]


def test_same_payment_twice_keeps_both_with_different_ids(tmp_path):
    result = run(tmp_path, extractor(reply([GOOD[4], GOOD[4]]))[0])
    assert len(result.rows) == 2 and result.rows[0].row_id != result.rows[1].row_id


def test_malformed_printed_total_is_a_reject_not_a_total(tmp_path):
    result = run(tmp_path, extractor(reply(GOOD, "$130,684.66"))[0])
    assert result.printed_total is None
    assert [r.reason for r in result.rejects] == ["printed_total malformed"]


@needs_poppler
def test_scanned_page_is_sent_as_a_png(tmp_path):
    ex, client = extractor(reply([]), reply([GOOD[0]]))
    result = run(tmp_path, ex, [fx.CLEAN[0], fx.ScanPage(fx.SCAN_LINES)])
    assert result.scanned_pages == [2]
    first, second = (c["messages"][0]["content"] for c in client.calls)
    assert first[0]["type"] == "text"
    assert second[0]["type"] == "image"
    png = base64.b64decode(second[0]["source"]["data"])
    assert png.startswith(b"\x89PNG") and second[0]["source"]["media_type"] == "image/png"
    assert result.calls[1].input_kind == "image"
    assert len(result.rows) == 1  # on an image page the row cannot be checked against text


def grounded(item, text):
    return not isinstance(parse_item(item, 1, "a1", "sha", text), str)


def test_amounts_and_check_numbers_match_whole_tokens_only():
    text = "01/05/2024 10234 ACME PAVING $1,500.00"
    ok = row("2024-01-05", "10234", "ACME PAVING", "1500.00")
    assert grounded(ok, text)
    assert grounded(ok, "01/05/2024 10234 ACME PAVING 1500.00")  # no $ or comma in the text
    assert not grounded({**ok, "amount": "500.00"}, text)  # inside 1500.00 is not a match
    assert not grounded({**ok, "check_number": "234"}, text)  # nor is part of 10234
    assert grounded(
        row("2024-01-05", "10234", "ACME PAVING", "-75.50"), text.replace("1,500.00", "75.50-")
    )
    assert grounded(
        row("2024-01-05", "10234", "ACME PAVING", "-75.50"), text.replace("$1,500.00", "($75.50)")
    )


def test_vendor_words_match_whole_words_ignoring_case():
    text = "01/05/2024 10234 Acme Paving Co. $10.00"
    assert grounded(row("2024-01-05", "10234", "ACME PAVING CO.", "10.00"), text)
    assert not grounded(
        row("2024-01-05", "10234", "ACME", "10.00"), "01/05/2024 10234 ACMEX PAVING $10.00"
    )
    assert not grounded(
        row("2024-01-05", "10234", "ACME", "10.00"), "01/05/2024 10234 ACME-X PAVING $10.00"
    )


# ---- failures and retries ---------------------------------------------------------------------


def test_rate_limit_is_retried_then_succeeds(tmp_path):
    ex, client = extractor(
        api_error(anthropic.RateLimitError, 429),
        api_error(anthropic.InternalServerError, 503),
        reply(GOOD),
    )
    result = run(tmp_path, ex)
    assert len(client.calls) == 3 and len(result.rows) == 5
    assert result.failed_pages == [] and len(result.calls) == 1


def test_gives_up_after_three_attempts_and_marks_the_page(tmp_path):
    errors = [api_error(anthropic.InternalServerError, 500) for _ in range(5)]
    ex, client = extractor(*errors)
    result = run(tmp_path, ex)
    assert len(client.calls) == 3
    assert result.failed_pages == [1] and result.rows == []
    assert "failed after 3 attempts" in result.rejects[0].reason


def test_client_errors_are_not_retried(tmp_path):
    ex, client = extractor(api_error(anthropic.BadRequestError, 400), reply(GOOD))
    with pytest.raises(anthropic.BadRequestError):
        run(tmp_path, ex)
    assert len(client.calls) == 1


@pytest.mark.parametrize(
    "bad_reply",
    [
        reply(GOOD, stop="max_tokens"),  # cut off: the rows may be partial
        reply(GOOD, tool="something_else"),
        SimpleNamespace(
            content=[SimpleNamespace(type="text", text="Sorry, no.")],
            stop_reason="end_turn",
            model="m",
            usage=SimpleNamespace(input_tokens=5, output_tokens=5),
        ),  # fmt: skip
    ],
)
def test_unusable_reply_is_a_failed_page_not_empty_success(tmp_path, bad_reply):
    result = run(tmp_path, extractor(bad_reply)[0])
    assert result.failed_pages == [1] and result.rows == []
    assert result.rejects[0].reason.startswith("no usable reply")
    assert len(result.calls) == 1  # the call was made and paid for


# ---- runner and staging -----------------------------------------------------------------------


def test_run_llm_stages_rows_calls_and_status(manifest, tmp_path):
    sha = add_file(manifest, tmp_path, "clean.pdf", fx.CLEAN)
    ex, _ = extractor(reply([*GOOD, row("2024-01-11", "1", "NOPE", "1.00")], "130684.66"))
    summary = run_llm(manifest, ex)
    assert (summary.files, summary.rows, summary.rejects) == (1, 5, 1)
    assert (summary.input_tokens, summary.output_tokens) == (100, 20)
    assert status(manifest, sha, "llm_status") == "done"
    assert status(manifest, sha) is None
    assert manifest.con.execute(
        "SELECT extract_method, input_kind, model, input_tokens, output_tokens FROM llm_calls"
    ).fetchall() == [("llm", "text", "fake-model-1", 100, 20)]
    sql = "SELECT printed_total, pages_extracted FROM file_extracts"
    assert manifest.con.execute(sql).fetchone() == (
        D("130684.66"), 1,
    )  # fmt: skip
    reasons = manifest.con.execute("SELECT reason, extract_method FROM rows_rejected").fetchall()
    assert reasons == [("amount and check_number and vendor_name not found in page text", "llm")]


def test_run_llm_is_idempotent_and_force_keeps_the_call_log(manifest, tmp_path):
    add_file(manifest, tmp_path, "clean.pdf", fx.CLEAN)
    ex, client = extractor(reply(GOOD), reply(GOOD))
    run_llm(manifest, ex)
    assert run_llm(manifest, ex).files == 0 and len(client.calls) == 1
    run_llm(manifest, ex, force=True)
    assert len(client.calls) == 2
    assert count(manifest, "rows_extracted") == 5  # replaced, not doubled
    assert count(manifest, "llm_calls") == 2  # both calls were paid for


def test_run_llm_marks_partial_when_a_page_fails(manifest, tmp_path):
    sha = add_file(manifest, tmp_path, "wrapped.pdf", fx.WRAPPED)
    page1 = [row("2024-02-01", "20002", "BAKER & TAYLOR", "310.25")]
    errors = [api_error(anthropic.RateLimitError, 429) for _ in range(3)]
    ex, _ = extractor(reply(page1), *errors)
    summary = run_llm(manifest, ex)
    assert status(manifest, sha, "llm_status") == "partial"
    assert (summary.rows, summary.pages_read) == (1, 1)
    assert manifest.con.execute("SELECT pages, pages_extracted FROM file_extracts").fetchone() == (
        2, 1,
    )  # fmt: skip


def test_run_llm_marks_failed_on_a_fatal_error(manifest, tmp_path):
    sha = add_file(manifest, tmp_path, "clean.pdf", fx.CLEAN)
    ex, _ = extractor(api_error(anthropic.AuthenticationError, 401))
    summary = run_llm(manifest, ex)
    assert summary.failed == 1 and status(manifest, sha, "llm_status") == "failed"
    assert count(manifest, "rows_extracted") == 0


def four_pages():
    return [
        [fx.HEADER, (f"04/0{n}/2024", f"4000{n}", f"VENDOR {n}", "$5.00")] for n in (1, 2, 3, 4)
    ]


def test_calls_made_before_a_failure_are_kept(manifest, tmp_path):
    sha = add_file(manifest, tmp_path, "four.pdf", four_pages())
    fatal = api_error(anthropic.BadRequestError, 400)  # not retryable: stops the file on page 3
    ex, client = extractor(reply([], tokens=(100, 20)), reply([], tokens=(110, 22)), fatal)
    summary = run_llm(manifest, ex)
    assert summary.failed == 1 and status(manifest, sha, "llm_status") == "failed"
    assert len(client.calls) == 3
    assert manifest.con.execute("SELECT page FROM llm_calls ORDER BY page").fetchall() == [
        (1,), (2,),
    ]  # fmt: skip
    assert count(manifest, "rows_extracted") == 0 and count(manifest, "file_extracts") == 0
    assert (summary.input_tokens, summary.output_tokens) == (210, 42)


def test_calls_are_recorded_as_each_one_returns(tmp_path):
    seen = []
    ex, _ = extractor(reply([]), reply([]), api_error(anthropic.BadRequestError, 400))
    path = fx.write_pdf(tmp_path / "f.pdf", four_pages())
    with pytest.raises(anthropic.BadRequestError):
        ex.extract_pdf(path, "a1", "sha-f", seen.append)
    assert [c.page for c in seen] == [1, 2]


def test_a_failed_file_that_is_run_again_adds_its_new_calls_to_the_old(manifest, tmp_path):
    add_file(manifest, tmp_path, "four.pdf", four_pages())
    fatal = api_error(anthropic.BadRequestError, 400)
    run_llm(manifest, extractor(reply([]), fatal)[0])
    ok = extractor(*[reply([]) for _ in range(4)])[0]
    assert run_llm(manifest, ok, force=True).failed == 0
    assert count(manifest, "llm_calls") == 1 + 4  # the first run's call was paid for too


# ---- settings and CLI -------------------------------------------------------------------------


def test_prices_come_from_the_environment_and_blank_means_none(monkeypatch, tmp_path):
    from crp.config import get_settings

    monkeypatch.chdir(tmp_path)
    for name in ("LLM_PRICE_IN_PER_MTOK", "LLM_PRICE_OUT_PER_MTOK", "LLM_MODEL"):
        monkeypatch.delenv(name, raising=False)
    s = get_settings(require_email=False)
    assert s.llm_price_in_per_mtok is None and s.llm_price_out_per_mtok is None
    monkeypatch.setenv("LLM_PRICE_IN_PER_MTOK", "3.5")
    monkeypatch.setenv("LLM_PRICE_OUT_PER_MTOK", "")
    monkeypatch.setenv("LLM_MODEL", "some-model")
    s = get_settings(require_email=False)
    assert (s.llm_price_in_per_mtok, s.llm_price_out_per_mtok) == (D("3.5"), None)
    assert s.llm_model == "some-model"


def test_cli_llm_needs_a_model_and_a_key(monkeypatch, tmp_path):
    from typer.testing import CliRunner

    from crp.cli import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    out = CliRunner().invoke(app, ["extract", "--method", "llm"])
    assert out.exit_code != 0 and "LLM_MODEL" in out.output
    assert "environment variable" in out.output
    monkeypatch.setenv("LLM_MODEL", "m")
    with pytest.raises(SystemExit, match="ANTHROPIC_API_KEY in .env or as an environment variable"):
        make_extractor("m")
