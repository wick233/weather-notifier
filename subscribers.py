"""Persistent subscriber store for Web settings page and iPhone Shortcuts."""

from __future__ import annotations

import secrets
import threading
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from storage import read_json_safe, write_json_atomic


DEFAULT_WATCH_INTERVAL_MINUTES = 5
ALLOWED_WATCH_INTERVALS = (5, 10, 15, 30, 60)


def normalize_watch_interval(raw_value: Any) -> int:
    """Validate and normalize monitoring interval in minutes."""
    if raw_value in (None, ""):
        return DEFAULT_WATCH_INTERVAL_MINUTES
    try:
        minutes = int(str(raw_value).strip())
    except ValueError as exc:
        raise ValueError("监控频率必须是整数分钟") from exc
    if minutes not in ALLOWED_WATCH_INTERVALS:
        allowed = "、".join(str(x) for x in ALLOWED_WATCH_INTERVALS)
        raise ValueError(f"监控频率仅支持 {allowed} 分钟")
    return minutes


def normalize_bark_url(raw_value: str) -> str:
    """Normalize a Bark key or full URL into a validated http(s) URL."""
    value = raw_value.strip()
    if not value:
        raise ValueError("Bark 推送地址或 Key 不能为空")

    if "://" not in value:
        key = value.strip("/")
        if not key or "/" in key or any(ch.isspace() for ch in key):
            raise ValueError("Bark Key 格式不正确，请填写 Bark Key 或完整 URL")
        return f"https://api.day.app/{key}"

    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Bark 地址必须以 http:// 或 https:// 开头")
    if parsed.path in {"", "/"}:
        raise ValueError("Bark URL 缺少设备 Key 路径，例如 https://api.day.app/你的Key")
    return value.rstrip("/")


@dataclass
class Subscriber:
    """A single user/device weather subscription."""

    id: str
    label: str
    bark_url: str
    location_id: str
    location_name: str
    lat: str
    lon: str
    user_id: str = ""
    enable_daily: bool = True
    enable_watch: bool = True
    watch_interval_minutes: int = DEFAULT_WATCH_INTERVAL_MINUTES
    quiet_hours: str = "23:30-05:50"
    updated_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "Subscriber":
        try:
            interval = normalize_watch_interval(raw.get("watch_interval_minutes"))
        except ValueError:
            interval = DEFAULT_WATCH_INTERVAL_MINUTES
        return cls(
            id=str(raw.get("id", "")),
            user_id=str(raw.get("user_id", "")),
            label=str(raw.get("label", "我的设备")),
            bark_url=str(raw.get("bark_url", "")),
            location_id=str(raw.get("location_id", "")),
            location_name=str(raw.get("location_name", "")),
            lat=str(raw.get("lat", "")),
            lon=str(raw.get("lon", "")),
            enable_daily=bool(raw.get("enable_daily", True)),
            enable_watch=bool(raw.get("enable_watch", True)),
            watch_interval_minutes=interval,
            quiet_hours=str(raw.get("quiet_hours", "23:30-05:50")),
            updated_at=str(raw.get("updated_at", "")),
        )


class SubscriberStore:
    """Thread-safe JSON-backed subscriber repository."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def _load_all_unlocked(self) -> List[Subscriber]:
        raw = read_json_safe(self.path, {"subscribers": []})
        items = raw.get("subscribers") if isinstance(raw, dict) else []
        if not isinstance(items, list):
            return []
        return [Subscriber.from_dict(item) for item in items if isinstance(item, dict) and item.get("id")]

    def _save_all_unlocked(self, subscribers: List[Subscriber]) -> None:
        write_json_atomic(
            self.path,
            {"subscribers": [sub.to_dict() for sub in subscribers]},
        )

    def list_all(self) -> List[Subscriber]:
        with self._lock:
            return self._load_all_unlocked()

    def get_by_id(self, sub_id: str) -> Optional[Subscriber]:
        target = sub_id.strip()
        if not target:
            return None
        with self._lock:
            return next((s for s in self._load_all_unlocked() if s.id == target), None)

    def find_by_bark_url(self, raw_bark_url: str) -> Optional[Subscriber]:
        normalized = normalize_bark_url(raw_bark_url)
        with self._lock:
            return next((s for s in self._load_all_unlocked() if s.bark_url == normalized), None)

    def upsert(
        self,
        *,
        sub_id: Optional[str],
        label: str,
        bark_url: str,
        location_id: str,
        location_name: str,
        lat: str,
        lon: str,
        enable_daily: bool,
        enable_watch: bool,
        quiet_hours: str,
        watch_interval_minutes: int = DEFAULT_WATCH_INTERVAL_MINUTES,
    ) -> Subscriber:
        normalized_bark = normalize_bark_url(bark_url)
        normalized_interval = normalize_watch_interval(watch_interval_minutes)
        now_iso = datetime.now().astimezone().isoformat(timespec="seconds")

        with self._lock:
            subscribers = self._load_all_unlocked()
            existing_idx: Optional[int] = None

            if sub_id:
                for idx, sub in enumerate(subscribers):
                    if sub.id == sub_id.strip():
                        existing_idx = idx
                        break

            if existing_idx is None:
                for idx, sub in enumerate(subscribers):
                    if sub.bark_url == normalized_bark:
                        existing_idx = idx
                        break

            assigned_id = (
                subscribers[existing_idx].id
                if existing_idx is not None
                else (sub_id.strip() if sub_id and sub_id.strip() else secrets.token_hex(6))
            )

            record = Subscriber(
                id=assigned_id,
                label=label.strip() or "我的设备",
                bark_url=normalized_bark,
                location_id=location_id.strip(),
                location_name=location_name.strip() or f"{lon},{lat}",
                lat=lat.strip(),
                lon=lon.strip(),
                enable_daily=bool(enable_daily),
                enable_watch=bool(enable_watch),
                watch_interval_minutes=normalized_interval,
                quiet_hours=quiet_hours.strip(),
                updated_at=now_iso,
            )

            if existing_idx is not None:
                subscribers[existing_idx] = record
            else:
                subscribers.append(record)

            self._save_all_unlocked(subscribers)
            return record
