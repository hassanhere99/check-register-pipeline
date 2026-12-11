import logging
from datetime import date, datetime
from pathlib import Path
from typing import Annotated

import typer

from crp import evaluate as ev
from crp import gold as goldmod
from crp import load_bq
from crp.agencies import check_agencies, final_agency_ids, read_agencies
from crp.config import get_settings
from crp.crawl import Crawler, read_sources
from crp.export import FORMATS, ExportError, export_all, vendor_scope
from crp.extract.layouts import GENERIC, LAYOUTS
from crp.extract.runner import run_text
from crp.finalize import finalize as finalize_rows
from crp.manifest import Manifest
from crp.match import BIG_BLOCK, match_vendors
from crp.payee_kinds import read_rules
from crp.query import QueryError, connect, run_file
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
    no_totals: Annotated[
        bool, typer.Option("--no-totals", help="Skip the printed-total comparison (no pdftotext)")
    ] = False,
) -> None:
    """Validate the gold CSV; per page: rows, sum and agreement with printed check totals.

    Without pdftotext the printed totals cannot be compared: that is a warning and exit code 2,
    unless --no-totals says the comparison is not wanted."""
    if not gold.exists():
        typer.echo(f"No gold file at {gold}.", err=True)
        raise typer.Exit(2)
    settings = get_settings(require_email=False)
    manifest = Manifest(settings.db_path)
    try:
        Staging(manifest.con)  # makes sure the tables exist
        rows = ev.load_gold(gold, _known_shas(manifest))
        infos = ev.file_infos(manifest.con)
        lines, bad = goldmod.check_gold(
            manifest.con, rows, settings.raw_dir, compare_totals=not no_totals
        )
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
    if not no_totals and not goldmod.pdftotext_available():
        typer.echo(
            f"warning: printed-total comparison SKIPPED. {goldmod.PDFTOTEXT_HINT} "
            "Or pass --no-totals to check without it.",
            err=True,
        )
        raise typer.Exit(2)


@app.command()
def finalize() -> None:
    """One row per distinct payment into rows_final, from one method per file. Rebuilt each run."""
    settings = get_settings(require_email=False)
    if not settings.payee_kinds_csv.exists():
        typer.echo(f"No payee kind rules at {settings.payee_kinds_csv}.", err=True)
        raise typer.Exit(2)
    rules = read_rules(settings.payee_kinds_csv)
    manifest = Manifest(settings.db_path)
    try:
        s = finalize_rows(manifest.con, rules)
    finally:
        manifest.close()
    used = ", ".join(f"{m}={n}" for m, n in s["files"].items())
    typer.echo(f"files by chosen method: {used}; contributing nothing: {s['unused_files']}")
    typer.echo(f"{'agency':<12}{'status':<12}{'payee_kind':<13}{'rows':>8}{'total':>16}")
    for agency, status, kind, n, total in s["groups"]:
        typer.echo(f"{agency:<12}{status:<12}{kind:<13}{n:>8}{total:>16,.2f}")
    typer.echo(f"rows_final: {s['rows']} rows ({s['multi_source']} linked to more than one file)")
    typer.echo("vendors tables are now empty. Run `crp match` next, it fills vendor_id.")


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
    by_reason = ", ".join(f"{r}: {n}" for r, n in sorted(s["review_by_reason"].items()))
    typer.echo(
        f"review pairs (not merged): {s['review_pairs']} ({by_reason}), "
        "see table vendor_review_pairs"
    )


def _export(settings, fmt: str = "parquet") -> dict:
    """Write the export files from state.duckdb. Exits with 2 if the data is not ready."""
    if not settings.agencies_csv.exists():
        typer.echo(f"No agency master at {settings.agencies_csv}.", err=True)
        raise typer.Exit(2)
    names = {a["agency_id"]: a["name"] for a in read_agencies(settings.agencies_csv)}
    manifest = Manifest(settings.db_path)
    try:
        files = export_all(manifest.con, settings.export_dir, names, fmt)
        typer.echo(f"vendor_scope={vendor_scope(manifest.con)} (the scope `crp match` used)")
        return files
    except ExportError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from None
    finally:
        manifest.close()


@app.command()
def export(
    fmt: Annotated[
        str, typer.Option("--format", help="parquet (default; what `crp load` sends) or csv")
    ] = "parquet",
) -> None:
    """Write data/export/<table>.parquet (or .csv): payments, payment_sources, vendors, ..."""
    if fmt not in FORMATS:
        typer.echo(f"Unknown format {fmt!r}. Use parquet or csv.", err=True)
        raise typer.Exit(2)
    files = _export(get_settings(require_email=False), fmt)
    for path, n in files.values():
        typer.echo(f"{path}: {n} rows")


@app.command()
def query(
    sql_file: Annotated[Path, typer.Argument(help="An SQL file, e.g. sql/top_vendors.sql")],
    limit: Annotated[int, typer.Option("--limit", help="Rows to print")] = 25,
) -> None:
    """Run an SQL file with DuckDB over the export files (tables named as in BigQuery)."""
    settings = get_settings(require_email=False)
    try:
        con = connect(settings.export_dir)
        for line in run_file(con, sql_file, limit):
            typer.echo(line)
    except QueryError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from None


@app.command()
def load(
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Export and print the plan. No BigQuery, no login")
    ] = False,
) -> None:
    """Export Parquet, then replace the BigQuery tables with load jobs. Needs the bigquery extra."""
    settings = get_settings(require_email=False)
    files = _export(settings, "parquet")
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
    try:
        client = load_bq.make_client(settings.gcp_project)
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
