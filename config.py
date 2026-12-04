"""Configuration loader using Python standard library only."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple


def load_dotenv(env_path: Path) -> None:
    """Load key=value pairs from a .env file into os.environ if not already set."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def _normalize_host(raw_host: str) -> str:
    host = raw_host.strip()
    for prefix in ("https://", "http://"):
        if host.startswith(prefix):
            host = host[len(prefix):]
    return host.rstrip("/")


def _parse_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid integer for {name}: {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def _parse_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def parse_quiet_hours(raw: str) -> Optional[Tuple[int, int]]:
    """Parse HH:MM-HH:MM into (start_minute, end_minute) of day, or None if empty."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    if "-" not in cleaned:
        raise ValueError(f"Invalid QUIET_HOURS format {raw!r}, expected HH:MM-HH:MM")
    start_str, end_str = cleaned.split("-", 1)
    return _hhmm_to_minutes(start_str.strip()), _hhmm_to_minutes(end_str.strip())


def _hhmm_to_minutes(value: str) -> int:
    parts = value.split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid time {value!r}, expected HH:MM")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Time out of range: {value!r}")
    return hour * 60 + minute


@dataclass(frozen=True)
class Config:
    """Application configuration loaded from environment and .env."""

    qweather_api_host: str
    qweather_api_key: str
    weather_location: str
    watch_lookahead_hours: int
    alert_cooldown_minutes: int
    quiet_hours: Optional[Tuple[int, int]]
    enable_minutely: bool
    state_file: Path
    subscribers_file: Path = Path("data/subscribers.json")
    db_file: Optional[Path] = None
    web_host: str = "127.0.0.1"
    web_port: int = 8765
    web_access_code: str = ""

    bark_url: str = ""
    wecom_webhook: str = ""
    feishu_webhook: str = ""
    feishu_secret: str = ""
    dingtalk_webhook: str = ""
    dingtalk_secret: str = ""
    serverchan_key: str = ""
    pushplus_token: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    def __post_init__(self) -> None:
        if self.db_file is None:
            object.__setattr__(self, "db_file", self.subscribers_file.parent / "weather.db")

    @classmethod
    def from_env(cls, base_dir: Path, env_file: Optional[Path] = None) -> "Config":
        """Build and validate Config from .env and process environment."""
        load_dotenv(env_file or (base_dir / ".env"))

        host = _normalize_host(os.environ.get("QWEATHER_API_HOST", ""))
        api_key = os.environ.get("QWEATHER_API_KEY", "").strip()
        location = os.environ.get("WEATHER_LOCATION", "").strip()

        missing = [
            name
            for name, val in (
                ("QWEATHER_API_HOST", host),
                ("QWEATHER_API_KEY", api_key),
            )
            if not val or val.startswith("your-") or val.startswith("your_")
        ]
        if missing:
            raise ValueError(
                f"Missing required configuration in .env: {', '.join(missing)}"
            )

        state_raw = os.environ.get("STATE_FILE", "data/state.json").strip() or "data/state.json"
        state_path = Path(state_raw)
        if not state_path.is_absolute():
            state_path = base_dir / state_path

        subs_raw = os.environ.get("SUBSCRIBERS_FILE", "data/subscribers.json").strip() or "data/subscribers.json"
        subs_path = Path(subs_raw)
        if not subs_path.is_absolute():
            subs_path = base_dir / subs_path

        db_raw = os.environ.get("DB_FILE", "data/weather.db").strip() or "data/weather.db"
        db_path = Path(db_raw)
        if not db_path.is_absolute():
            db_path = base_dir / db_path

        return cls(
            qweather_api_host=host,
            qweather_api_key=api_key,
            weather_location=location,
            watch_lookahead_hours=_parse_int("WATCH_LOOKAHEAD_HOURS", 3, minimum=1),
            alert_cooldown_minutes=_parse_int("ALERT_COOLDOWN_MINUTES", 180, minimum=1),
            quiet_hours=parse_quiet_hours(os.environ.get("QUIET_HOURS", "23:30-05:50")),
            enable_minutely=_parse_bool("ENABLE_MINUTELY", True),
            state_file=state_path,
            subscribers_file=subs_path,
            db_file=db_path,
            web_host=os.environ.get("WEB_HOST", "127.0.0.1").strip() or "127.0.0.1",
            web_port=_parse_int("WEB_PORT", 8765, minimum=1),
            web_access_code=os.environ.get("WEB_ACCESS_CODE", "").strip(),
            bark_url=os.environ.get("BARK_URL", "").strip(),
            wecom_webhook=os.environ.get("WECOM_WEBHOOK", "").strip(),
            feishu_webhook=os.environ.get("FEISHU_WEBHOOK", "").strip(),
            feishu_secret=os.environ.get("FEISHU_SECRET", "").strip(),
            dingtalk_webhook=os.environ.get("DINGTALK_WEBHOOK", "").strip(),
            dingtalk_secret=os.environ.get("DINGTALK_SECRET", "").strip(),
            serverchan_key=os.environ.get("SERVERCHAN_KEY", "").strip(),
            pushplus_token=os.environ.get("PUSHPLUS_TOKEN", "").strip(),
            telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
        )

    def has_any_notifier(self) -> bool:
        """Return True if at least one notification channel is configured."""
        return any(
            [
                self.bark_url,
                self.wecom_webhook,
                self.feishu_webhook,
                self.dingtalk_webhook,
                self.serverchan_key,
                self.pushplus_token,
                self.telegram_bot_token and self.telegram_chat_id,
            ]
        )
