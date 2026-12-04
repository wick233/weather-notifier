"""Unit tests for weather-notifier."""

from __future__ import annotations

import gzip
import http.cookiejar
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from auth import create_session_token, hash_password, verify_password, verify_session_token
from config import Config, parse_quiet_hours
from db import Database
from http_client import _decode_body
from monitor import (
    build_daily_report,
    classify_weather_text,
    is_in_quiet_hours,
    run_daily,
    run_watch,
)
from notifier import DeliveryResult, send_notifications
from qweather import LocationInfo, QWeatherClient
from server import create_server
from subscribers import SubscriberStore, normalize_bark_url, normalize_watch_interval


class _FakeClient:
    """In-memory stub for QWeatherClient."""

    def __init__(
        self,
        *,
        daily: List[Dict[str, Any]] | None = None,
        hourly: List[Dict[str, Any]] | None = None,
        minutely: Dict[str, Any] | None = None,
        alerts: List[Dict[str, Any]] | None = None,
    ) -> None:
        self.daily = daily or []
        self.hourly = hourly or []
        self.minutely = minutely
        self.alerts = alerts or []
        self.location = LocationInfo(
            name="东城",
            adm2="北京",
            adm1="北京市",
            location_id="101011600",
            lat="39.91755",
            lon="116.41876",
        )

    def lookup_city(self, location_query: str) -> LocationInfo:
        del location_query
        return self.location

    def search_cities(self, location_query: str, limit: int = 5) -> List[LocationInfo]:
        del location_query, limit
        return [self.location]

    def resolve_location(self, location_query: str, state: Dict[str, Any]) -> LocationInfo:
        state.setdefault("location_cache", {})[location_query] = self.location.to_dict()
        return self.location

    def get_daily_3d(self, location: LocationInfo) -> List[Dict[str, Any]]:
        del location
        return self.daily

    def get_hourly_24h(self, location: LocationInfo) -> List[Dict[str, Any]]:
        del location
        return self.hourly

    def get_minutely_5m(self, location: LocationInfo) -> Dict[str, Any]:
        del location
        return self.minutely or {"code": "200", "summary": "未来两小时无降水", "minutely": []}

    def get_alerts(self, location: LocationInfo) -> List[Dict[str, Any]]:
        del location
        return self.alerts


class ConfigAndHttpTests(unittest.TestCase):
    def test_load_config_from_env_file_normalizes_host(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env_file = tmp_path / ".env"
            env_file.write_text(
                'QWEATHER_API_HOST="https://abc.qweatherapi.com/"\n'
                "QWEATHER_API_KEY=secret123\n"
                "WEATHER_LOCATION=北京\n"
                "BARK_URL=https://api.day.app/testkey\n"
                "QUIET_HOURS=23:30-05:50\n",
                encoding="utf-8",
            )
            saved_env = os.environ.copy()
            try:
                for key in (
                    "QWEATHER_API_HOST",
                    "QWEATHER_API_KEY",
                    "WEATHER_LOCATION",
                    "BARK_URL",
                    "QUIET_HOURS",
                ):
                    os.environ.pop(key, None)

                cfg = Config.from_env(tmp_path, env_file=env_file)
                self.assertEqual(cfg.qweather_api_host, "abc.qweatherapi.com")
                self.assertEqual(cfg.qweather_api_key, "secret123")
                self.assertEqual(cfg.quiet_hours, (23 * 60 + 30, 5 * 60 + 50))
                self.assertTrue(cfg.has_any_notifier())
            finally:
                os.environ.clear()
                os.environ.update(saved_env)

    def test_decode_gzip_body(self) -> None:
        compressed = gzip.compress('{"code":"200","ok":true}'.encode("utf-8"))
        self.assertEqual(_decode_body(compressed, "gzip"), '{"code":"200","ok":true}')
        self.assertEqual(_decode_body(compressed, ""), '{"code":"200","ok":true}')


class ClassificationAndQuietHoursTests(unittest.TestCase):
    def test_hazard_classification_priority(self) -> None:
        self.assertEqual(classify_weather_text("雷阵雨伴有冰雹"), (4, "冰雹"))
        self.assertEqual(classify_weather_text("雨夹雪"), (3, "雨夹雪"))
        self.assertEqual(classify_weather_text("小雪"), (3, "下雪"))
        self.assertEqual(classify_weather_text("冻雨"), (4, "冻雨"))
        self.assertEqual(classify_weather_text("小雨"), (1, "下雨"))
        self.assertIsNone(classify_weather_text("晴间多云"))

    def test_quiet_hours_overnight(self) -> None:
        qh = parse_quiet_hours("23:30-05:50")
        self.assertTrue(is_in_quiet_hours(qh, datetime(2026, 12, 4, 23, 45)))
        self.assertTrue(is_in_quiet_hours(qh, datetime(2026, 12, 5, 3, 10)))
        self.assertFalse(is_in_quiet_hours(qh, datetime(2026, 12, 5, 6, 0)))
        self.assertFalse(is_in_quiet_hours(qh, datetime(2026, 12, 4, 15, 0)))


class LocationCacheTests(unittest.TestCase):
    def test_resolve_location_uses_cache(self) -> None:
        client = QWeatherClient("example.qweatherapi.com", "key")
        state: Dict[str, Any] = {}
        with patch.object(
            client,
            "lookup_city",
            return_value=LocationInfo("海淀", "北京", "北京市", "101010200", "39.95", "116.30"),
        ) as mock_lookup:
            first = client.resolve_location("海淀,北京", state)
            second = client.resolve_location("海淀,北京", state)
            self.assertEqual(first, second)
            self.assertEqual(mock_lookup.call_count, 1)


class DailyAndWatchTests(unittest.TestCase):
    def _make_config(self, state_file: Path) -> Config:
        return Config(
            qweather_api_host="example.qweatherapi.com",
            qweather_api_key="test-key",
            weather_location="北京",
            watch_lookahead_hours=3,
            alert_cooldown_minutes=180,
            quiet_hours=(23 * 60 + 30, 5 * 60 + 50),
            enable_minutely=True,
            state_file=state_file,
            subscribers_file=state_file.parent / "subscribers.json",
            bark_url="https://api.day.app/demo",
        )

    def test_build_daily_report_contains_three_days_and_warnings(self) -> None:
        loc = LocationInfo("东城", "北京", "北京市", "101011600", "39.9", "116.4")
        daily = [
            {
                "fxDate": "2026-12-04",
                "textDay": "晴",
                "textNight": "多云",
                "tempMin": "-2",
                "tempMax": "8",
                "windDirDay": "北风",
                "windScaleDay": "3-4",
                "humidity": "35",
                "precip": "0.0",
            },
            {
                "fxDate": "2026-12-05",
                "textDay": "小雪",
                "textNight": "阴",
                "tempMin": "-4",
                "tempMax": "3",
                "windDirDay": "东北风",
                "windScaleDay": "3",
                "humidity": "65",
                "precip": "2.4",
            },
            {
                "fxDate": "2026-12-06",
                "textDay": "晴",
                "textNight": "晴",
                "tempMin": "-5",
                "tempMax": "6",
                "windDirDay": "西北风",
                "windScaleDay": "2",
                "humidity": "30",
                "precip": "0.0",
            },
        ]
        alerts = [{"headline": "北京市气象台发布寒潮蓝色预警"}]
        title, body = build_daily_report(loc, daily, alerts)
        self.assertIn("北京 · 东城", title)
        self.assertIn("今天", body)
        self.assertIn("明天", body)
        self.assertIn("后天", body)
        self.assertIn("明天下雪", body)
        self.assertIn("寒潮蓝色预警", body)

    def test_run_daily_sends_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_config(Path(tmp) / "state.json")
            client = _FakeClient(
                daily=[
                    {"fxDate": "2026-12-04", "textDay": "晴", "textNight": "晴", "tempMin": "0", "tempMax": "10"}
                ]
            )
            sent: List[tuple[str, str, bool]] = []
            with patch(
                "monitor.send_notifications",
                side_effect=lambda c, t, b, is_urgent=False: sent.append((t, b, is_urgent)) or [],
            ):
                run_daily(cfg, client=client)
            self.assertEqual(len(sent), 1)
            self.assertFalse(sent[0][2])

    def test_watch_dedup_escalation_and_alerts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_config(Path(tmp) / "state.json")
            sent: List[tuple[str, str, bool]] = []

            def fake_send(c: Config, t: str, b: str, is_urgent: bool = False):
                sent.append((t, b, is_urgent))
                return []

            t0 = datetime(2026, 12, 4, 10, 0)
            with patch("monitor.send_notifications", side_effect=fake_send):
                # 1. Clear weather -> no notification
                run_watch(
                    cfg,
                    client=_FakeClient(hourly=[{"fxTime": "2026-12-04T11:00+08:00", "text": "多云"}]),
                    now_dt=t0,
                )
                self.assertEqual(len(sent), 0)

                # 2. Sudden rain -> 1 notification
                rain_client = _FakeClient(
                    hourly=[{"fxTime": "2026-12-04T11:00+08:00", "text": "小雨", "pop": "80", "precip": "1.2", "temp": "12"}]
                )
                run_watch(cfg, client=rain_client, now_dt=t0 + timedelta(minutes=15))
                self.assertEqual(len(sent), 1)
                self.assertIn("下雨", sent[0][0])

                # 3. Same rain 15 minutes later -> deduplicated (no spam)
                run_watch(cfg, client=rain_client, now_dt=t0 + timedelta(minutes=30))
                self.assertEqual(len(sent), 1)

                # 4. Escalation to Hail within cooldown -> triggers immediately
                hail_client = _FakeClient(
                    hourly=[{"fxTime": "2026-12-04T12:00+08:00", "text": "雷阵雨伴有冰雹", "pop": "95", "precip": "10.0"}]
                )
                run_watch(cfg, client=hail_client, now_dt=t0 + timedelta(minutes=45))
                self.assertEqual(len(sent), 2)
                self.assertIn("冰雹", sent[1][0])

                # 5. Official alert deduplication
                alert_client = _FakeClient(
                    hourly=[{"fxTime": "2026-12-04T12:00+08:00", "text": "雷阵雨伴有冰雹"}],
                    alerts=[
                        {
                            "id": "alert-001",
                            "headline": "北京市发布冰雹黄色预警",
                            "description": "预计出现冰雹天气",
                            "eventType": {"name": "冰雹", "code": "1015"},
                            "severity": "moderate",
                        }
                    ],
                )
                run_watch(cfg, client=alert_client, now_dt=t0 + timedelta(minutes=60))
                self.assertEqual(len(sent), 3)
                self.assertIn("冰雹预警", sent[2][0])

                # Same alert ID again -> not duplicated
                run_watch(cfg, client=alert_client, now_dt=t0 + timedelta(minutes=75))
                self.assertEqual(len(sent), 3)

    def test_watch_minutely_rain_when_hourly_is_cloudy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_config(Path(tmp) / "state.json")
            sent: List[tuple[str, str, bool]] = []
            client = _FakeClient(
                hourly=[{"fxTime": "2026-12-04T14:00+08:00", "text": "多云"}],
                minutely={
                    "code": "200",
                    "summary": "25分钟后开始下小雨",
                    "minutely": [{"fxTime": "2026-12-04T13:45+08:00", "precip": "0.15", "type": "rain"}],
                },
            )
            with patch(
                "monitor.send_notifications",
                side_effect=lambda c, t, b, is_urgent=False: sent.append((t, b, is_urgent)) or [],
            ):
                run_watch(cfg, client=client, now_dt=datetime(2026, 12, 4, 13, 20))
            self.assertEqual(len(sent), 1)
            self.assertIn("25分钟后开始下小雨", sent[0][1])

    def test_quiet_hours_suppresses_light_rain_but_allows_hail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_config(Path(tmp) / "state.json")
            sent: List[tuple[str, str, bool]] = []
            night_dt = datetime(2026, 12, 5, 2, 0)
            with patch(
                "monitor.send_notifications",
                side_effect=lambda c, t, b, is_urgent=False: sent.append((t, b, is_urgent)) or [],
            ):
                run_watch(
                    cfg,
                    client=_FakeClient(hourly=[{"fxTime": "2026-12-05T03:00+08:00", "text": "小雨"}]),
                    now_dt=night_dt,
                )
                self.assertEqual(len(sent), 0)
                bucket = Database(cfg.db_file).get_watch_bucket("__env__")
                self.assertEqual(bucket.get("watch", {}).get("active_level", 0), 0)

                run_watch(
                    cfg,
                    client=_FakeClient(hourly=[{"fxTime": "2026-12-05T03:00+08:00", "text": "冰雹"}]),
                    now_dt=night_dt,
                )
                self.assertEqual(len(sent), 1)


class NotifierDispatchTests(unittest.TestCase):
    def test_partial_channel_failure_does_not_abort_others(self) -> None:
        cfg = Config(
            qweather_api_host="example.qweatherapi.com",
            qweather_api_key="k",
            weather_location="北京",
            watch_lookahead_hours=3,
            alert_cooldown_minutes=180,
            quiet_hours=None,
            enable_minutely=True,
            state_file=Path("/tmp/unused.json"),
            bark_url="https://api.day.app/bad",
            wecom_webhook="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=ok",
        )

        def fake_post(method: str, url: str, **kwargs: Any) -> Dict[str, Any]:
            del method, kwargs
            if "day.app" in url:
                return {"code": 400, "message": "invalid key"}
            return {"errcode": 0, "errmsg": "ok"}

        with patch("notifier.request_json", side_effect=fake_post):
            results = send_notifications(cfg, "标题", "正文", is_urgent=True)

        self.assertEqual(len(results), 2)
        self.assertFalse(results[0].ok)
        self.assertTrue(results[1].ok)


class SubscriberAndWebServerTests(unittest.TestCase):
    def test_normalize_bark_url(self) -> None:
        self.assertEqual(normalize_bark_url("AbCdEf123"), "https://api.day.app/AbCdEf123")
        self.assertEqual(
            normalize_bark_url("https://api.day.app/AbCdEf123/"),
            "https://api.day.app/AbCdEf123",
        )
        with self.assertRaises(ValueError):
            normalize_bark_url("https://api.day.app/")

    def test_multi_subscriber_daily_and_dedup_against_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            subs_path = tmp_path / "subscribers.json"
            store = SubscriberStore(subs_path)
            store.upsert(
                sub_id=None,
                label="PhoneA",
                bark_url="AbCdA",
                location_id="101011600",
                location_name="北京 · 东城",
                lat="39.91",
                lon="116.41",
                enable_daily=True,
                enable_watch=True,
                quiet_hours="",
            )
            store.upsert(
                sub_id=None,
                label="PhoneB",
                bark_url="AbCdB",
                location_id="101020100",
                location_name="上海",
                lat="31.23",
                lon="121.47",
                enable_daily=True,
                enable_watch=False,
                quiet_hours="",
            )
            cfg = Config(
                qweather_api_host="example.qweatherapi.com",
                qweather_api_key="k",
                weather_location="北京",
                watch_lookahead_hours=3,
                alert_cooldown_minutes=180,
                quiet_hours=None,
                enable_minutely=True,
                state_file=tmp_path / "state.json",
                subscribers_file=subs_path,
                bark_url="https://api.day.app/AbCdA",  # Same as PhoneA; should not double-send
            )
            client = _FakeClient(
                daily=[{"fxDate": "2026-12-04", "textDay": "晴", "textNight": "晴", "tempMin": "0", "tempMax": "10"}],
                hourly=[{"fxTime": "2026-12-04T15:00+08:00", "text": "小雪"}],
            )
            sent_barks: List[str] = []
            with patch(
                "monitor.send_notifications",
                side_effect=lambda c, t, b, is_urgent=False: sent_barks.append(c.bark_url) or [],
            ):
                run_daily(cfg, client=client)
                self.assertEqual(sent_barks, ["https://api.day.app/AbCdA", "https://api.day.app/AbCdB"])

                sent_barks.clear()
                run_watch(cfg, client=client, now_dt=datetime(2026, 12, 4, 14, 0))
                # Only PhoneA has enable_watch=True
                self.assertEqual(sent_barks, ["https://api.day.app/AbCdA"])

    def test_web_server_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = Config(
                qweather_api_host="example.qweatherapi.com",
                qweather_api_key="k",
                weather_location="",
                watch_lookahead_hours=3,
                alert_cooldown_minutes=180,
                quiet_hours=None,
                enable_minutely=True,
                state_file=tmp_path / "state.json",
                subscribers_file=tmp_path / "subscribers.json",
                web_access_code="secret99",
            )
            client = _FakeClient(
                daily=[{"fxDate": "2026-12-04", "textDay": "晴", "textNight": "晴", "tempMin": "1", "tempMax": "12"}]
            )
            html_file = PROJECT_ROOT / "web" / "index.html"
            httpd = create_server(cfg, html_path=html_file, client=client, host="127.0.0.1", port=0)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"

            try:
                # 1. Index HTML & healthz
                with urllib.request.urlopen(f"{base}/") as resp:
                    self.assertEqual(resp.status, 200)
                    html = resp.read().decode("utf-8")
                    self.assertIn("navigator.geolocation", html)

                # 2. Unauthorized API request returns 401
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"{base}/api/geo?q=%E5%8C%97%E4%BA%AC")
                self.assertEqual(ctx.exception.code, 401)

                headers = {"X-Access-Code": "secret99", "Content-Type": "application/json"}

                # 3. Reverse geocode
                req = urllib.request.Request(f"{base}/api/geo?lat=39.91&lon=116.41", headers=headers)
                with urllib.request.urlopen(req) as resp:
                    geo_data = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(geo_data["ok"])
                    self.assertEqual(geo_data["locations"][0]["location_id"], "101011600")

                # 4. Save subscriber
                save_req = urllib.request.Request(
                    f"{base}/api/subscriber",
                    method="POST",
                    headers=headers,
                    data=json.dumps(
                        {
                            "bark_url": "MyBarkKey123",
                            "label": "主手机",
                            "lat": "39.91",
                            "lon": "116.41",
                            "location_id": "101011600",
                            "location_name": "北京 · 东城",
                            "enable_daily": True,
                            "enable_watch": True,
                            "watch_interval_minutes": 15,
                            "quiet_hours": "23:30-05:50",
                        }
                    ).encode("utf-8"),
                )
                with urllib.request.urlopen(save_req) as resp:
                    saved = json.loads(resp.read().decode("utf-8"))
                    sub_id = saved["subscriber"]["id"]
                    self.assertEqual(saved["subscriber"]["bark_url"], "https://api.day.app/MyBarkKey123")
                    self.assertEqual(saved["subscriber"]["watch_interval_minutes"], 15)

                # Invalid interval returns 400
                bad_req = urllib.request.Request(
                    f"{base}/api/subscriber",
                    method="POST",
                    headers=headers,
                    data=json.dumps(
                        {
                            "bark_url": "MyBarkKey123",
                            "lat": "39.91",
                            "lon": "116.41",
                            "watch_interval_minutes": 3,
                        }
                    ).encode("utf-8"),
                )
                with self.assertRaises(urllib.error.HTTPError) as bad_ctx:
                    urllib.request.urlopen(bad_req)
                self.assertEqual(bad_ctx.exception.code, 400)

                # 5. Update location via iPhone Shortcuts endpoint
                loc_req = urllib.request.Request(
                    f"{base}/api/location",
                    method="POST",
                    headers=headers,
                    data=json.dumps({"bark_url": "MyBarkKey123", "lat": 31.2304, "lon": 121.4737}).encode("utf-8"),
                )
                with urllib.request.urlopen(loc_req) as resp:
                    updated = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(updated["subscriber"]["id"], sub_id)
                    self.assertEqual(updated["subscriber"]["lat"], "31.23040")

                # 6. Test push endpoint
                with patch("monitor.send_notifications", return_value=[DeliveryResult("Bark", True)]):
                    test_req = urllib.request.Request(
                        f"{base}/api/test",
                        method="POST",
                        headers=headers,
                        data=json.dumps({"bark_url": "MyBarkKey123", "lat": "31.23040", "lon": "121.47370"}).encode("utf-8"),
                    )
                    with urllib.request.urlopen(test_req) as resp:
                        test_res = json.loads(resp.read().decode("utf-8"))
                        self.assertTrue(test_res["ok"])
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_watch_interval_throttling_and_jitter_tolerance(self) -> None:
        self.assertEqual(normalize_watch_interval(None), 5)
        self.assertEqual(normalize_watch_interval("30"), 30)
        with self.assertRaises(ValueError):
            normalize_watch_interval("7")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            subs_path = tmp_path / "subscribers.json"
            store = SubscriberStore(subs_path)
            store.upsert(
                sub_id=None,
                label="Phone15",
                bark_url="Key15",
                location_id="101011600",
                location_name="北京",
                lat="39.91",
                lon="116.41",
                enable_daily=True,
                enable_watch=True,
                watch_interval_minutes=15,
                quiet_hours="",
            )
            cfg = Config(
                qweather_api_host="example.qweatherapi.com",
                qweather_api_key="k",
                weather_location="",
                watch_lookahead_hours=3,
                alert_cooldown_minutes=180,
                quiet_hours=None,
                enable_minutely=True,
                state_file=tmp_path / "state.json",
                subscribers_file=subs_path,
            )

            hourly_calls = 0

            class _CountingClient(_FakeClient):
                def get_hourly_24h(self, location: LocationInfo) -> List[Dict[str, Any]]:
                    nonlocal hourly_calls
                    hourly_calls += 1
                    return super().get_hourly_24h(location)

            client = _CountingClient(
                hourly=[{"fxTime": "2026-12-04T15:00+08:00", "text": "多云"}]
            )
            t0 = datetime(2026, 12, 4, 14, 0, 0)
            with patch("monitor.send_notifications", return_value=[]):
                run_watch(cfg, client=client, now_dt=t0)
                self.assertEqual(hourly_calls, 1)

                # +5m and +10m are skipped without calling QWeather
                run_watch(cfg, client=client, now_dt=t0 + timedelta(minutes=5))
                run_watch(cfg, client=client, now_dt=t0 + timedelta(minutes=10))
                self.assertEqual(hourly_calls, 1)

                # +14m40s runs thanks to 30s cron jitter tolerance
                run_watch(cfg, client=client, now_dt=t0 + timedelta(minutes=14, seconds=40))
                self.assertEqual(hourly_calls, 2)


class AuthAndDatabaseTests(unittest.TestCase):
    def test_password_hash_and_session_token(self) -> None:
        pwd_hash = hash_password("mysecret99")
        self.assertTrue(verify_password("mysecret99", pwd_hash))
        self.assertFalse(verify_password("wrongpass", pwd_hash))

        now = int(time.time())
        token = create_session_token("user123", "secret-key", max_age_seconds=60, now_ts=now)
        self.assertEqual(verify_session_token(token, "secret-key", now_ts=now + 10), "user123")
        self.assertIsNone(verify_session_token(token, "wrong-key", now_ts=now + 10))
        self.assertIsNone(verify_session_token(token, "secret-key", now_ts=now + 61))

    def test_sqlite_user_and_legacy_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            subs_json = tmp_path / "subscribers.json"
            SubscriberStore(subs_json).upsert(
                sub_id="legacy1",
                label="OldPhone",
                bark_url="LegacyKey",
                location_id="101010100",
                location_name="北京",
                lat="39.9",
                lon="116.4",
                enable_daily=True,
                enable_watch=True,
                quiet_hours="",
            )
            db = Database(tmp_path / "weather.db", legacy_subscribers_file=subs_json)
            migrated = db.list_subscribers()
            self.assertEqual(len(migrated), 1)
            self.assertEqual(migrated[0].id, "legacy1")

            user = db.create_user("Alice", "pass1234")
            with self.assertRaises(ValueError):
                db.create_user("alice", "pass1234")
            self.assertEqual(db.authenticate_user("ALICE", "pass1234"), user)
            self.assertIsNone(db.authenticate_user("alice", "bad"))

    def test_web_auth_cookie_and_shortcuts_token_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = Config(
                qweather_api_host="example.qweatherapi.com",
                qweather_api_key="k",
                weather_location="",
                watch_lookahead_hours=3,
                alert_cooldown_minutes=180,
                quiet_hours=None,
                enable_minutely=True,
                state_file=tmp_path / "state.json",
                subscribers_file=tmp_path / "subscribers.json",
                db_file=tmp_path / "weather.db",
                web_access_code="invite88",
            )
            client = _FakeClient(
                daily=[{"fxDate": "2026-12-04", "textDay": "晴", "textNight": "晴", "tempMin": "1", "tempMax": "12"}]
            )
            httpd = create_server(
                cfg,
                html_path=PROJECT_ROOT / "web" / "index.html",
                client=client,
                host="127.0.0.1",
                port=0,
            )
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"

            jar = http.cookiejar.CookieJar()
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

            def req_json(path: str, *, method: str = "GET", body: Dict[str, Any] | None = None) -> Dict[str, Any]:
                data = json.dumps(body).encode("utf-8") if body is not None else None
                req = urllib.request.Request(
                    f"{base}{path}",
                    method=method,
                    data=data,
                    headers={"Content-Type": "application/json"},
                )
                with opener.open(req) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            try:
                # Register with wrong invite code fails with 401
                with self.assertRaises(urllib.error.HTTPError) as bad_inv:
                    req_json(
                        "/api/auth/register",
                        method="POST",
                        body={"username": "bob", "password": "password1", "invite_code": "wrong"},
                    )
                self.assertEqual(bad_inv.exception.code, 401)

                # Register succeeds & sets session cookie
                reg = req_json(
                    "/api/auth/register",
                    method="POST",
                    body={"username": "bob", "password": "password1", "invite_code": "invite88"},
                )
                self.assertTrue(reg["ok"])
                api_token = reg["user"]["api_token"]

                # Save settings while logged in
                saved = req_json(
                    "/api/subscriber",
                    method="POST",
                    body={
                        "bark_url": "BobBarkKey",
                        "label": "BobPhone",
                        "lat": "39.91",
                        "lon": "116.41",
                        "location_id": "101011600",
                        "location_name": "北京 · 东城",
                        "watch_interval_minutes": 10,
                    },
                )
                self.assertEqual(saved["subscriber"]["watch_interval_minutes"], 10)

                # Logout clears session cookie
                req_json("/api/auth/logout", method="POST", body={})
                with self.assertRaises(urllib.error.HTTPError) as unauth:
                    req_json("/api/subscriber")
                self.assertEqual(unauth.exception.code, 401)

                # Login restores user + saved subscriber automatically
                logged = req_json(
                    "/api/auth/login",
                    method="POST",
                    body={"username": "bob", "password": "password1"},
                )
                self.assertEqual(logged["subscriber"]["bark_url"], "https://api.day.app/BobBarkKey")
                self.assertEqual(logged["subscriber"]["watch_interval_minutes"], 10)

                # Shortcuts update using personal api_token without cookies
                raw_req = urllib.request.Request(
                    f"{base}/api/location?token={api_token}",
                    method="POST",
                    data=json.dumps({"lat": 31.2304, "lon": 121.4737}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(raw_req) as resp:
                    loc_res = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(loc_res["subscriber"]["lat"], "31.23040")

                # Rotate token invalidates old token
                rotated = req_json("/api/auth/rotate-token", method="POST", body={})
                self.assertNotEqual(rotated["user"]["api_token"], api_token)
                with self.assertRaises(urllib.error.HTTPError) as old_tok:
                    urllib.request.urlopen(raw_req)
                self.assertEqual(old_tok.exception.code, 401)
            finally:
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
