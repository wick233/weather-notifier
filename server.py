"""Lightweight standard-library HTTP server with SQLite user login & Bark settings."""

from __future__ import annotations

import hmac
import http.cookies
import json
import logging
import urllib.parse
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from auth import (
    SESSION_COOKIE_NAME,
    SESSION_MAX_AGE_SECONDS,
    create_session_token,
    verify_session_token,
)
from config import Config, parse_quiet_hours
from db import Database, User
from http_client import HttpError
from monitor import send_test_for_location
from qweather import LocationInfo, QWeatherClient, QWeatherError
from subscribers import normalize_bark_url, normalize_watch_interval

logger = logging.getLogger("weather_notifier.web")

_MAX_BODY_BYTES = 32 * 1024


@dataclass(frozen=True)
class AuthContext:
    """Resolved authentication context for an incoming request."""

    user: Optional[User]
    legacy_access: bool = False


def _validate_coords(lat_raw: Any, lon_raw: Any) -> Tuple[str, str]:
    try:
        lat_val = float(str(lat_raw).strip())
        lon_val = float(str(lon_raw).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("经纬度格式无效") from exc
    if not (-90.0 <= lat_val <= 90.0 and -180.0 <= lon_val <= 180.0):
        raise ValueError("经纬度超出有效范围")
    return f"{lat_val:.5f}", f"{lon_val:.5f}"


def _resolve_coords_info(
    api: QWeatherClient, lat: str, lon: str, fallback_name: str = ""
) -> LocationInfo:
    try:
        return api.lookup_city(f"{lon},{lat}")
    except (HttpError, QWeatherError):
        return LocationInfo(
            name=fallback_name or f"{lon},{lat}",
            adm2="",
            adm1="",
            location_id="",
            lat=lat,
            lon=lon,
        )


def _extract_session_cookie(cookie_header: str) -> str:
    if not cookie_header:
        return ""
    jar: http.cookies.SimpleCookie = http.cookies.SimpleCookie()
    try:
        jar.load(cookie_header)
    except http.cookies.CookieError:
        return ""
    morsel = jar.get(SESSION_COOKIE_NAME)
    return morsel.value if morsel else ""


class WeatherWebApp:
    """Application state shared across HTTP request handler threads."""

    def __init__(
        self,
        config: Config,
        *,
        html_path: Path,
        client: Optional[QWeatherClient] = None,
    ) -> None:
        self.config = config
        self.html_path = html_path
        self.client = client or QWeatherClient(config.qweather_api_host, config.qweather_api_key)
        assert config.db_file is not None
        self.db = Database(
            config.db_file,
            legacy_subscribers_file=config.subscribers_file,
            legacy_state_file=config.state_file,
        )
        self.session_secret = self.db.get_or_create_session_secret()

    def verify_invite_code(self, candidate: str) -> bool:
        expected = self.config.web_access_code
        if not expected:
            return True
        clean = candidate.strip()
        return bool(clean) and hmac.compare_digest(clean, expected)

    def authenticate_request(
        self,
        *,
        cookie_header: str,
        access_header: str,
        api_token_header: str,
        query: Optional[Dict[str, List[str]]] = None,
        body: Optional[Dict[str, Any]] = None,
    ) -> Optional[AuthContext]:
        session_token = _extract_session_cookie(cookie_header)
        if session_token:
            user_id = verify_session_token(session_token, self.session_secret)
            if user_id:
                user = self.db.get_user_by_id(user_id)
                if user:
                    return AuthContext(user=user)

        api_token = api_token_header.strip()
        if not api_token and query:
            api_token = (query.get("token") or [""])[0].strip()
        if not api_token and body:
            api_token = str(body.get("token", "")).strip()
        if api_token:
            user = self.db.get_user_by_api_token(api_token)
            if user:
                return AuthContext(user=user)

        expected_code = self.config.web_access_code
        if expected_code:
            candidate = access_header.strip()
            if not candidate and body:
                candidate = str(body.get("access_code", "")).strip()
            if candidate and hmac.compare_digest(candidate, expected_code):
                return AuthContext(user=None, legacy_access=True)

        return None

    def make_session_cookie(self, user_id: str, *, is_https: bool) -> str:
        token = create_session_token(user_id, self.session_secret)
        parts = [
            f"{SESSION_COOKIE_NAME}={token}",
            "HttpOnly",
            "Path=/",
            "SameSite=Lax",
            f"Max-Age={SESSION_MAX_AGE_SECONDS}",
        ]
        if is_https:
            parts.append("Secure")
        return "; ".join(parts)

    @staticmethod
    def clear_session_cookie(*, is_https: bool) -> str:
        parts = [
            f"{SESSION_COOKIE_NAME}=",
            "HttpOnly",
            "Path=/",
            "SameSite=Lax",
            "Max-Age=0",
        ]
        if is_https:
            parts.append("Secure")
        return "; ".join(parts)

    def handle_register(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        invite_code = str(body.get("invite_code") or body.get("access_code") or "")
        if not self.verify_invite_code(invite_code):
            return 401, {"ok": False, "error": "邀请口令不正确"}

        username = str(body.get("username", ""))
        password = str(body.get("password", ""))
        user = self.db.create_user(username, password)
        return 200, {"ok": True, "user": user.to_public_dict(), "subscriber": None}

    def handle_login(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        username = str(body.get("username", ""))
        password = str(body.get("password", ""))
        user = self.db.authenticate_user(username, password)
        if not user:
            return 401, {"ok": False, "error": "用户名或密码错误"}
        sub = self.db.get_subscriber_by_user_id(user.id)
        return 200, {
            "ok": True,
            "user": user.to_public_dict(),
            "subscriber": sub.to_dict() if sub else None,
        }

    def handle_geo(self, query: Dict[str, List[str]]) -> Tuple[int, Dict[str, Any]]:
        lat_raw = (query.get("lat") or [""])[0].strip()
        lon_raw = (query.get("lon") or [""])[0].strip()
        q_raw = (query.get("q") or [""])[0].strip()

        if lat_raw and lon_raw:
            lat, lon = _validate_coords(lat_raw, lon_raw)
            info = _resolve_coords_info(self.client, lat, lon)
            item = info.to_dict()
            item["display_name"] = info.display_name
            return 200, {"ok": True, "locations": [item]}

        if not q_raw:
            raise ValueError("请提供城市关键词 q 或经纬度 lat/lon")

        matches = self.client.search_cities(q_raw, limit=5)
        items = []
        for info in matches:
            d = info.to_dict()
            d["display_name"] = info.display_name
            items.append(d)
        return 200, {"ok": True, "locations": items}

    def handle_get_subscriber(
        self, auth: AuthContext, query: Dict[str, List[str]]
    ) -> Tuple[int, Dict[str, Any]]:
        if auth.user is not None:
            sub = self.db.get_subscriber_by_user_id(auth.user.id)
            return 200, {"ok": True, "subscriber": sub.to_dict() if sub else None}

        sub_id = (query.get("id") or [""])[0].strip()
        bark_url = (query.get("bark_url") or [""])[0].strip()
        if sub_id:
            sub = self.db.get_subscriber_by_id(sub_id)
        elif bark_url:
            sub = self.db.find_subscriber_by_bark_url(bark_url)
        else:
            raise ValueError("缺少 id 或 bark_url 参数")
        return 200, {"ok": True, "subscriber": sub.to_dict() if sub else None}

    def handle_save_subscriber(
        self, auth: AuthContext, body: Dict[str, Any]
    ) -> Tuple[int, Dict[str, Any]]:
        bark_url = str(body.get("bark_url", ""))
        label = str(body.get("label", "我的设备"))
        sub_id = str(body.get("id", "")).strip() or None
        enable_daily = bool(body.get("enable_daily", True))
        enable_watch = bool(body.get("enable_watch", True))
        watch_interval_minutes = normalize_watch_interval(body.get("watch_interval_minutes"))
        quiet_hours = str(body.get("quiet_hours", "23:30-05:50")).strip()
        parse_quiet_hours(quiet_hours)

        lat_raw = body.get("lat", "")
        lon_raw = body.get("lon", "")
        location_id = str(body.get("location_id", "")).strip()
        location_name = str(body.get("location_name", "")).strip()

        if str(lat_raw).strip() and str(lon_raw).strip():
            lat, lon = _validate_coords(lat_raw, lon_raw)
            if not location_name or not location_id:
                resolved = _resolve_coords_info(self.client, lat, lon, fallback_name=location_name)
                location_id = location_id or resolved.location_id
                location_name = location_name or resolved.display_name
        else:
            city_query = location_name or str(body.get("location_query", "")).strip()
            if not city_query:
                raise ValueError("请先获取定位或选择城市")
            resolved = self.client.lookup_city(city_query)
            lat, lon = resolved.lat, resolved.lon
            location_id = resolved.location_id
            location_name = resolved.display_name

        saved = self.db.upsert_subscriber(
            user_id=auth.user.id if auth.user else "",
            sub_id=None if auth.user else sub_id,
            label=label,
            bark_url=bark_url,
            location_id=location_id,
            location_name=location_name,
            lat=lat,
            lon=lon,
            enable_daily=enable_daily,
            enable_watch=enable_watch,
            watch_interval_minutes=watch_interval_minutes,
            quiet_hours=quiet_hours,
        )
        return 200, {"ok": True, "subscriber": saved.to_dict()}

    def handle_update_location(
        self, auth: AuthContext, body: Dict[str, Any]
    ) -> Tuple[int, Dict[str, Any]]:
        existing = None
        if auth.user is not None:
            existing = self.db.get_subscriber_by_user_id(auth.user.id)
        if existing is None:
            sub_id = str(body.get("id", "")).strip()
            bark_url = str(body.get("bark_url", "")).strip()
            if sub_id:
                existing = self.db.get_subscriber_by_id(sub_id)
            elif bark_url:
                existing = self.db.find_subscriber_by_bark_url(bark_url)

        if existing is None:
            return 404, {"ok": False, "error": "未找到对应的订阅配置，请先在设置页保存一次"}

        if auth.user and existing.user_id and existing.user_id != auth.user.id:
            return 403, {"ok": False, "error": "无权修改该订阅配置"}

        lat, lon = _validate_coords(body.get("lat"), body.get("lon"))
        resolved = _resolve_coords_info(self.client, lat, lon)
        saved = self.db.upsert_subscriber(
            user_id=existing.user_id or (auth.user.id if auth.user else ""),
            sub_id=existing.id,
            label=existing.label,
            bark_url=existing.bark_url,
            location_id=resolved.location_id,
            location_name=resolved.display_name,
            lat=lat,
            lon=lon,
            enable_daily=existing.enable_daily,
            enable_watch=existing.enable_watch,
            watch_interval_minutes=existing.watch_interval_minutes,
            quiet_hours=existing.quiet_hours,
        )
        return 200, {"ok": True, "subscriber": saved.to_dict()}

    def handle_test_push(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        bark_url = normalize_bark_url(str(body.get("bark_url", "")))
        lat_raw = body.get("lat", "")
        lon_raw = body.get("lon", "")
        location_id = str(body.get("location_id", "")).strip()
        location_name = str(body.get("location_name", "")).strip()

        if str(lat_raw).strip() and str(lon_raw).strip():
            lat, lon = _validate_coords(lat_raw, lon_raw)
            info = LocationInfo(
                name=location_name or f"{lon},{lat}",
                adm2="",
                adm1="",
                location_id=location_id,
                lat=lat,
                lon=lon,
            )
            if not location_name:
                info = _resolve_coords_info(self.client, lat, lon)
        else:
            city_query = location_name or str(body.get("location_query", "")).strip()
            if not city_query:
                raise ValueError("请先获取定位或选择城市再发送测试")
            info = self.client.lookup_city(city_query)

        results = send_test_for_location(
            self.config, info, bark_url=bark_url, client=self.client
        )
        if not results or not all(r.ok for r in results):
            detail = "; ".join(r.detail for r in results if not r.ok) or "Bark 推送失败"
            return 502, {"ok": False, "error": detail}
        return 200, {"ok": True, "location_name": info.display_name}


def _make_handler(app: WeatherWebApp) -> type[BaseHTTPRequestHandler]:
    class RequestHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            logger.info("%s - %s", self.address_string(), format % args)

        def _is_https(self) -> bool:
            return self.headers.get("X-Forwarded-Proto", "").strip().lower() == "https"

        def _send_bytes(
            self,
            status: int,
            content_type: str,
            raw: bytes,
            *,
            extra_headers: Optional[List[Tuple[str, str]]] = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            if extra_headers:
                for key, value in extra_headers:
                    self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(raw)

        def _send_json(
            self,
            status: int,
            payload: Dict[str, Any],
            *,
            extra_headers: Optional[List[Tuple[str, str]]] = None,
        ) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(
                status,
                "application/json; charset=utf-8",
                raw,
                extra_headers=extra_headers,
            )

        def _send_html(self) -> None:
            if not app.html_path.is_file():
                self._send_json(404, {"ok": False, "error": "设置页面文件不存在"})
                return
            self._send_bytes(200, "text/html; charset=utf-8", app.html_path.read_bytes())

        def do_HEAD(self) -> None:
            self.do_GET()

        def _read_json_body(self) -> Dict[str, Any]:
            length_raw = self.headers.get("Content-Length", "0").strip()
            length = int(length_raw) if length_raw.isdigit() else 0
            if length > _MAX_BODY_BYTES:
                raise OverflowError("请求体过大")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("JSON 格式错误") from exc
            if not isinstance(parsed, dict):
                raise ValueError("请求体必须是 JSON 对象")
            return parsed

        def _authenticate(
            self,
            query: Optional[Dict[str, List[str]]] = None,
            body: Optional[Dict[str, Any]] = None,
        ) -> Optional[AuthContext]:
            return app.authenticate_request(
                cookie_header=self.headers.get("Cookie", ""),
                access_header=self.headers.get("X-Access-Code", ""),
                api_token_header=self.headers.get("X-Api-Token", ""),
                query=query,
                body=body,
            )

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)

            try:
                if path in {"/", "/index.html"}:
                    self._send_html()
                    return
                if path == "/healthz":
                    self._send_json(200, {"ok": True})
                    return
                if path == "/api/meta":
                    auth = self._authenticate(query=query)
                    user_dict = auth.user.to_public_dict() if auth and auth.user else None
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "requires_invite_code": bool(app.config.web_access_code),
                            "user": user_dict,
                        },
                    )
                    return

                if path.startswith("/api/"):
                    auth = self._authenticate(query=query)
                    if auth is None:
                        self._send_json(401, {"ok": False, "error": "请先登录后再操作"})
                        return

                    if path == "/api/geo":
                        status, payload = app.handle_geo(query)
                        self._send_json(status, payload)
                        return
                    if path == "/api/subscriber":
                        status, payload = app.handle_get_subscriber(auth, query)
                        self._send_json(status, payload)
                        return

                self._send_json(404, {"ok": False, "error": "Not found"})
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except (HttpError, QWeatherError) as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            except Exception as exc:  # pragma: no cover - defensive fallback
                logger.exception("Unhandled GET error")
                self._send_json(500, {"ok": False, "error": f"服务器内部错误: {exc}"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)

            try:
                body = self._read_json_body()

                if path == "/api/auth/register":
                    status, payload = app.handle_register(body)
                    headers = (
                        [("Set-Cookie", app.make_session_cookie(payload["user"]["id"], is_https=self._is_https()))]
                        if status == 200
                        else None
                    )
                    self._send_json(status, payload, extra_headers=headers)
                    return

                if path == "/api/auth/login":
                    status, payload = app.handle_login(body)
                    headers = (
                        [("Set-Cookie", app.make_session_cookie(payload["user"]["id"], is_https=self._is_https()))]
                        if status == 200
                        else None
                    )
                    self._send_json(status, payload, extra_headers=headers)
                    return

                if path == "/api/auth/logout":
                    self._send_json(
                        200,
                        {"ok": True},
                        extra_headers=[("Set-Cookie", app.clear_session_cookie(is_https=self._is_https()))],
                    )
                    return

                auth = self._authenticate(query=query, body=body)
                if auth is None:
                    self._send_json(401, {"ok": False, "error": "请先登录后再操作"})
                    return

                if path == "/api/auth/rotate-token":
                    if auth.user is None:
                        self._send_json(401, {"ok": False, "error": "需要账号登录"})
                        return
                    updated = app.db.rotate_api_token(auth.user.id)
                    if not updated:
                        self._send_json(404, {"ok": False, "error": "账号不存在"})
                        return
                    self._send_json(200, {"ok": True, "user": updated.to_public_dict()})
                    return

                if path == "/api/subscriber":
                    status, payload = app.handle_save_subscriber(auth, body)
                    self._send_json(status, payload)
                    return
                if path == "/api/location":
                    status, payload = app.handle_update_location(auth, body)
                    self._send_json(status, payload)
                    return
                if path == "/api/test":
                    status, payload = app.handle_test_push(body)
                    self._send_json(status, payload)
                    return

                self._send_json(404, {"ok": False, "error": "Not found"})
            except OverflowError as exc:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": str(exc)})
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except (HttpError, QWeatherError) as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            except Exception as exc:  # pragma: no cover - defensive fallback
                logger.exception("Unhandled POST error")
                self._send_json(500, {"ok": False, "error": f"服务器内部错误: {exc}"})

    return RequestHandler


def create_server(
    config: Config,
    *,
    html_path: Path,
    client: Optional[QWeatherClient] = None,
    host: Optional[str] = None,
    port: Optional[int] = None,
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer instance."""
    app = WeatherWebApp(config, html_path=html_path, client=client)
    bind_host = host if host is not None else config.web_host
    bind_port = port if port is not None else config.web_port
    return ThreadingHTTPServer((bind_host, bind_port), _make_handler(app))


def run_server(config: Config, *, base_dir: Path) -> None:
    """Start the blocking Web settings server."""
    html_path = base_dir / "web" / "index.html"
    server = create_server(config, html_path=html_path)
    logger.info(
        "Weather settings web server listening on http://%s:%s",
        config.web_host,
        config.web_port,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down web server...")
    finally:
        server.server_close()
