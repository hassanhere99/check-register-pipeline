"""The row schema every extraction method must produce."""

import hashlib
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


def make_row_id(
    agency_id: str, check_number: str, payment_date: date, amount: Decimal, occurrence: int = 1
) -> str:
    """Content-based id, so the same payment found in two files gets the same id.

    The "|" keeps ("ab", "c") and ("a", "bc") apart. occurrence is explained in decision 18.
    """
    parts = [agency_id, check_number, payment_date.isoformat(), f"{amount:.2f}"]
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
    extract_method: Literal["text"]  # PR 3 adds "ocr" and "llm"
    row_id: str = ""

    @field_validator("amount", mode="before")
    @classmethod
    def no_floats(cls, v):
        if isinstance(v, float):
            raise ValueError("amount must be a Decimal or a string, never a float")
        return v

    @model_validator(mode="after")
    def fill_row_id(self):
        if not self.row_id:
            self.row_id = make_row_id(
                self.agency_id, self.check_number, self.payment_date, self.amount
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
