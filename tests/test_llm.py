"""The LLM path with a fake provider. No test here calls a real model."""

import re
import shutil
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from fixtures import make_pdfs as fx
from fixtures.helpers import add_file, count, status
from tenacity import wait_none

from crp.extract.llm import (
    LlmExtractor,
    PageInput,
    ProviderError,
    ProviderReply,
    RetryableError,
    _Facts,
    find_line,
)
from crp.extract.quality import assess
from crp.extract.runner import run_llm, run_text
from crp.extract.text_pdf import VOID_REASON, extract_pdf
from crp.manifest import Manifest

D = Decimal
REAL = Path(__file__).parent / "fixtures" / "real"
needs_poppler = pytest.mark.skipif(not shutil.which("pdftoppm"), reason="needs poppler")
PNG = b"\x89PNG"

LINE = re.compile(r"^(\d\d)/(\d\d)/(\d{4}) (?:(\d{3,}) )?(.+?) (\$[\d,]+\.\d\d-?)$")


def reply(rows, *, tokens=(100, 20), truncated=False, **extra):
    return ProviderReply(
        data={"rows": rows, **extra}, input_tokens=tokens[0], output_tokens=tokens[1],
        truncated=truncated, model="fake-model-1",
    )  # fmt: skip


def row(when, check, vendor, amount, void=False):
    return {
        "date": when, "check_number": check, "vendor_name": vendor, "amount": amount,
        "void": void,
    }  # fmt: skip


def echo(page: PageInput) -> ProviderReply:
    """Reads the synthetic fixture lines like a perfect model would."""
    rows = []
    for line in (page.text or "").splitlines():
        m = LINE.match(line)
        if m:
            mm, dd, yyyy, check, vendor, amount = m.groups()
            check = check or ""
            amt = amount.replace("$", "").replace(",", "")
            if amt.endswith("-"):
                amt = "-" + amt[:-1]
            rows.append(row(f"{yyyy}-{mm}-{dd}", check, vendor, amt))
    return reply(rows)


class FakeProvider:
    """Plays a script. An item is a ProviderReply, an Exception (raised) or a function of the
    page input. When the script runs out, `default` answers."""

    name = "fake"
    model = "fake-model-1"

    def __init__(self, *script, default=echo, supports_images=True):
        self.script = list(script)
        self.default = default
        self.supports_images = supports_images
        self.inputs: list[PageInput] = []

    def complete(self, system, page, schema):
        self.inputs.append(page)
        item = self.script.pop(0) if self.script else self.default
        if isinstance(item, Exception):
            raise item
        return item(page) if callable(item) else item


def extractor(provider, **kw):
    return LlmExtractor(provider, wait=wait_none(), **kw)


def run(tmp_path, provider, pages=fx.CLEAN, **kw):
    path = fx.write_pdf(tmp_path / "f.pdf", pages)
    return extractor(provider).extract_pdf(path, "a1", "sha-f", **kw)


def keys(rows):
    return {(r.check_number, r.payment_date, r.amount) for r in rows}


# ---- reading a page -------------------------------------------------------------------------


def test_text_page_is_sent_as_its_lines_and_rows_come_back(tmp_path):
    provider = FakeProvider()
    result = run(tmp_path, provider)
    assert [r.check_number for r in result.rows] == ["10234", "10235", "10236", "", "10237"]
    assert {r.extract_method for r in result.rows} == {"llm"}
    [page] = provider.inputs
    assert page.image_png is None
    assert "01/05/2024 10234 ACME OFFICE SUPPLY $1,234.56" in page.text
    assert (result.pages, result.pages_extracted, result.unread_pages) == (1, 1, [])


def test_row_ids_match_the_text_method_for_the_same_payments(tmp_path):
    path = fx.write_pdf(tmp_path / "f.pdf", fx.CLEAN)
    text = extract_pdf(path, "a1", "sha-f")
    llm = extractor(FakeProvider()).extract_pdf(path, "a1", "sha-f")
    assert {r.row_id for r in llm.rows} == {r.row_id for r in text.rows}


def test_schema_has_no_description_and_has_the_void_flag(tmp_path):
    from crp.extract.llm import SCHEMA

    props = SCHEMA["properties"]["rows"]["items"]["properties"]
    assert set(props) == {"date", "check_number", "vendor_name", "amount", "void"}


def test_call_records_tokens_model_and_chunk(tmp_path):
    result = run(tmp_path, FakeProvider())
    [call] = result.calls
    assert (call.provider, call.model, call.page, call.chunk) == ("fake", "fake-model-1", 1, 1)
    assert (call.input_tokens, call.output_tokens, call.truncated, call.error) == (
        100, 20, False, None,
    )  # fmt: skip
    assert call.latency_seconds >= 0


def test_invalid_rows_are_rejected_with_the_raw_json(tmp_path):
    bad = [
        row("2024-13-45", "10234", "ACME OFFICE SUPPLY", "1234.56"),
        row("2024-01-05", "10234", "ACME OFFICE SUPPLY", "twelve"),
        row("2024-01-05", "10234", "", "1234.56"),
        "not an object",
    ]
    result = run(tmp_path, FakeProvider(reply(bad)))
    assert result.rows == []
    assert len(result.rejects) == 4
    assert "ACME OFFICE SUPPLY" in result.rejects[0].raw_line
    assert any("amount" in r.reason for r in result.rejects)


def test_a_reply_without_a_rows_list_leaves_the_page_unread(tmp_path):
    provider = FakeProvider(ProviderReply(None, 10, 2, False, "m"))
    result = run(tmp_path, provider)
    assert result.unread_pages == [1] and result.pages_extracted == 0
    assert "no rows list" in result.unread_reason


# ---- grounding ------------------------------------------------------------------------------


def grounded(tmp_path, *rows):
    result = run(tmp_path, FakeProvider(reply(list(rows))))
    return result, [r.reason for r in result.rejects]


def test_wrong_date_is_not_found_on_page(tmp_path):
    result, reasons = grounded(tmp_path, row("2024-02-05", "10234", "ACME", "1234.56"))
    assert result.rows == [] and "not found on page" in reasons[0]


def test_check_and_amount_from_different_lines_are_refused(tmp_path):
    # 10234 is on one line and 89.10 on another. Each is on the page, never together.
    result, reasons = grounded(tmp_path, row("2024-01-05", "10234", "ACME", "89.10"))
    assert result.rows == [] and "not found on page" in reasons[0]


def test_sign_flip_is_refused_both_ways(tmp_path):
    result, reasons = grounded(
        tmp_path,
        row("2024-01-05", "10234", "ACME", "-1234.56"),  # printed positive
    )
    assert result.rows == [] and "not found on page" in reasons[0]
    voids = [[("03/04/2024", "30002", "BETA ELECTRIC VOID", "($1,200.00)")]]
    page = [["REGISTER", fx.HEADER, *voids[0]]]
    wrong = FakeProvider(reply([row("2024-03-04", "30002", "BETA", "1200.00")]))
    flipped = run(tmp_path, wrong, page)
    assert flipped.rows == [] and "not found on page" in flipped.rejects[0].reason
    good = FakeProvider(reply([row("2024-03-04", "30002", "BETA", "-1200.00")]))
    right = run(tmp_path, good, page)
    assert [r.amount for r in right.rows] == [D("-1200.00")]


def test_amount_must_match_as_a_whole_number(tmp_path):
    result, _ = grounded(tmp_path, row("2024-01-05", "10234", "ACME", "234.56"))
    assert result.rows == []  # 234.56 is inside 1,234.56 only as a substring


def test_a_printed_line_grounds_only_one_row(tmp_path):
    same = row("2024-01-05", "10234", "ACME OFFICE SUPPLY", "1234.56")
    result, reasons = grounded(tmp_path, same, same)
    assert len(result.rows) == 1 and "not found on page" in reasons[0]


def test_row_without_check_number_is_grounded_on_date_and_amount(tmp_path):
    result, _ = grounded(tmp_path, row("2024-01-09", "", "TEXAS COMPTROLLER", "4310.00"))
    assert [r.amount for r in result.rows] == [D("4310.00")]


def test_date_forms_are_normalised_before_comparing(tmp_path):
    page = [["REGISTER", fx.HEADER, ("1/5/24", "10234", "ACME", "$10.00")]]
    result = run(tmp_path, FakeProvider(reply([row("2024-01-05", "10234", "ACME", "10.00")])), page)
    assert [r.payment_date for r in result.rows] == [date(2024, 1, 5)]


# ---- voids, totals --------------------------------------------------------------------------


def test_void_rows_go_to_rejects_and_are_counted(tmp_path):
    rows = [
        row("2024-01-05", "10234", "ACME OFFICE SUPPLY", "1234.56", void=True),
        row("2024-01-05", "10235", "CITY WATER DEPARTMENT", "89.10"),
    ]
    result = run(tmp_path, FakeProvider(reply(rows)))
    assert [r.check_number for r in result.rows] == ["10235"]
    assert [r.reason for r in result.rejects] == [VOID_REASON]
    assert (result.void_lines, result.void_total) == (1, D("1234.56"))


def test_a_void_that_is_not_on_the_page_is_not_counted(tmp_path):
    result = run(tmp_path, FakeProvider(reply([row("2024-01-05", "99999", "X", "5.00", True)])))
    assert result.void_lines == 0 and "not found on page" in result.rejects[0].reason


def test_printed_total_is_never_taken_from_the_model(tmp_path):
    result = run(tmp_path, FakeProvider(reply([], printed_total="999.00")))
    assert result.printed_total is None
    voids = run(tmp_path, FakeProvider(), fx.VOIDS)  # the page prints its own Grand Total
    assert voids.printed_total == D(fx.VOIDS_TOTAL)


def test_run_prefers_the_text_methods_printed_total(manifest, tmp_path):
    sha = add_file(manifest, tmp_path, "v.pdf", fx.VOIDS)
    run_text(manifest)
    run_llm(manifest, extractor(FakeProvider()), pages=None)
    totals = manifest.con.execute(
        "SELECT extract_method, printed_total FROM file_extracts WHERE source_sha256 = ? "
        "ORDER BY 1",
        [sha],
    ).fetchall()
    assert totals == [("llm", D(fx.VOIDS_TOTAL)), ("text", D(fx.VOIDS_TOTAL))]


# ---- images ---------------------------------------------------------------------------------


def test_image_page_without_vision_makes_no_call_and_is_unread(tmp_path):
    provider = FakeProvider(supports_images=False)
    result = run(tmp_path, provider, fx.SCANNED)
    assert len(provider.inputs) == 1 and provider.inputs[0].text  # only the text page
    assert result.unread_pages == [2] and result.unread_reason == "model cannot read images"
    assert [r.check_number for r in result.rows] == ["40001", "40002"]
    assert assess(result) == ("partial", "1 page unread: model cannot read images")


@needs_poppler
def test_image_page_with_vision_is_rendered_and_sent(tmp_path):
    canned = reply([row("2024-04-03", "40003", "GAMMA PAVING", "2000.00")])
    provider = FakeProvider(echo, canned)
    result = run(tmp_path, provider, fx.SCANNED)
    image = provider.inputs[1]
    assert image.text is None and image.image_png.startswith(PNG)
    assert [r.check_number for r in result.rows] == ["40001", "40002", "40003"]
    # No text layer to check against, so the row is marked.
    assert result.rows[-1].flags == "image_page"
    assert result.unread_pages == []


# ---- chunking, truncation, errors -----------------------------------------------------------


def long_page(n):
    rows = [(f"01/{i % 28 + 1:02d}/2024", str(20000 + i), f"VENDOR {i}", f"${i + 1}.00")
            for i in range(n)]  # fmt: skip
    return [["REGISTER", fx.HEADER, *rows[:n]]]


def test_long_page_is_sent_in_chunks_of_at_most_max_lines(tmp_path):
    provider = FakeProvider()
    path = fx.write_pdf(tmp_path / "f.pdf", long_page(60))
    result = LlmExtractor(provider, wait=wait_none(), max_lines=25).extract_pdf(path, "a1", "s")
    sizes = [len(p.text.splitlines()) for p in provider.inputs]
    assert max(sizes) <= 25 and len(sizes) == 3
    assert [c.chunk for c in result.calls] == [1, 2, 3]
    assert len(result.rows) == 60 and result.pages_extracted == 1


def test_truncated_reply_is_split_in_half_and_retried_once(tmp_path):
    provider = FakeProvider(reply([], truncated=True))
    result = run(tmp_path, provider)
    first, a, b = provider.inputs
    assert first.text.splitlines() == a.text.splitlines() + b.text.splitlines()
    assert abs(len(a.text.splitlines()) - len(b.text.splitlines())) <= 1
    assert [c.truncated for c in result.calls] == [True, False, False]
    assert len(result.rows) == 5 and result.unread_pages == []


def test_still_truncated_after_the_split_fails_the_page(tmp_path):
    provider = FakeProvider(
        reply([], truncated=True), reply([], truncated=True), echo
    )  # whole chunk, then the first half again, then the second half is fine
    result = run(tmp_path, provider)
    assert result.unread_pages == [1] and "truncated" in result.unread_reason
    assert len(provider.inputs) == 3  # no third level of splitting
    assert assess(result)[0] == "partial"


def test_retryable_errors_are_retried_three_times_then_the_page_fails(tmp_path):
    boom = RetryableError("503")
    provider = FakeProvider(boom, boom, boom, default=echo)
    result = run(tmp_path, provider, [*fx.CLEAN, *fx.CLEAN])
    assert len(provider.inputs) == 4  # 3 attempts on page 1, 1 call on page 2
    assert result.unread_pages == [1] and result.pages_extracted == 1
    assert [c.error is not None for c in result.calls] == [True, False]  # one record per chunk
    assert "after 3 attempts" in result.calls[0].error


def test_a_retryable_error_that_clears_is_not_recorded_as_an_error(tmp_path):
    provider = FakeProvider(RetryableError("429"), echo)
    result = run(tmp_path, provider)
    assert result.unread_pages == [] and [c.error for c in result.calls] == [None]


def test_retry_after_is_respected(tmp_path, monkeypatch):
    slept = []
    monkeypatch.setattr("tenacity.nap.time.sleep", slept.append)
    provider = FakeProvider(RetryableError("429", retry_after=7.0), echo)
    path = fx.write_pdf(tmp_path / "f.pdf", fx.CLEAN)
    LlmExtractor(provider).extract_pdf(path, "a1", "s")  # the default wait, not wait_none
    assert slept == [7.0]


def test_service_down_for_three_pages_stops_the_file(tmp_path):
    boom = RetryableError("connection refused")
    provider = FakeProvider(*[boom] * 12)
    result = run(tmp_path, provider, [*fx.CLEAN] * 5)
    assert len(provider.inputs) == 9 and result.error and "3 pages in a row" in result.error


def test_fatal_error_mid_file_keeps_earlier_rows_and_calls(manifest, tmp_path):
    pages = [*fx.CLEAN, fx.CLEAN[0], fx.CLEAN[0]]
    sha = add_file(manifest, tmp_path, "f.pdf", pages)
    provider = FakeProvider(echo, ProviderError("HTTP 401: bad key"))
    summary = run_llm(manifest, extractor(provider))
    assert len(provider.inputs) == 2  # page 3 was never tried
    assert status(manifest, sha, "llm_status") == "partial"
    reason = status(manifest, sha, "llm_reason")
    assert "bad key" in reason and "stopped" in reason
    assert count(manifest, "rows_extracted") == 5
    errors = manifest.con.execute("SELECT page, error FROM llm_calls ORDER BY page").fetchall()
    assert [p for p, _ in errors] == [1, 2] and errors[0][1] is None and "401" in errors[1][1]
    assert summary.error and "401" in summary.stopped


def test_fatal_error_on_the_first_page_makes_the_file_failed(manifest, tmp_path):
    sha = add_file(manifest, tmp_path, "f.pdf", fx.CLEAN)
    summary = run_llm(manifest, extractor(FakeProvider(ProviderError("HTTP 404: no model"))))
    assert status(manifest, sha, "llm_status") == "failed"
    assert summary.failed == 1 and count(manifest, "llm_calls") == 1


# ---- the quality gate on real pages ---------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["potter_last.pdf", "cass_claims_07_last.pdf", "cass_claims_02_p1-2.pdf"]
)
def test_gate_reconciles_with_a_model_that_reads_like_the_text_method(manifest, name):
    path = REAL / name
    sha = "sha-" + name
    text = extract_pdf(path, "a1", sha)
    by_page: dict[int, list] = {}
    for r in text.rows:
        by_page.setdefault(r.page, []).append(r)

    def model(page: PageInput) -> ProviderReply:
        """A perfect model: returns each row the text method read that is on these lines."""
        facts = [_Facts(t) for t in page.text.splitlines()]
        used: set[int] = set()
        out = []
        for r in by_page.get(page.page, []):
            at = find_line(facts, r.check_number, r.amount, r.payment_date, used)
            if at is not None:
                used.add(at)
                out.append(row(r.payment_date.isoformat(), r.check_number, r.vendor_name,
                               str(r.amount)))  # fmt: skip
        return reply(out)

    manifest.add(
        url="http://x/" + name, agency_id="a1", sha256=sha, content_type="pdf",
        size_bytes=1, etag=None, last_modified=None, raw_path=path,
    )  # fmt: skip
    run_text(manifest)
    summary = run_llm(manifest, extractor(FakeProvider(default=model)))
    assert summary.rows == len(text.rows)
    assert status(manifest, sha, "llm_status") == status(manifest, sha)  # same verdict
    llm_keys = set(
        manifest.con.execute(
            "SELECT check_number, payment_date, amount FROM rows_extracted "
            "WHERE extract_method = 'llm'"
        ).fetchall()
    )
    assert llm_keys == keys(text.rows)


def test_a_model_that_drops_rows_fails_the_total_check(manifest, tmp_path):
    sha = add_file(manifest, tmp_path, "v.pdf", fx.VOIDS)
    run_text(manifest)

    def lossy(page):
        full = echo(page)
        full.data["rows"] = full.data["rows"][:-1]  # forgets the last payment
        return full

    run_llm(manifest, extractor(FakeProvider(default=lossy)))
    assert status(manifest, sha, "llm_status") == "suspect"
    assert "total mismatch" in status(manifest, sha, "llm_reason")


# ---- which pages are read -------------------------------------------------------------------


def test_pages_option_reads_only_those_pages_and_the_file_is_partial(manifest, tmp_path):
    sha = add_file(manifest, tmp_path, "f.pdf", [*fx.CLEAN, *fx.CLEAN, *fx.CLEAN])
    provider = FakeProvider()
    run_llm(manifest, extractor(provider), pages={2})
    assert [p.page for p in provider.inputs] == [2]
    assert status(manifest, sha, "llm_status") == "partial"
    assert status(manifest, sha, "llm_reason") == "sampled 1 of 3 pages"
    assert manifest.con.execute("SELECT DISTINCT page FROM row_sources").fetchall() == [(2,)]


def test_limit_pages_is_a_hard_cap_over_the_whole_run(manifest, tmp_path):
    a = add_file(manifest, tmp_path, "a.pdf", [*fx.CLEAN] * 3, url="http://x/a.pdf")
    b = add_file(manifest, tmp_path, "b.pdf", [*fx.CLEAN] * 3, url="http://x/b.pdf")
    provider = FakeProvider()
    summary = run_llm(manifest, extractor(provider), limit_pages=4)
    assert len(provider.inputs) == 4
    assert status(manifest, a, "llm_status") == "done"  # all 3 of its pages fit
    assert status(manifest, b, "llm_status") == "partial"  # 1 of 3
    assert status(manifest, b, "llm_reason") == "sampled 1 of 3 pages"
    assert summary.pages == 4
    again = run_llm(manifest, extractor(provider), limit_pages=2, force=True)
    assert again.pages == 2


def test_files_after_the_limit_are_left_untouched(manifest, tmp_path):
    a = add_file(manifest, tmp_path, "a.pdf", [*fx.CLEAN] * 2, url="http://x/a.pdf")
    b = add_file(manifest, tmp_path, "b.pdf", [*fx.CLEAN] * 2, url="http://x/b.pdf")
    summary = run_llm(manifest, extractor(FakeProvider()), limit_pages=2)
    assert status(manifest, a, "llm_status") == "done"
    assert status(manifest, b, "llm_status") is None
    assert summary.stopped.startswith("page limit") and not summary.error


def test_only_suspect_selects_files_the_text_method_doubted(manifest, tmp_path):
    clean = add_file(manifest, tmp_path, "c.pdf", fx.CLEAN, url="http://x/c.pdf")
    scan = add_file(manifest, tmp_path, "s.pdf", fx.SCANNED, url="http://x/s.pdf")
    bad = add_file(manifest, tmp_path, "b.pdf", fx.BAD_LINES, url="http://x/b.pdf")
    run_text(manifest)
    assert status(manifest, clean) == "done"
    assert status(manifest, scan) == "partial" and status(manifest, bad) == "suspect"
    run_llm(manifest, extractor(FakeProvider(supports_images=False)), only_suspect=True)
    assert status(manifest, clean, "llm_status") is None
    assert status(manifest, scan, "llm_status") == "partial"
    assert status(manifest, bad, "llm_status") is not None


def test_llm_never_picks_up_skipped_or_duplicate_files(manifest):
    for sha, st in (("s1", "skipped"), ("s2", "duplicate"), ("s3", "suspect"), ("s4", None)):
        manifest.add(
            url="http://x/" + sha, agency_id="a1", sha256=sha, content_type="pdf", size_bytes=1,
            etag=None, last_modified=None, raw_path=Path("x"),
        )  # fmt: skip
        manifest.set_status("http://x/" + sha, sha, "extract_status", st) if st else None
    got = {f.sha256 for f in manifest.files_to_extract(None, True, status_col="llm_status")}
    assert got == {"s3", "s4"}
    got = {f.sha256 for f in manifest.files_to_extract(None, False, status_col="llm_status")}
    assert got == {"s3", "s4"}


def test_rerun_appends_llm_calls_and_replaces_rows(manifest, tmp_path):
    add_file(manifest, tmp_path, "f.pdf", fx.CLEAN)
    run_llm(manifest, extractor(FakeProvider()), run_id="run-1")
    run_llm(manifest, extractor(FakeProvider()), run_id="run-2", force=True)
    assert count(manifest, "rows_extracted") == 5 and count(manifest, "row_sources") == 5
    assert manifest.con.execute(
        "SELECT run_id, count(*) FROM llm_calls GROUP BY 1 ORDER BY 1"
    ).fetchall() == [("run-1", 1), ("run-2", 1)]


def test_cost_is_computed_only_when_both_prices_are_set(manifest, tmp_path):
    add_file(manifest, tmp_path, "f.pdf", fx.CLEAN)
    run_llm(manifest, extractor(FakeProvider(reply([], tokens=(2_000_000, 1_000_000)))))
    assert manifest.con.execute("SELECT cost_usd FROM llm_calls").fetchone() == (None,)
    summary = run_llm(
        manifest, extractor(FakeProvider(reply([], tokens=(2_000_000, 1_000_000)))),
        force=True, price_in=D("3"), price_out=D("15"),
    )  # fmt: skip
    costs = manifest.con.execute("SELECT cost_usd FROM llm_calls ORDER BY created_at").fetchall()
    assert costs[-1] == (D("21.000000"),) and summary.cost == D("21")
    assert "cost_usd=21.0000" in summary.line()
    assert "input_tokens=2000000 output_tokens=1000000" in summary.line()


def test_text_method_alone_needs_neither_extra(tmp_path):
    import subprocess
    import sys

    code = (
        "import sys; sys.modules['anthropic'] = None; sys.modules['pytesseract'] = None; "
        "sys.modules['pdf2image'] = None; "
        "from crp.extract.runner import run_text; import crp.cli; "
        "assert 'crp.extract.llm' not in sys.modules and 'crp.extract.ocr' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


# ---- the CLI --------------------------------------------------------------------------------


def cli_env(tmp_path, monkeypatch, provider):
    from crp.extract import llm

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_MODEL", "fake-model-1")
    monkeypatch.setattr(llm, "make_provider", lambda settings: provider)
    m = Manifest("data/state.duckdb")
    add_file(m, tmp_path, "f.pdf", [*fx.CLEAN] * 3)
    m.close()


def test_cli_extract_llm_pages_and_summary_line(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from crp.cli import app

    provider = FakeProvider()
    cli_env(tmp_path, monkeypatch, provider)
    out = CliRunner().invoke(app, ["extract", "--method", "llm", "--pages", "1-2,3"])
    assert out.exit_code == 0, out.output
    assert "provider=fake model=fake-model-1 calls=3" in out.output
    assert "input_tokens=300 output_tokens=60" in out.output
    out = CliRunner().invoke(app, ["extract", "--method", "llm", "--force", "--limit-pages", "1"])
    assert out.exit_code == 0 and "rows=5" in out.output


@pytest.mark.parametrize(
    "args",
    [
        ["--pages", "x"], ["--pages", "3-1"], ["--pages", "0"], ["--limit-pages", "0"],
        ["--dpi", "100"], ["--force", "--retry-failed"],
    ],
)  # fmt: skip
def test_cli_rejects_bad_options(tmp_path, monkeypatch, args):
    from typer.testing import CliRunner

    from crp.cli import app

    cli_env(tmp_path, monkeypatch, FakeProvider())
    assert CliRunner().invoke(app, ["extract", "--method", "llm", *args]).exit_code == 2


def test_cli_pages_only_for_llm(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from crp.cli import app

    monkeypatch.chdir(tmp_path)
    assert CliRunner().invoke(app, ["extract", "--method", "text", "--pages", "1"]).exit_code == 2
