import logging
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated

import typer

from crp import evaluate as ev
from crp.config import get_settings
from crp.crawl import Crawler, read_sources
from crp.extract.llm import make_extractor
from crp.extract.ocr import DEFAULT_DPI
from crp.extract.runner import run_llm, run_ocr, run_text
from crp.manifest import Manifest
from crp.staging import Staging
from crp.validate import Rules, summarize, validate_all

METHODS = ("text", "ocr", "llm")
DEFAULT_GOLD = Path("data/gold/gold_rows.csv")

app = typer.Typer(help="check-register-pipeline", no_args_is_help=True)


@app.callback()
def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")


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


@app.command()
def extract(
    method: str = typer.Option(..., "--method", help="Extraction method: text, ocr or llm"),
    agency: str = typer.Option(None, "--agency", help="Only extract this agency_id"),
    force: bool = typer.Option(False, "--force", help="Redo files that already have a status"),
    dpi: int = typer.Option(DEFAULT_DPI, "--dpi", help="ocr: render resolution"),
    all_pages: bool = typer.Option(False, "--all-pages", help="ocr: also OCR pages with text"),
) -> None:
    """Pull payment rows out of PDFs in the manifest into the staging tables."""
    if method not in METHODS:
        typer.echo(f"Unknown method {method!r}. Use one of: {', '.join(METHODS)}.", err=True)
        raise typer.Exit(2)
    settings = get_settings(require_email=False)  # extract makes no crawl requests
    extractor = make_extractor(settings.llm_model) if method == "llm" else None
    manifest = Manifest(settings.db_path)
    try:
        if method == "ocr":
            summary = run_ocr(manifest, agency=agency, force=force, dpi=dpi, all_pages=all_pages)
        elif extractor:
            summary = run_llm(manifest, extractor, agency=agency, force=force)
        else:
            summary = run_text(manifest, agency=agency, force=force)
    finally:
        manifest.close()
    typer.echo(summary.line())
    if summary.failed:
        raise typer.Exit(1)


@app.command()
def validate(
    method: str = typer.Option(None, "--method", help="Only this method (default: every method)"),
    min_date: str = typer.Option("2000-01-01", "--min-date", help="Earliest plausible date"),
    max_date: str = typer.Option(None, "--max-date", help="Latest plausible date (default today)"),
    tolerance: str = typer.Option("0.00", "--tolerance", help="Allowed gap to the printed total"),
) -> None:
    """Flag suspicious rows and files in the staging tables. Nothing is changed or deleted."""
    if method and method not in METHODS:
        typer.echo(f"Unknown method {method!r}. Use one of: {', '.join(METHODS)}.", err=True)
        raise typer.Exit(2)
    try:
        rules = Rules(
            min_date=date.fromisoformat(min_date),
            max_date=date.fromisoformat(max_date) if max_date else None,
            total_tolerance=Decimal(tolerance),
        )
    except ValueError as e:  # bad date; Decimal's InvalidOperation is not a ValueError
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
    gold_rows = ev.load_gold(gold)
    if not gold_rows:
        typer.echo(f"{gold} has no rows yet. See data/gold/README.md.", err=True)
        raise typer.Exit(2)
    settings = get_settings(require_email=False)
    manifest = Manifest(settings.db_path)
    try:
        Staging(manifest.con)  # makes sure the tables exist
        table, mismatches, tier = ev.run_eval(
            manifest.con, gold_rows, methods,
            settings.llm_price_in_per_mtok, settings.llm_price_out_per_mtok,
        )  # fmt: skip
        spend = ev.llm_total_spend(
            manifest.con, {(g.sha, g.page) for g in gold_rows},
            settings.llm_price_in_per_mtok, settings.llm_price_out_per_mtok,
        )  # fmt: skip
    finally:
        manifest.close()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = settings.data_dir / "eval"
    ev.write_csv(out / f"eval_{stamp}.csv", ev.TABLE_COLUMNS, table)
    ev.write_csv(out / f"mismatches_{stamp}.csv", ev.MISMATCH_COLUMNS, mismatches)
    typer.echo(ev.format_table(table))
    typer.echo("")
    zeros = sum(int(r.get("check_number_leading_zero_only") or 0) for r in table)
    if zeros:
        typer.echo(
            f"check_number_leading_zero_only: {zeros} check numbers differ from gold only by "
            "leading zeros. Counted as wrong, but check the gold file (spreadsheets drop zeros)."
        )
    typer.echo(f"LLM spend on gold pages, re-runs included: {spend}")
    typer.echo(
        "Tiered estimate (text first, LLM only for pages that fail validation). "
        "ESTIMATE from the gold pages only, a small sample."
    )
    if tier["share"] is None:
        typer.echo("  not available: needs gold pages processed by both text and llm")
    else:
        typer.echo(
            f"  {tier['failed']} of {tier['pages']} gold pages failed text validation "
            f"({tier['share']:.1%}), estimated cost per page: {tier['cost']}"
        )
    typer.echo(f"Wrote {out}/eval_{stamp}.csv and mismatches_{stamp}.csv ({len(mismatches)} lines)")
