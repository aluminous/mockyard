"""Settings from the environment, falling back to `.env` in the working directory."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def read_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


@dataclass(frozen=True)
class Settings:
    base_url: str
    api_key: str
    timeout: float = 5.0


def load_settings(cwd: Path | None = None) -> Settings:
    env = {**read_dotenv((cwd or Path.cwd()) / ".env"), **os.environ}
    base_url = env.get("PARTS_URL", "http://parts.internal").rstrip("/")
    api_key = env.get("PARTS_API_KEY", "")
    if not api_key:
        raise SystemExit("PARTS_API_KEY is not set (see .env)")
    return Settings(base_url=base_url, api_key=api_key, timeout=float(env.get("PARTS_TIMEOUT", 5)))
