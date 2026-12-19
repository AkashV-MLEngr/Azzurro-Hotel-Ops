from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict

try:
    from dotenv import dotenv_values
except ImportError:  # pragma: no cover
    dotenv_values = None


ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_BASE_URL = "https://ai-interview.azzurrohotels.com/api/hotel/v1"


def _load_dotenv_clean(env_path: Path) -> Dict[str, str]:
    """Load .env handling optional whitespace around '=' and quotes."""
    values: Dict[str, str] = {}
    if not env_path.exists():
        return values

    # Parse manually first to cleanly handle `KEY = "val"` formatting.
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        key = k.strip()
        val = v.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1].strip()
        if key:
            values[key] = val

    # Also merge dotenv_values if present (only for keys not already parsed).
    if dotenv_values is not None:
        for k, v in dotenv_values(env_path).items():
            if k is None or v is None:
                continue
            key = k.strip()
            val = v.strip()
            if key and key not in values:
                values[key] = val

    return values


def _pick(env_map: Dict[str, str], *names: str, default: str = "") -> str:
    for name in names:
        val = os.environ.get(name)
        if val is not None and val.strip():
            return val.strip().strip('"').strip("'").strip()
    for name in names:
        val = env_map.get(name)
        if val is not None and val.strip():
            return val.strip()
    return default


@dataclass
class Config:
    api_base_url: str
    api_key: str
    state_file: Path
    max_requests_per_sec: float = 3.2
    request_timeout_sec: float = 10.0
    max_retries: int = 3
    events_poll_sec: float = 1.0
    rooms_poll_sec: float = 3.0
    bookings_poll_sec: float = 15.0
    status_poll_sec: float = 8.0
    max_cleaners: int = 2
    cleaning_duration_min: int = 30
    cleaning_deadline_min: int = 240
    repair_workers: int = 1
    repair_duration_min: int = 45
    repair_deadline_min: int = 120
    reply_deadline_min: int = 120
    safety_reply_deadline_min: int = 30
    preassign_window_min: int = 20
    gemini_api_key: str = ""
    openai_api_key: str = ""
    ai_enabled: bool = False
    flask_host: str = "127.0.0.1"
    flask_port: int = 5050
    auto_start_engine: bool = True

    @property
    def is_configured(self) -> bool:
        return bool(self.api_base_url and self.api_key)

    @property
    def masked_key(self) -> str:
        if not self.api_key:
            return "(missing)"
        if len(self.api_key) <= 8:
            return "****"
        return f"{self.api_key[:4]}...{self.api_key[-4:]}"


def load_config(env_path: Path | None = None) -> Config:
    target_env = env_path or (ROOT_DIR / ".env")
    env_map = _load_dotenv_clean(target_env)

    base_url = _pick(
        env_map,
        "HOTEL_API_URL",
        "ADDRESS",
        "API_URL",
        "BASE_URL",
        default=DEFAULT_BASE_URL,
    ).rstrip("/")

    api_key = _pick(env_map, "HOTEL_API_KEY", "KEY", "API_KEY", default="")
    gemini_key = _pick(env_map, "GEMINI_API_KEY", "GOOGLE_API_KEY", default="")
    openai_key = _pick(env_map, "OPENAI_API_KEY", default="")
    port_raw = _pick(env_map, "FLASK_PORT", "PORT", default="5050")
    rps_raw = _pick(env_map, "MAX_RPS", default="3.2")
    ai_flag = _pick(env_map, "ENABLE_AI", default="true" if (gemini_key or openai_key) else "false")

    try:
        port = int(port_raw)
    except ValueError:
        port = 5050

    try:
        max_rps = max(0.5, min(4.2, float(rps_raw)))
    except ValueError:
        max_rps = 3.2

    state_dir = ROOT_DIR / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    state_file_str = _pick(env_map, "STATE_FILE", default=str(state_dir / "hotel_state.json"))

    return Config(
        api_base_url=base_url,
        api_key=api_key,
        state_file=Path(state_file_str),
        max_requests_per_sec=max_rps,
        gemini_api_key=gemini_key,
        openai_api_key=openai_key,
        ai_enabled=ai_flag.lower() in ("1", "true", "yes", "on") and bool(gemini_key or openai_key),
        flask_port=port,
    )
