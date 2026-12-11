import logging

import typer

from crp.config import get_settings
from crp.crawl import Crawler, read_sources
from crp.extract.layouts import GENERIC, LAYOUTS
from crp.extract.runner import run_text
from crp.manifest import Manifest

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
    method: str = typer.Option(..., "--method", help="Extraction method: text"),
    agency: str = typer.Option(None, "--agency", help="Only extract this agency_id"),
    force: bool = typer.Option(False, "--force", help="Redo every file, whatever its status"),
    retry_failed: bool = typer.Option(
        False, "--retry-failed", help="Redo only files whose status is failed or suspect"
    ),
) -> None:
    """Pull payment rows out of PDFs in the manifest into the staging tables."""
    if method != "text":
        typer.echo(f"Unknown method {method!r}. Only 'text' exists so far.", err=True)
        raise typer.Exit(2)
    if force and retry_failed:
        typer.echo("Use --force or --retry-failed, not both.", err=True)
        raise typer.Exit(2)
    settings = get_settings(require_email=False)  # extract makes no requests
    layouts = {}
    if settings.sources_csv.exists():
        for s in read_sources(settings.sources_csv):
            if s.layout and s.layout != GENERIC and s.layout not in LAYOUTS:
                typer.echo(f"Unknown layout {s.layout!r} for {s.agency_id}", err=True)
                raise typer.Exit(2)
            if s.layout:
                layouts.setdefault(s.agency_id, s.layout)
    manifest = Manifest(settings.db_path)
    try:
        summary = run_text(
            manifest, agency=agency, force=force, retry_failed=retry_failed, layouts=layouts
        )
    finally:
        manifest.close()
    typer.echo(summary.line())
    if summary.failed:
        raise typer.Exit(1)
