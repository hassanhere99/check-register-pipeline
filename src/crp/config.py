"""Settings from .env and the environment. No python-dotenv: the format is trivial."""

import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path


def load_env(path: Path = Path(".env")) -> None:
    """Read KEY=VALUE lines into os.environ. Real environment variables win."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


@dataclass(frozen=True)
class Settings:
    contact_email: str
    data_dir: Path = Path("data")
    sources_csv: Path = Path("sources.csv")
    agencies_csv: Path = Path("agencies.csv")
    # Vendor name similarity, 0-100. Merge at or above merge_at, human review from review_at.
    merge_at: float = 92
    review_at: float = 80
    llm_model: str = ""
    # Dollars per million tokens, from the provider's pricing page. None until filled in .env.
    llm_price_in_per_mtok: Decimal | None = None
    llm_price_out_per_mtok: Decimal | None = None
    gcp_project: str = ""
    bq_dataset: str = "check_registers"
    bq_location: str = "US"
    # "none" or "month" (decision 48). Month partitions expire in the sandbox, so none is default.
    bq_partitioning: str = "none"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "state.duckdb"

    @property
    def export_dir(self) -> Path:
        return self.data_dir / "export"

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def user_agent(self) -> str:
        return f"check-register-pipeline (learning project; {self.contact_email})"


def _price(name: str) -> Decimal | None:
    value = os.environ.get(name, "").strip()
    if not value:
        return None
    try:
        return Decimal(value)
    except InvalidOperation:
        raise SystemExit(f"{name} must be a number, got {value!r}") from None


def _score(name: str, default: float) -> float:
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    try:
        return float(value)
    except ValueError:
        raise SystemExit(f"{name} must be a number, got {value!r}") from None


def _partitioning() -> str:
    value = os.environ.get("BQ_PARTITIONING", "").strip().lower() or "none"
    if value not in ("none", "month"):
        raise SystemExit(f"BQ_PARTITIONING must be none or month, got {value!r}")
    return value


def get_settings(require_email: bool = True) -> Settings:
    load_env()
    email = os.environ.get("CONTACT_EMAIL", "")
    if require_email and (not email or email == "you@example.com"):
        # A crawler with no way to contact its owner is rude, so refuse to start.
        raise SystemExit(
            "Set CONTACT_EMAIL in .env or as an environment variable (it goes into the User-Agent)."
        )
    return Settings(
        contact_email=email,
        merge_at=_score("MERGE_AT", 92),
        review_at=_score("REVIEW_AT", 80),
        llm_model=os.environ.get("LLM_MODEL", ""),
        llm_price_in_per_mtok=_price("LLM_PRICE_IN_PER_MTOK"),
        llm_price_out_per_mtok=_price("LLM_PRICE_OUT_PER_MTOK"),
        gcp_project=os.environ.get("GCP_PROJECT", "").strip(),
        bq_dataset=os.environ.get("BQ_DATASET", "").strip() or "check_registers",
        bq_location=os.environ.get("BQ_LOCATION", "").strip() or "US",
        bq_partitioning=_partitioning(),
    )
