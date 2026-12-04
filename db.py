"""SQLite database backend for users, subscriptions, watch state, and geo cache."""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from auth import hash_password, verify_password
from storage import read_json_safe
from subscribers import (
    DEFAULT_WATCH_INTERVAL_MINUTES,
    Subscriber,
    normalize_bark_url,
    normalize_watch_interval,
)

logger = logging.getLogger("weather_notifier.db")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    username_lower TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    api_token TEXT UNIQUE NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL,
    bark_url TEXT NOT NULL,
    location_id TEXT NOT NULL,
    location_name TEXT NOT NULL,
    lat TEXT NOT NULL,
    lon TEXT NOT NULL,
    enable_daily INTEGER NOT NULL DEFAULT 1,
    enable_watch INTEGER NOT NULL DEFAULT 1,
    watch_interval_minutes INTEGER NOT NULL DEFAULT 5,
    quiet_hours TEXT NOT NULL DEFAULT '23:30-05:50',
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_subscriptions_user_id ON subscriptions(user_id);
CREATE INDEX IF NOT EXISTS idx_subscriptions_bark_url ON subscriptions(bark_url);

CREATE TABLE IF NOT EXISTS watch_state (
    sub_id TEXT PRIMARY KEY,
    last_checked_at REAL NOT NULL DEFAULT 0,
    active_level INTEGER NOT NULL DEFAULT 0,
    active_category TEXT NOT NULL DEFAULT '',
    last_notified_at REAL NOT NULL DEFAULT 0,
    seen_alert_ids TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS geo_cache (
    query TEXT PRIMARY KEY,
    payload TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class User:
    """Registered user account."""

    id: str
    username: str
    api_token: str
    created_at: str

    def to_public_dict(self) -> Dict[str, str]:
        return asdict(self)


def _validate_username(raw_username: str) -> str:
    username = raw_username.strip()
    if len(username) < 2 or len(username) > 32:
        raise ValueError("用户名长度需在 2 到 32 个字符之间")
    if any(ch.isspace() for ch in username):
        raise ValueError("用户名不能包含空格")
    return username


def _row_to_subscriber(row: sqlite3.Row) -> Subscriber:
    return Subscriber(
        id=str(row["id"]),
        user_id=str(row["user_id"] or ""),
        label=str(row["label"]),
        bark_url=str(row["bark_url"]),
        location_id=str(row["location_id"]),
        location_name=str(row["location_name"]),
        lat=str(row["lat"]),
        lon=str(row["lon"]),
        enable_daily=bool(row["enable_daily"]),
        enable_watch=bool(row["enable_watch"]),
        watch_interval_minutes=int(row["watch_interval_minutes"]),
        quiet_hours=str(row["quiet_hours"]),
        updated_at=str(row["updated_at"]),
    )


class Database:
    """SQLite persistence manager using WAL mode."""

    def __init__(
        self,
        db_path: Path,
        *,
        legacy_subscribers_file: Optional[Path] = None,
        legacy_state_file: Optional[Path] = None,
    ) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        if legacy_subscribers_file or legacy_state_file:
            self._migrate_legacy_json(legacy_subscribers_file, legacy_state_file)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)

    def _migrate_legacy_json(
        self,
        legacy_subscribers_file: Optional[Path],
        legacy_state_file: Optional[Path],
    ) -> None:
        with self._connect() as conn:
            already_migrated = conn.execute(
                "SELECT value FROM app_meta WHERE key = 'legacy_json_migrated'"
            ).fetchone()
            if already_migrated:
                return

            if legacy_subscribers_file and legacy_subscribers_file.is_file():
                sub_count = conn.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0]
                if sub_count == 0:
                    raw = read_json_safe(legacy_subscribers_file, {})
                    items = raw.get("subscribers") if isinstance(raw, dict) else []
                    if isinstance(items, list):
                        for item in items:
                            if not isinstance(item, dict) or not item.get("id"):
                                continue
                            sub = Subscriber.from_dict(item)
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO subscriptions (
                                    id, user_id, label, bark_url, location_id, location_name,
                                    lat, lon, enable_daily, enable_watch,
                                    watch_interval_minutes, quiet_hours, updated_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    sub.id,
                                    sub.user_id,
                                    sub.label,
                                    sub.bark_url,
                                    sub.location_id,
                                    sub.location_name,
                                    sub.lat,
                                    sub.lon,
                                    int(sub.enable_daily),
                                    int(sub.enable_watch),
                                    sub.watch_interval_minutes,
                                    sub.quiet_hours,
                                    sub.updated_at,
                                ),
                            )

            if legacy_state_file and legacy_state_file.is_file():
                raw_state = read_json_safe(legacy_state_file, {})
                if isinstance(raw_state, dict):
                    self._import_legacy_state_conn(conn, "__env__", raw_state)
                    sub_states = raw_state.get("subscribers")
                    if isinstance(sub_states, dict):
                        for sub_id, bucket in sub_states.items():
                            if isinstance(bucket, dict):
                                self._import_legacy_state_conn(conn, str(sub_id), bucket)
                    loc_cache = raw_state.get("location_cache")
                    if isinstance(loc_cache, dict):
                        for query_key, payload in loc_cache.items():
                            if isinstance(payload, dict):
                                conn.execute(
                                    "INSERT OR IGNORE INTO geo_cache (query, payload) VALUES (?, ?)",
                                    (str(query_key), json.dumps(payload, ensure_ascii=False)),
                                )

            conn.execute(
                "INSERT OR REPLACE INTO app_meta (key, value) VALUES ('legacy_json_migrated', '1')"
            )

    @staticmethod
    def _import_legacy_state_conn(
        conn: sqlite3.Connection, sub_id: str, bucket: Dict[str, Any]
    ) -> None:
        watch = bucket.get("watch") if isinstance(bucket.get("watch"), dict) else {}
        seen = bucket.get("seen_alert_ids")
        seen_json = json.dumps(list(seen)[-200:] if isinstance(seen, list) else [], ensure_ascii=False)
        conn.execute(
            """
            INSERT OR IGNORE INTO watch_state (
                sub_id, last_checked_at, active_level, active_category, last_notified_at, seen_alert_ids
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                sub_id,
                float(watch.get("last_checked_at") or 0.0),
                int(watch.get("active_level") or 0),
                str(watch.get("active_category") or ""),
                float(watch.get("last_notified_at") or 0.0),
                seen_json,
            ),
        )

    def get_or_create_session_secret(self) -> str:
        """Fetch persistent HMAC secret from app_meta, creating it if absent."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM app_meta WHERE key = 'session_secret'"
            ).fetchone()
            if row:
                return str(row["value"])
            secret = secrets.token_hex(32)
            conn.execute(
                "INSERT INTO app_meta (key, value) VALUES ('session_secret', ?)",
                (secret,),
            )
            return secret

    def create_user(self, username: str, password: str) -> User:
        """Register a new user with scrypt-hashed password and unique API token."""
        clean_name = _validate_username(username)
        pwd_hash = hash_password(password)
        user_id = secrets.token_hex(6)
        api_token = secrets.token_hex(16)
        now_iso = datetime.now().astimezone().isoformat(timespec="seconds")

        with self._connect() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO users (id, username, username_lower, password_hash, api_token, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (user_id, clean_name, clean_name.lower(), pwd_hash, api_token, now_iso),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("该用户名已被注册") from exc

        return User(id=user_id, username=clean_name, api_token=api_token, created_at=now_iso)

    def authenticate_user(self, username: str, password: str) -> Optional[User]:
        """Verify username and password, returning User on success or None."""
        clean_lower = username.strip().lower()
        if not clean_lower or not password:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, username, password_hash, api_token, created_at FROM users WHERE username_lower = ?",
                (clean_lower,),
            ).fetchone()
            if not row or not verify_password(password, str(row["password_hash"])):
                return None
            return User(
                id=str(row["id"]),
                username=str(row["username"]),
                api_token=str(row["api_token"]),
                created_at=str(row["created_at"]),
            )

    def get_user_by_id(self, user_id: str) -> Optional[User]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, username, api_token, created_at FROM users WHERE id = ?",
                (user_id.strip(),),
            ).fetchone()
            if not row:
                return None
            return User(
                id=str(row["id"]),
                username=str(row["username"]),
                api_token=str(row["api_token"]),
                created_at=str(row["created_at"]),
            )

    def get_user_by_api_token(self, api_token: str) -> Optional[User]:
        token = api_token.strip()
        if not token:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, username, api_token, created_at FROM users WHERE api_token = ?",
                (token,),
            ).fetchone()
            if not row:
                return None
            return User(
                id=str(row["id"]),
                username=str(row["username"]),
                api_token=str(row["api_token"]),
                created_at=str(row["created_at"]),
            )

    def rotate_api_token(self, user_id: str) -> Optional[User]:
        new_token = secrets.token_hex(16)
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE users SET api_token = ? WHERE id = ?",
                (new_token, user_id.strip()),
            )
            if cur.rowcount == 0:
                return None
        return self.get_user_by_id(user_id)

    def list_subscribers(self) -> List[Subscriber]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM subscriptions ORDER BY updated_at ASC").fetchall()
            return [_row_to_subscriber(r) for r in rows]

    def get_subscriber_by_id(self, sub_id: str) -> Optional[Subscriber]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM subscriptions WHERE id = ?", (sub_id.strip(),)
            ).fetchone()
            return _row_to_subscriber(row) if row else None

    def get_subscriber_by_user_id(self, user_id: str) -> Optional[Subscriber]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM subscriptions WHERE user_id = ? ORDER BY updated_at DESC LIMIT 1",
                (user_id.strip(),),
            ).fetchone()
            return _row_to_subscriber(row) if row else None

    def find_subscriber_by_bark_url(self, raw_bark_url: str) -> Optional[Subscriber]:
        normalized = normalize_bark_url(raw_bark_url)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM subscriptions WHERE bark_url = ? ORDER BY updated_at DESC LIMIT 1",
                (normalized,),
            ).fetchone()
            return _row_to_subscriber(row) if row else None

    def upsert_subscriber(
        self,
        *,
        user_id: str = "",
        sub_id: Optional[str] = None,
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

        with self._connect() as conn:
            existing: Optional[sqlite3.Row] = None
            if user_id:
                existing = conn.execute(
                    "SELECT * FROM subscriptions WHERE user_id = ? LIMIT 1",
                    (user_id,),
                ).fetchone()
            if existing is None and sub_id:
                existing = conn.execute(
                    "SELECT * FROM subscriptions WHERE id = ?",
                    (sub_id.strip(),),
                ).fetchone()
            if existing is None:
                # Claim an unowned legacy subscription if its Bark URL matches
                existing = conn.execute(
                    "SELECT * FROM subscriptions WHERE bark_url = ? AND (user_id = '' OR user_id = ?) LIMIT 1",
                    (normalized_bark, user_id),
                ).fetchone()

            assigned_id = (
                str(existing["id"])
                if existing is not None
                else (sub_id.strip() if sub_id and sub_id.strip() else secrets.token_hex(6))
            )
            owner_id = user_id or (str(existing["user_id"]) if existing is not None else "")

            record = Subscriber(
                id=assigned_id,
                user_id=owner_id,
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

            conn.execute(
                """
                INSERT INTO subscriptions (
                    id, user_id, label, bark_url, location_id, location_name,
                    lat, lon, enable_daily, enable_watch,
                    watch_interval_minutes, quiet_hours, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    user_id = excluded.user_id,
                    label = excluded.label,
                    bark_url = excluded.bark_url,
                    location_id = excluded.location_id,
                    location_name = excluded.location_name,
                    lat = excluded.lat,
                    lon = excluded.lon,
                    enable_daily = excluded.enable_daily,
                    enable_watch = excluded.enable_watch,
                    watch_interval_minutes = excluded.watch_interval_minutes,
                    quiet_hours = excluded.quiet_hours,
                    updated_at = excluded.updated_at
                """,
                (
                    record.id,
                    record.user_id,
                    record.label,
                    record.bark_url,
                    record.location_id,
                    record.location_name,
                    record.lat,
                    record.lon,
                    int(record.enable_daily),
                    int(record.enable_watch),
                    record.watch_interval_minutes,
                    record.quiet_hours,
                    record.updated_at,
                ),
            )
            return record

    def get_watch_bucket(self, sub_id: str) -> Dict[str, Any]:
        """Load watch_state row in the bucket format expected by monitor.py."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM watch_state WHERE sub_id = ?",
                (sub_id,),
            ).fetchone()
            if not row:
                return {"seen_alert_ids": [], "watch": {}}
            try:
                seen = json.loads(str(row["seen_alert_ids"]))
                if not isinstance(seen, list):
                    seen = []
            except json.JSONDecodeError:
                seen = []
            return {
                "seen_alert_ids": seen,
                "watch": {
                    "last_checked_at": float(row["last_checked_at"]),
                    "active_level": int(row["active_level"]),
                    "active_category": str(row["active_category"]),
                    "last_notified_at": float(row["last_notified_at"]),
                },
            }

    def save_watch_bucket(self, sub_id: str, bucket: Dict[str, Any]) -> None:
        watch = bucket.get("watch") if isinstance(bucket.get("watch"), dict) else {}
        seen = bucket.get("seen_alert_ids")
        seen_json = json.dumps(list(seen)[-200:] if isinstance(seen, list) else [], ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO watch_state (
                    sub_id, last_checked_at, active_level, active_category, last_notified_at, seen_alert_ids
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(sub_id) DO UPDATE SET
                    last_checked_at = excluded.last_checked_at,
                    active_level = excluded.active_level,
                    active_category = excluded.active_category,
                    last_notified_at = excluded.last_notified_at,
                    seen_alert_ids = excluded.seen_alert_ids
                """,
                (
                    sub_id,
                    float(watch.get("last_checked_at") or 0.0),
                    int(watch.get("active_level") or 0),
                    str(watch.get("active_category") or ""),
                    float(watch.get("last_notified_at") or 0.0),
                    seen_json,
                ),
            )

    def get_geo_cache(self, query: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT payload FROM geo_cache WHERE query = ?", (query,)).fetchone()
            if not row:
                return None
            try:
                data = json.loads(str(row["payload"]))
                return data if isinstance(data, dict) else None
            except json.JSONDecodeError:
                return None

    def set_geo_cache(self, query: str, payload: Dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO geo_cache (query, payload) VALUES (?, ?)",
                (query, json.dumps(payload, ensure_ascii=False)),
            )
