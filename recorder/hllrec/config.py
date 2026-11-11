"""Settings, read from the .env file at the root of the project (or from environment variables)."""

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


@dataclass
class ServerConfig:
    key: str          # short name used in folders, e.g. "VN1"
    url: str
    api_key: str
    game: str         # "hllv" (Vietnam) or "hll" (WWII)


@dataclass
class Config:
    servers: list
    data_dir: Path
    poll_seconds: float
    log_poll_seconds: float
    keep_matches: int


def _read_env_file() -> dict:
    env_file = ROOT / ".env"
    values = {}
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                values[k.strip()] = v.strip().strip('"').strip("'")
    # Real environment variables win (useful in Docker)
    values.update({k: v for k, v in os.environ.items() if k.startswith(("CRCON_", "GAME_", "SERVERS", "SERVER_NAME_", "POLL_", "LOG_", "DATA_", "KEEP_", "WEB_", "PUBLIC_"))})
    return values


def load_config() -> Config:
    env = _read_env_file()
    keys = [k.strip() for k in env.get("SERVERS", "VN1").split(",") if k.strip()]
    servers = []
    for key in keys:
        url = env.get(f"CRCON_URL_{key}", "")
        api_key = env.get(f"CRCON_API_KEY_{key}", "")
        if not url or not api_key or "your-" in url or "put-the" in api_key:
            raise SystemExit(f"Missing CRCON_URL_{key} or CRCON_API_KEY_{key} in .env")
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        servers.append(ServerConfig(key=key, url=url, api_key=api_key, game=env.get(f"GAME_{key}", "hllv")))

    data_dir = Path(env.get("DATA_DIR", str(ROOT / "data" / "matches")))
    if not data_dir.is_absolute():
        data_dir = ROOT / data_dir
    return Config(
        servers=servers,
        data_dir=data_dir,
        poll_seconds=float(env.get("POLL_SECONDS", 1)),
        log_poll_seconds=float(env.get("LOG_POLL_SECONDS", 5)),
        keep_matches=0,  # every match is kept (KEEP_MATCHES in .env is ignored)
    )
