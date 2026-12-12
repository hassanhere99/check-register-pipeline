"""Settings from .env and the environment. No python-dotenv: the format is trivial."""

import os
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path


def _parse_value(raw: str) -> str:
    """Quoted: text inside the quotes, rest ignored. Unquoted: drop a trailing `  # comment`."""
    raw = raw.strip()
    if raw[:1] in ("'", '"'):
        end = raw.find(raw[0], 1)
        if end != -1:
            return raw[1:end]
    return re.split(r"\s+#", raw, maxsplit=1)[0].strip().strip("\"'")


def load_env(path: Path = Path(".env")) -> None:
    """Read KEY=VALUE lines into os.environ. Real environment variables win."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export") and key[6:7].isspace():
            key = key[6:].strip()
        os.environ.setdefault(key, _parse_value(value))


@dataclass(frozen=True)
class Settings:
    contact_email: str
    data_dir: Path = Path("data")
    sources_csv: Path = Path("sources.csv")
    agencies_csv: Path = Path("agencies.csv")
    payee_kinds_csv: Path = Path("payee_kinds.csv")
    # Vendor name similarity, 0-100. Merge at or above merge_at, human review from review_at.
    merge_at: float = 92
    review_at: float = 80
    llm_provider: str = "ollama"  # anthropic | ollama | openai
    llm_model: str = ""  # required only when running --method llm
    llm_base_url: str = ""  # "" means the provider's default
    llm_api_key: str = ""
    llm_vision: bool = False  # can the model read page images
    llm_max_tokens: int = 2048
    llm_num_ctx: int = 8192  # ollama only
    llm_image_dpi: int = 150
    llm_timeout_seconds: float = 900.0
    # Dollars per million tokens, from the provider's pricing page. None until filled in .env.
    llm_price_in_per_mtok: Decimal | None = None
    llm_price_out_per_mtok: Decimal | None = None
    gcp_project: str = ""
    bq_dataset: str = "check_registers"
    bq_location: str = "US"
    # "none" or "month" (decision 71). Month partitions expire in the sandbox, so none is default.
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


PROVIDERS = ("anthropic", "ollama", "openai")
DEFAULT_BASE_URL = {
    "ollama": "",  # see default_base_url(): CRP_OLLAMA_URL or localhost
    "openai": "https://api.openai.com/v1",
    "anthropic": "",
}


def default_base_url(provider: str) -> str:
    """The server address when LLM_BASE_URL is blank. CRP_OLLAMA_URL only ever moves ollama
    (the Docker image sets it to the host, where ollama runs); other providers never see it."""
    if provider == "ollama":
        return os.environ.get("CRP_OLLAMA_URL", "").strip() or "http://localhost:11434"
    return DEFAULT_BASE_URL[provider]


def _price(name: str) -> Decimal | None:
    value = os.environ.get(name, "").strip()
    if not value:
        return None
    try:
        price = Decimal(value)
    except InvalidOperation:
        raise SystemExit(f"{name} must be a number, got {value!r}") from None
    if not price.is_finite() or price < 0:
        raise SystemExit(f"{name} must be zero or more, got {value!r}")
    return price


def _number(name: str, default, kind=int, minimum=1):
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    try:
        n = kind(value)
    except ValueError:
        raise SystemExit(f"{name} must be a number, got {value!r}") from None
    if n < minimum:
        raise SystemExit(f"{name} must be at least {minimum}, got {value!r}")
    return n


def _flag(name: str, default: bool) -> bool:
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise SystemExit(f"{name} must be true or false, got {value!r}")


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
    provider = os.environ.get("LLM_PROVIDER", "").strip().lower() or "ollama"
    if provider not in PROVIDERS:
        raise SystemExit(f"LLM_PROVIDER must be one of {', '.join(PROVIDERS)}, got {provider!r}")
    key = os.environ.get("LLM_API_KEY", "").strip()
    if not key and provider == "anthropic":
        key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    elif not key and provider == "openai":
        key = os.environ.get("OPENAI_API_KEY", "").strip()
    return Settings(
        contact_email=email,
        payee_kinds_csv=Path(os.environ.get("PAYEE_KINDS_CSV", "").strip() or "payee_kinds.csv"),
        merge_at=_score("MERGE_AT", 92),
        review_at=_score("REVIEW_AT", 80),
        llm_provider=provider,
        llm_model=os.environ.get("LLM_MODEL", "").strip(),
        llm_base_url=os.environ.get("LLM_BASE_URL", "").strip() or default_base_url(provider),
        llm_api_key=key,
        llm_vision=_flag("LLM_VISION", provider != "ollama"),
        llm_max_tokens=_number("LLM_MAX_TOKENS", 2048),
        llm_num_ctx=_number("LLM_NUM_CTX", 8192),
        llm_image_dpi=_number("LLM_IMAGE_DPI", 150),
        llm_timeout_seconds=_number("LLM_TIMEOUT_SECONDS", 900.0, float),
        llm_price_in_per_mtok=_price("LLM_PRICE_IN_PER_MTOK"),
        llm_price_out_per_mtok=_price("LLM_PRICE_OUT_PER_MTOK"),
        gcp_project=os.environ.get("GCP_PROJECT", "").strip(),
        bq_dataset=os.environ.get("BQ_DATASET", "").strip() or "check_registers",
        bq_location=os.environ.get("BQ_LOCATION", "").strip() or "US",
        bq_partitioning=_partitioning(),
    )
