"""Vendor name normalisation (decision 38). vendor_name_raw is never touched, this makes a copy.

The two lists below are the whole rulebook. To change what counts as the same vendor, edit them.
"""

import re

# Dropped only from the end of a name. "ACME CO PAVING" keeps its CO.
LEGAL_SUFFIXES = (
    ("INC",), ("LLC",), ("L", "L", "C"), ("CO",), ("CORP",), ("CORPORATION",), ("COMPANY",),
    ("LTD",), ("LP",), ("LLP",), ("PC",), ("PLLC",),
)  # fmt: skip
# A register marks a voided check by printing VOID after the name. That is not part of the vendor.
VOID_WORDS = ("VOID", "VOIDED")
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


def _tokens(name: str) -> list[str]:
    s = _DELETE.sub("", name.upper())
    s = _KEEP.sub(" ", s).replace("&", " AND ")
    return [ABBREVIATIONS.get(t, t) for t in s.split()]


def has_void_token(name: str) -> bool:
    """True when the name ends with a standalone VOID or VOIDED ("BETA ELECTRIC (VOID)")."""
    tokens = _tokens(name)
    return bool(tokens) and tokens[-1] in VOID_WORDS


def normalize_vendor(name: str) -> str:
    """Uppercase, no punctuation, "&" as AND, abbreviations expanded, VOID and legal suffix removed.

    A trailing VOID or VOIDED comes off first, then the legal suffixes. A name that is only
    a suffix ("LLC") or only VOID keeps it, so no vendor ends up with an empty name.
    """
    tokens = _tokens(name)
    if len(tokens) > 1 and tokens[-1] in VOID_WORDS:
        tokens = tokens[:-1]
    stripped = True
    while stripped:
        stripped = False
        for suffix in LEGAL_SUFFIXES:
            n = len(suffix)
            if len(tokens) > n and tuple(tokens[-n:]) == suffix:
                tokens = tokens[:-n]
                stripped = True
    return " ".join(tokens)
