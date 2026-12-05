import logging

import typer

from crp.config import get_settings
from crp.crawl import Crawler, read_sources
from crp.extract.llm import make_extractor
from crp.extract.ocr import DEFAULT_DPI
from crp.extract.runner import run_llm, run_ocr, run_text
from crp.manifest import Manifest

METHODS = ("text", "ocr", "llm")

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
