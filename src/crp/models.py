"""The row schema every extraction method must produce."""

import hashlib
import re
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

MAX_ABS_AMOUNT = Decimal(10) ** 16  # DECIMAL(18, 2)


def normalise_vendor(vendor: str) -> str:
    """Upper case, letters and digits only, single spaces: 'Acme Co.' and 'ACME CO' match."""
    return " ".join(re.sub(r"[^A-Z0-9]+", " ", vendor.upper()).split())


def make_row_id(
    agency_id: str,
    check_number: str,
    payment_date: date,
    amount: Decimal,
    occurrence: int = 1,
    vendor: str = "",
) -> str:
    """Content-based id, so the same payment found in two files gets the same id.

    The "|" keeps ("ab", "c") and ("a", "bc") apart. The vendor is normalised first and
    occurrence is explained in decision 23.
    """
    parts = [
        agency_id, check_number, payment_date.isoformat(), f"{amount:.2f}",
        normalise_vendor(vendor),
    ]  # fmt: skip
    if occurrence > 1:
        parts.append(str(occurrence))
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


class ExtractedRow(BaseModel):
    agency_id: str
    source_sha256: str
    page: int = Field(ge=1)  # 1-based
    payment_date: date
    check_number: str = ""  # many registers have none (ACH, wires)
    vendor_name: str = Field(min_length=1)  # as printed, cleaned up in PR 5
    amount: Decimal  # negative for voids
    description: str | None = None
    wrap_lines: int = Field(default=0, ge=0)  # lines joined onto vendor_name, for audits
    # Optional detail some layouts carry. All additive: later PRs may ignore them.
    account_number: str | None = None
    account_name: str | None = None
    fund: str | None = None
    department: str | None = None
    invoice_number: str | None = None
    # Comma-separated notes: vendor_truncated, misplaced_comma, fiduciary_star
    flags: str = ""
    extract_method: Literal["text"]  # PR 3 adds "ocr" and "llm"
    row_id: str = ""

    @field_validator("amount", mode="before")
    @classmethod
    def no_floats(cls, v):
        if isinstance(v, float):
            raise ValueError("amount must be a Decimal or a string, never a float")
        return v

    @field_validator("amount")
    @classmethod
    def fits_decimal_18_2(cls, v: Decimal):
        if abs(v) >= MAX_ABS_AMOUNT:
            raise ValueError("amount does not fit DECIMAL(18,2)")
        return v

    @model_validator(mode="after")
    def fill_row_id(self):
        if not self.row_id:
            self.row_id = make_row_id(
                self.agency_id, self.check_number, self.payment_date, self.amount,
                vendor=self.vendor_name,
            )
        return self


class RejectedRow(BaseModel):
    """A line that looked like a payment but could not be turned into a row."""

    agency_id: str
    source_sha256: str
    page: int = Field(ge=1)
    raw_line: str
    reason: str
    extract_method: Literal["text"]
