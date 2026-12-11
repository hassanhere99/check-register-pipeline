import logging
from datetime import date, datetime
from pathlib import Path
from typing import Annotated

import typer

from crp import evaluate as ev
from crp import gold as goldmod
from crp.config import get_settings
from crp.crawl import Crawler, read_sources
from crp.extract.layouts import GENERIC, LAYOUTS
from crp.extract.runner import run_text
from crp.manifest import Manifest
from crp.staging import Staging
from crp.validate import Rules, summarize, validate_all

METHODS = ("text", "ocr", "llm")
DEFAULT_GOLD = Path("data/gold/gold_rows.csv")

app = typer.Typer(help="check-register-pipeline", no_args_is_help=True)


@app.callback()
def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one INFO line per model call is noise


@app.command()
def crawl(agency: str = typer.Option(None, "--agency", help="Only crawl this agency_id")) -> None:
    """Fetch every source in sources.csv and save new files under data/raw/."""
    settings = get_settings()
    sources = read_sources(settings.sources_csv)
    if agency:
        sources = [s for s in sources if s.agency_id == agency]
        if not sources:
            typer.echo(f"No source with agency_id {agency!r}", err=True)
            raise typer.Exit(2)
    manifest = Manifest(settings.db_path)
    try:
        summary = Crawler(manifest, settings.raw_dir, settings.user_agent).run(sources)
    finally:
        manifest.close()
    typer.echo(summary.line())
    if summary.failed:
        raise typer.Exit(1)


def _parse_pages(spec: str) -> set[int]:
    """'1-3,7' to {1, 2, 3, 7}."""
    pages: set[int] = set()
    try:
        for part in spec.split(","):
            low, _, high = part.strip().partition("-")
            first, last = int(low), int(high or low)
            if first < 1 or last < first:
                raise ValueError(part)
            pages.update(range(first, last + 1))
    except ValueError:
        typer.echo(f"Bad --pages {spec!r}. Use numbers and ranges like 1-3,7.", err=True)
        raise typer.Exit(2) from None
    return pages


@app.command()
def extract(
    method: str = typer.Option(..., "--method", help="Extraction method: text, ocr or llm"),
    agency: str = typer.Option(None, "--agency", help="Only extract this agency_id"),
    force: bool = typer.Option(False, "--force", help="Redo every file, whatever its status"),
    retry_failed: bool = typer.Option(
        False, "--retry-failed", help="Redo only files whose status is failed or suspect"
    ),
    dpi: int = typer.Option(300, "--dpi", help="ocr: resolution pages are rendered at"),
    only_suspect: bool = typer.Option(
        False,
        "--only-suspect",
        help="llm: only files whose text status is suspect, failed or partial",
    ),
    pages: str = typer.Option(
        None, "--pages", help="llm: only these pages of each file, e.g. 1-3,7"
    ),
    limit_pages: int = typer.Option(
        None, "--limit-pages", min=1, help="llm: read at most this many pages in the whole run"
    ),
) -> None:
    """Pull payment rows out of PDFs in the manifest into the staging tables."""
    if method not in METHODS:
        typer.echo(f"Unknown method {method!r}. Use one of: {', '.join(METHODS)}.", err=True)
        raise typer.Exit(2)
    if force and retry_failed:
        typer.echo("Use --force or --retry-failed, not both.", err=True)
        raise typer.Exit(2)
    for flag, value, only in (
        ("--dpi", dpi != 300, "ocr"),
        ("--only-suspect", only_suspect, "llm"),
        ("--pages", pages is not None, "llm"),
        ("--limit-pages", limit_pages is not None, "llm"),
    ):
        if value and method != only:
            typer.echo(f"{flag} is only for --method {only}.", err=True)
            raise typer.Exit(2)
    page_set = _parse_pages(pages) if pages is not None else None
    settings = get_settings(require_email=False)  # extract makes no requests to sites
    layouts = {}
    if settings.sources_csv.exists():
        for s in read_sources(settings.sources_csv):
            if s.layout and s.layout != GENERIC and s.layout not in LAYOUTS:
                typer.echo(f"Unknown layout {s.layout!r} for {s.agency_id}", err=True)
                raise typer.Exit(2)
            if s.layout:
                layouts.setdefault(s.agency_id, s.layout)
    extractor = None
    if method == "llm":
        from crp.extract.llm import LlmExtractor, make_provider  # lazy: llm needs no OCR extra

        extractor = LlmExtractor(make_provider(settings), image_dpi=settings.llm_image_dpi)
    manifest = Manifest(settings.db_path)
    try:
        if method == "ocr":
            from crp.extract.runner import run_ocr

            summary = run_ocr(
                manifest, agency=agency, force=force, retry_failed=retry_failed,
                layouts=layouts, dpi=dpi,
            )  # fmt: skip
        elif extractor:
            from crp.extract.runner import run_llm

            summary = run_llm(
                manifest, extractor, agency=agency, force=force, retry_failed=retry_failed,
                only_suspect=only_suspect, pages=page_set, limit_pages=limit_pages,
                price_in=settings.llm_price_in_per_mtok, price_out=settings.llm_price_out_per_mtok,
            )  # fmt: skip
        else:
            summary = run_text(
                manifest, agency=agency, force=force, retry_failed=retry_failed, layouts=layouts
            )
    finally:
        manifest.close()
    typer.echo(summary.line())
    if summary.failed or summary.error:
        raise typer.Exit(1)


@app.command()
def validate(
    method: str = typer.Option(None, "--method", help="Only this method (default: every method)"),
    min_date: str = typer.Option("2000-01-01", "--min-date", help="Earliest plausible date"),
    max_date: str = typer.Option(None, "--max-date", help="Latest plausible date (default today)"),
) -> None:
    """Flag suspicious rows and files in the staging tables. Nothing is changed or deleted."""
    if method and method not in METHODS:
        typer.echo(f"Unknown method {method!r}. Use one of: {', '.join(METHODS)}.", err=True)
        raise typer.Exit(2)
    try:
        rules = Rules(
            min_date=date.fromisoformat(min_date),
            max_date=date.fromisoformat(max_date) if max_date else None,
        )
    except ValueError as e:
        typer.echo(f"Bad option: {e}", err=True)
        raise typer.Exit(2) from None
    settings = get_settings(require_email=False)
    manifest = Manifest(settings.db_path)
    try:
        validate_all(manifest.con, rules, method)
        for line in summarize(manifest.con, method):
            typer.echo(line)
    finally:
        manifest.close()


@app.command("eval")
def eval_(
    method: Annotated[
        list[str] | None, typer.Option("--method", help="Repeat for several (default: all)")
    ] = None,
    gold: Annotated[Path, typer.Option("--gold", help="Gold set CSV")] = DEFAULT_GOLD,
) -> None:
    """Score extraction methods against the hand-typed gold set. Only reads staging."""
    methods = list(method) if method else list(METHODS)
    bad = [m for m in methods if m not in METHODS]
    if bad:
        typer.echo(f"Unknown method {bad[0]!r}. Use one of: {', '.join(METHODS)}.", err=True)
        raise typer.Exit(2)
    if not gold.exists():
        typer.echo(f"No gold file at {gold}. See data/gold/README.md.", err=True)
        raise typer.Exit(2)
    settings = get_settings(require_email=False)
    manifest = Manifest(settings.db_path)
    try:
        Staging(manifest.con)  # makes sure the tables exist
        gold_rows = ev.load_gold(gold, _known_shas(manifest))
        if not gold_rows:
            typer.echo(f"{gold} has no rows yet. See data/gold/README.md.", err=True)
            raise typer.Exit(2)
        report = ev.run_eval(
            manifest.con, gold_rows, methods,
            settings.llm_price_in_per_mtok, settings.llm_price_out_per_mtok,
        )  # fmt: skip
    finally:
        manifest.close()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = settings.data_dir / "eval"
    ev.write_csv(out / f"eval_{stamp}.csv", ev.TABLE_COLUMNS, report.table)
    ev.write_csv(out / f"mismatches_{stamp}.csv", ev.MISMATCH_COLUMNS, report.mismatches)
    typer.echo(ev.format_table(report.table))
    typer.echo("")
    for note in report.notes:
        typer.echo(note)
    typer.echo(
        f"Wrote {out}/eval_{stamp}.csv and mismatches_{stamp}.csv ({len(report.mismatches)} lines)"
    )


def _known_shas(manifest: Manifest) -> set[str]:
    return {r[0] for r in manifest.con.execute("SELECT DISTINCT sha256 FROM files").fetchall()}


gold_app = typer.Typer(help="Build and check the gold set", no_args_is_help=True)
app.add_typer(gold_app, name="gold")


@gold_app.command("draft")
def gold_draft(
    file: Annotated[str, typer.Option("--file", help="File sha256 or a unique prefix")],
    page: Annotated[list[int], typer.Option("--page", help="PDF page, 1-based. Repeat.")],
    out_dir: Annotated[Path, typer.Option("--out-dir")] = Path("data/gold"),
) -> None:
    """Write a pre-filled gold CSV per page from raw pdftotext. Every row is UNVERIFIED."""
    settings = get_settings(require_email=False)
    manifest = Manifest(settings.db_path)
    try:
        pdf = goldmod.resolve_file(manifest.con, file, settings.raw_dir)
    finally:
        manifest.close()
    for n in page:
        rows, totals = goldmod.draft_page(pdf, n)
        path = out_dir / f"draft_{pdf.sha[:8]}_p{n}.csv"
        goldmod.write_draft(path, rows)
        unparsed = sum("unparsed:" in r["notes"] for r in rows)
        typer.echo(
            f"{path}: {len(rows)} lines drafted ({unparsed} unparsed), "
            f"{totals} printed per-check totals on the page"
        )
    typer.echo(
        "Every row is marked UNVERIFIED. Open the PDF page, check each field of each row (and "
        "add any payment line the draft missed), fix it, remove UNVERIFIED from notes, then "
        "append the rows to data/gold/gold_rows.csv and run `crp gold check`."
    )


@gold_app.command("check")
def gold_check(
    gold: Annotated[Path, typer.Option("--gold", help="Gold set CSV")] = DEFAULT_GOLD,
) -> None:
    """Validate the gold CSV; per page: rows, sum and agreement with printed check totals."""
    if not gold.exists():
        typer.echo(f"No gold file at {gold}.", err=True)
        raise typer.Exit(2)
    settings = get_settings(require_email=False)
    manifest = Manifest(settings.db_path)
    try:
        Staging(manifest.con)  # makes sure the tables exist
        rows = ev.load_gold(gold, _known_shas(manifest))
        infos = ev.file_infos(manifest.con)
        lines, bad = goldmod.check_gold(manifest.con, rows, settings.raw_dir)
    finally:
        manifest.close()
    for w in ev.gold_warnings(rows, infos):
        typer.echo(f"warning: {w}")
    for line in lines:
        typer.echo(line)
    n_pages = len({(r.sha, r.page) for r in rows})
    typer.echo(f"{len(rows)} rows on {n_pages} pages")
    if bad:
        typer.echo(f"{bad} check totals do not agree: compare those rows with the PDF.", err=True)
        raise typer.Exit(1)
