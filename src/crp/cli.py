import logging
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated

import typer

from crp import evaluate as ev
from crp import load_bq
from crp.agencies import check_agencies, final_agency_ids, read_agencies
from crp.config import get_settings
from crp.crawl import Crawler, read_sources
from crp.export import ExportError, export_all, vendor_scope
from crp.extract.llm import make_extractor
from crp.extract.ocr import DEFAULT_DPI
from crp.extract.runner import run_llm, run_ocr, run_text
from crp.finalize import finalize as finalize_rows
from crp.manifest import Manifest
from crp.match import BIG_BLOCK, match_vendors
from crp.staging import Staging
from crp.validate import Rules, summarize, validate_all

METHODS = ("text", "ocr", "llm")
DEFAULT_GOLD = Path("data/gold/gold_rows.csv")

app = typer.Typer(help="check-register-pipeline", no_args_is_help=True)
agencies_app = typer.Typer(help="The agency master (agencies.csv)", no_args_is_help=True)
app.add_typer(agencies_app, name="agencies")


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


@app.command()
def finalize(
    tolerance: str = typer.Option("0.00", "--tolerance", help="Allowed gap to the printed total"),
) -> None:
    """Choose each page's rows from one method and write rows_final. Rebuilt on every run."""
    try:
        rules = Rules(total_tolerance=Decimal(tolerance))
    except ArithmeticError:  # Decimal's InvalidOperation
        typer.echo(f"Bad option: --tolerance {tolerance!r} is not a number", err=True)
        raise typer.Exit(2) from None
    settings = get_settings(require_email=False)
    manifest = Manifest(settings.db_path)
    try:
        s = finalize_rows(manifest.con, rules)
    finally:
        manifest.close()
    for sha, pages in s["missing"].items():
        typer.echo(
            f"WARNING {sha[:12]}: no method read page(s) {', '.join(map(str, pages))}, "
            "file is unverified",
            err=True,
        )
    typer.echo(
        f"files: verified={s['verified']} unverified={s['unverified']} no_rows={s['no_rows']}"
    )
    typer.echo(f"rows_final: {s['rows']} rows. Run `crp match` next, it fills vendor_id.")


@app.command()
def match(
    scope: Annotated[
        str, typer.Option("--scope", help="agency (default): vendors never merge across agencies")
    ] = "agency",
) -> None:
    """Standardised vendor names -> vendors. Needs `crp finalize` first."""
    if scope not in ("agency", "global"):
        typer.echo(f"Unknown scope {scope!r}. Use agency or global.", err=True)
        raise typer.Exit(2)
    settings = get_settings(require_email=False)
    manifest = Manifest(settings.db_path)
    try:
        Staging(manifest.con)
        if not manifest.con.execute("SELECT count(*) FROM rows_final").fetchone()[0]:
            typer.echo("rows_final is empty. Run `crp finalize` first.", err=True)
            raise typer.Exit(2)
        try:
            s = match_vendors(manifest.con, settings.merge_at, settings.review_at, scope)
        except ValueError as e:
            typer.echo(str(e), err=True)
            raise typer.Exit(2) from None
    finally:
        manifest.close()
    typer.echo(f"scope={scope} merge_at={settings.merge_at:g} review_at={settings.review_at:g}")
    typer.echo(
        f"rows: {s['rows']}, names before merge: {s['names']}, vendors after merge: {s['vendors']}"
    )
    typer.echo(
        f"blocks: {s['blocks']}, largest: {s['largest_key']!r} with {s['largest_size']} names, "
        f"pairs scored: {s['pairs_scored']}"
    )
    if s["largest_size"] > BIG_BLOCK:
        typer.echo(
            f"WARNING largest block has more than {BIG_BLOCK} names, matching will be slow "
            "and the key is too coarse for this data",
            err=True,
        )
    typer.echo(f"review pairs (not merged): {s['review_pairs']}, see table vendor_review_pairs")


def _export(settings) -> dict:
    """Write the three Parquet files from state.duckdb. Exits with 2 if the data is not ready."""
    if not settings.agencies_csv.exists():
        typer.echo(f"No agency master at {settings.agencies_csv}.", err=True)
        raise typer.Exit(2)
    names = {a["agency_id"]: a["name"] for a in read_agencies(settings.agencies_csv)}
    manifest = Manifest(settings.db_path)
    try:
        Staging(manifest.con)
        if not manifest.con.execute("SELECT count(*) FROM rows_final").fetchone()[0]:
            typer.echo("rows_final is empty. Run `crp finalize` and `crp match` first.", err=True)
            raise typer.Exit(2)
        try:
            files = export_all(manifest.con, settings.export_dir, names)
            scope = vendor_scope(manifest.con)
        except ExportError as e:
            typer.echo(str(e), err=True)
            raise typer.Exit(2) from None
    finally:
        manifest.close()
    typer.echo(f"vendor_scope={scope} (the scope `crp match` used, in payments.vendor_scope)")
    return files


@app.command()
def export() -> None:
    """Write data/export/{payments,vendors,vendor_aliases}.parquet, one row per payment."""
    files = _export(get_settings(require_email=False))
    for path, n in files.values():
        typer.echo(f"{path}: {n} rows")


@app.command()
def load(
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Export and print the plan. No BigQuery, no login")
    ] = False,
) -> None:
    """Export, then replace the BigQuery tables with load jobs (sandbox: no DML, no streaming)."""
    settings = get_settings(require_email=False)
    files = _export(settings)
    counts = {name: n for name, (_, n) in files.items()}
    if dry_run:
        typer.echo(
            f"DRY RUN, nothing sent. Target: "
            f"{settings.gcp_project or '<GCP_PROJECT not set>'}.{settings.bq_dataset} "
            f"({settings.bq_location})"
        )
        for line in load_bq.dry_run_lines(counts, settings.bq_partitioning):
            typer.echo(line)
        return
    if not settings.gcp_project:
        typer.echo("Set GCP_PROJECT in .env or as an environment variable.", err=True)
        raise typer.Exit(2)
    if settings.bq_partitioning == "month":
        typer.echo(f"WARNING {load_bq.PARTITION_WARNING}", err=True)
    client = load_bq.make_client(settings.gcp_project)
    try:
        loaded = load_bq.load_tables(
            client, settings.gcp_project, settings.bq_dataset, settings.bq_location,
            {name: path for name, (path, _) in files.items()}, counts, settings.bq_partitioning,
        )  # fmt: skip
    except load_bq.LoadError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(1) from None
    typer.echo(f"Loaded into {settings.gcp_project}.{settings.bq_dataset}:")
    for name, n in loaded.items():
        typer.echo(f"  {name}: {n} rows (table metadata)")
    typer.echo(load_bq.SANDBOX_NOTE)


@agencies_app.command("check")
def agencies_check() -> None:
    """Check agencies.csv against sources.csv and rows_final. Exit 1 if anything is wrong."""
    settings = get_settings(require_email=False)
    if not settings.agencies_csv.exists():
        typer.echo(f"No agency master at {settings.agencies_csv}.", err=True)
        raise typer.Exit(2)
    agencies = read_agencies(settings.agencies_csv)
    source_ids = {s.agency_id for s in read_sources(settings.sources_csv)}
    final_ids: set[str] = set()
    if settings.db_path.exists():
        manifest = Manifest(settings.db_path)
        try:
            Staging(manifest.con)
            final_ids = final_agency_ids(manifest.con)
        finally:
            manifest.close()
    problems = check_agencies(agencies, source_ids, final_ids)
    for p in problems:
        typer.echo(f"PROBLEM {p}")
    typer.echo(f"{len(agencies)} agencies, {len(problems)} problem(s)")
    if problems:
        raise typer.Exit(1)
