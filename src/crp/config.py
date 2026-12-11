"""Settings from .env and the environment. No python-dotenv: the format is trivial."""

import os
from dataclasses import dataclass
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

    @property
    def db_path(self) -> Path:
        return self.data_dir / "state.duckdb"

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def user_agent(self) -> str:
        return f"check-register-pipeline (learning project; {self.contact_email})"


def get_settings(require_email: bool = True) -> Settings:
    load_env()
    email = os.environ.get("CONTACT_EMAIL", "")
    if require_email and (not email or email == "you@example.com"):
        # A crawler with no way to contact its owner is rude, so refuse to start.
        raise SystemExit("Set CONTACT_EMAIL in .env (it goes into the User-Agent).")
    return Settings(contact_email=email)
