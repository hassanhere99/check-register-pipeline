"""The file quality gate: is this file's extraction good enough to trust?"""

from decimal import Decimal

from crp.extract.text_pdf import FileResult

MAX_REJECT_RATIO = 0.10
TOTAL_TOLERANCE = Decimal("0.01")


def _money(d: Decimal) -> str:
    return f"{d:,.2f}"


def assess(result: FileResult) -> tuple[str, str | None]:
    """Returns (status, reason).

    skipped: the layout is recognised but not extracted on purpose.
    failed: no rows. partial: scanned pages were left for OCR. suspect: rows are staged but the
    reject ratio is above 10% or the rows do not add up to the printed total. done: none of that.
    """
    if result.skip_reason:
        return "skipped", result.skip_reason
    # Voided checks are kept as rejects but are not failures to read, so they do not count.
    rows, rejects = len(result.rows), len(result.rejects) - result.void_lines
    scanned = len(result.scanned_pages)
    problems: list[str] = []
    if rows:
        ratio = rejects / (rows + rejects)
        if ratio > MAX_REJECT_RATIO:
            problems.append(f"reject ratio {ratio:.1%} ({rejects} of {rows + rejects} lines)")
        if result.printed_total is not None:
            total = sum((r.amount for r in result.rows), Decimal(0))
            if abs(total - result.printed_total) > TOTAL_TOLERANCE:
                problems.append(
                    f"total mismatch: rows {_money(total)} vs printed "
                    f"{_money(result.printed_total)}"
                )
        if result.printed_voids is not None and result.void_total != result.printed_voids:
            problems.append(
                f"void total mismatch: voided lines {_money(result.void_total)} vs printed "
                f"{_money(result.printed_voids)}"
            )
    elif scanned:
        return "partial", f"no text rows; {scanned} of {result.pages} pages are scanned (OCR)"
    else:
        return "failed", f"no rows extracted (layout {result.layout}, {rejects} rejected lines)"
    if scanned:
        problems.append(f"{scanned} scanned pages skipped (OCR)")
        return "partial", "; ".join(problems)
    if problems:
        return "suspect", "; ".join(problems)
    return "done", None
