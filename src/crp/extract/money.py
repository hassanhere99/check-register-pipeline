"""Money and date parsing shared by every layout."""

import re
from datetime import date, datetime
from decimal import Decimal

MAX_ABS = Decimal(10) ** 16  # DECIMAL(18, 2) holds 16 digits before the point

# $1,200.00  1200.00  (1,200.00)  $(1,200.00)  1,200.00-  -1,200.00  and the misplaced-comma
# form 1036,491.92 (digits, then a comma before a 3-digit group, no regular grouping).
MONEY = re.compile(r"^[(-]*\$?[(-]*\d+(?:,\d{3})*\.\d{2}[)-]*$")
_REGULAR_INT = re.compile(r"^(?:\d{1,3}(?:,\d{3})*|\d+)$")

MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
# 01/05/2024, 1/5/24, 2024-01-05, 01-05-2024, 5-Jan-2024, Jan 5, 2024, January 5, 2024.
DATE_FORM = (
    r"(\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}-\d{1,2}-\d{2,4}"
    rf"|\d{{1,2}}-{MONTH}-\d{{2,4}}|{MONTH}\.?\s+\d{{1,2}},?\s+\d{{4}})"
)
DATE_AT_START = re.compile(rf"^\s*{DATE_FORM}(?=\s|$)", re.I)
DATE_ONLY = re.compile(rf"^\s*{DATE_FORM}\s*$", re.I)
DATE_FORMATS = (
    "%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d", "%m-%d-%Y", "%m-%d-%y",
    "%d-%b-%Y", "%d-%b-%y", "%b %d %Y",
)  # fmt: skip


class MoneyError(ValueError):
    """The token looks like money but cannot be stored."""


def parse_date(text: str) -> date:
    """Raises ValueError for anything that is not a real calendar date."""
    # Month names are cut to three letters ("January" -> "Jan") so one %b format covers them.
    text = re.sub(r"([A-Za-z]{3})[A-Za-z]*\.?", lambda m: m.group(1).title(), text)
    text = text.replace(",", "")
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(text)


def parse_money_ex(token: str) -> tuple[Decimal, list[str]]:
    """Parse one money token. Returns (value, warnings).

    Negatives are '(x)', '-x', 'x-' and '$-x'. A comma in the wrong place ('1036,491.92', seen
    in real Cass County totals) is accepted with the warning 'misplaced_comma'. Values that do
    not fit DECIMAL(18,2) raise MoneyError.
    """
    token = token.strip()
    if not MONEY.match(token):
        raise MoneyError(f"not a money amount: {token!r}")
    negative = "(" in token or "-" in token
    digits = re.sub(r"[^\d.,]", "", token)
    whole, cents = digits.rsplit(".", 1)
    warnings = [] if _REGULAR_INT.match(whole) else ["misplaced_comma"]
    value = Decimal(f"{whole.replace(',', '')}.{cents}")
    if value >= MAX_ABS:
        raise MoneyError(f"amount out of range for DECIMAL(18,2): {token!r}")
    return (-value if negative else value), warnings


def parse_money(token: str) -> Decimal:
    return parse_money_ex(token)[0]
