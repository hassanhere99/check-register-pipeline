"""Vendor name normalisation (decision 56). vendor_name_raw is never touched, this makes a copy.

The two lists below are the whole rulebook. To change what counts as the same vendor, edit them.
"""

import re

# Dropped only from the end of a name. "ACME CO PAVING" keeps its CO.
LEGAL_SUFFIXES = (
    ("INC",), ("LLC",), ("L", "L", "C"), ("CO",), ("CORP",), ("CORPORATION",), ("COMPANY",),
    ("LTD",), ("LP",), ("LLP",), ("PC",), ("PLLC",), ("NA",),  # NA: "WELLS FARGO BANK, N.A."
)  # fmt: skip
# Also dropped only from the end: a register can print "BETA ELECTRIC VOID" on the reversal line
# of a payment to "BETA ELECTRIC", and the two must be one vendor (decision 74).
VOID_MARKERS = (("VOID",), ("VOIDED",))
# Expanded anywhere in the name, as whole words.
ABBREVIATIONS = {
    "SVCS": "SERVICES",
    "SVC": "SERVICE",
    "ASSOC": "ASSOCIATES",
    "MGMT": "MANAGEMENT",
    "DEPT": "DEPARTMENT",
    "INTL": "INTERNATIONAL",
}

_DELETE = re.compile(r"[.'`’]")  # "L.L.C." -> "LLC", "O'BRIEN" -> "OBRIEN", no gap left
_KEEP = re.compile(r"[^A-Z0-9& ]")  # everything else that is not a letter, digit, & or space


TRUNCATED = "vendor_truncated"  # row flag set by the extractor when the register cut the name


def is_truncated(flags: str | None) -> bool:
    return TRUNCATED in (flags or "").split(",")


def _tokens(name: str, expand: bool = True) -> list[str]:
    s = _DELETE.sub("", name.upper())
    s = _KEEP.sub(" ", s).replace("&", " AND ")
    tokens = s.split()
    return [ABBREVIATIONS.get(t, t) for t in tokens] if expand else tokens


def normalize_vendor(name: str, flags: str | None = None) -> str:
    """Uppercase, no punctuation, "&" as AND, abbreviations expanded, legal suffix and a trailing
    VOID or VOIDED removed.

    A name that is only a suffix or marker ("LLC") keeps it, so no vendor has an empty name.
    A name the register cut short (flag vendor_truncated) gets only the punctuation and case
    steps. Its last word is a fragment: "TEXAS ASSOCIATION OF CO" ends in the start of
    "COUNTIES", not in the suffix CO, and "TEXAS DEPT OF STATE HEA" must not grow when DEPT is
    expanded, or it would no longer be a prefix of the full name (decision 56).
    """
    if is_truncated(flags):
        return " ".join(_tokens(name, expand=False))
    tokens = _tokens(name)
    stripped = True
    while stripped:
        stripped = False
        for suffix in LEGAL_SUFFIXES + VOID_MARKERS:
            n = len(suffix)
            if len(tokens) > n and tuple(tokens[-n:]) == suffix:
                tokens = tokens[:-n]
                stripped = True
    return " ".join(tokens)
