"""Daily 3-day weather report and sudden weather change monitor."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from config import Config, parse_quiet_hours
from db import Database
from http_client import HttpError
from notifier import DeliveryResult, send_notifications
from qweather import LocationInfo, QWeatherClient, QWeatherError
from storage import read_json_safe, write_json_atomic

logger = logging.getLogger("weather_notifier")

# Ordered from highest severity / specificity to lowest so composite terms like
# "雨夹雪" or "雷阵雨伴有冰雹" are not shadowed by generic "雨" or "雪".
_HAZARD_RULES: Tuple[Tuple[int, str, Tuple[str, ...]], ...] = (
    (4, "冰雹", ("冰雹",)),
    (4, "冻雨", ("冻雨",)),
    (4, "沙尘暴", ("强沙尘暴", "沙尘暴", "扬沙")),
    (4, "暴雪", ("特大暴雪", "大暴雪", "暴雪")),
    (4, "暴雨", ("特大暴雨", "大暴雨", "暴雨")),
    (4, "强雷暴", ("雷暴", "强对流")),
    (3, "雨夹雪", ("雨夹雪", "阵雨夹雪", "雨雪")),
    (3, "下雪", ("大雪", "中雪", "小雪", "阵雪", "雪")),
    (2, "雷阵雨/大雨", ("雷阵雨", "大雨", "中雨")),
    (1, "下雨", ("小雨", "阵雨", "毛毛雨", "细雨", "雨")),
)

_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_DAY_LABELS = ("今天", "明天", "后天")


@dataclass(frozen=True)
class HazardEvent:
    """Detected upcoming weather hazard."""

    level: int
    category: str
    weather_text: str
    start_time: str
    source: str
    detail: str


def classify_weather_text(text: str) -> Optional[Tuple[int, str]]:
    """Classify weather phenomenon text into (severity_level, category_label)."""
    if not text:
        return None
    for level, category, keywords in _HAZARD_RULES:
        if any(kw in text for kw in keywords):
            return level, category
    return None


def is_in_quiet_hours(
    quiet_hours: Optional[Tuple[int, int]], now_dt: Optional[datetime] = None
) -> bool:
    """Return True if now_dt falls within quiet_hours (start_minute, end_minute)."""
    if quiet_hours is None:
        return False
    dt = now_dt or datetime.now()
    current_minute = dt.hour * 60 + dt.minute
    start_min, end_min = quiet_hours
    if start_min == end_min:
        return False
    if start_min < end_min:
        return start_min <= current_minute < end_min
    return current_minute >= start_min or current_minute < end_min


def load_state(state_file: Path) -> Dict[str, Any]:
    """Load persisted state JSON or return an empty state structure."""
    data = read_json_safe(state_file, {})
    return data if isinstance(data, dict) else {}


def save_state(state_file: Path, state: Dict[str, Any]) -> None:
    """Persist state JSON atomically."""
    write_json_atomic(state_file, state)


def _format_day_header(fx_date: str, index: int) -> str:
    label = _DAY_LABELS[index] if index < len(_DAY_LABELS) else fx_date
    try:
        dt = datetime.strptime(fx_date, "%Y-%m-%d")
        weekday = _WEEKDAYS[dt.weekday()]
        return f"{label} ({dt.strftime('%m-%d')} {weekday})"
    except ValueError:
        return f"{label} ({fx_date})"


def _format_hhmm(iso_time: str) -> str:
    if "T" in iso_time:
        time_part = iso_time.split("T", 1)[1]
        return time_part[:5]
    return iso_time


def _safe_float(val: Any) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return 0.0


def build_daily_report(
    location: LocationInfo,
    daily: List[Dict[str, Any]],
    alerts: List[Dict[str, Any]],
) -> Tuple[str, str]:
    """Format the 3-day morning forecast title and body."""
    title = f"🌤 {location.display_name} 未来三天天气预报"
    lines: List[str] = []

    hazard_days: List[str] = []
    for idx, day in enumerate(daily[:3]):
        header = _format_day_header(str(day.get("fxDate", "")), idx)
        text_day = str(day.get("textDay", "-"))
        text_night = str(day.get("textNight", "-"))
        weather_desc = text_day if text_day == text_night else f"{text_day}转{text_night}"

        temp_min = day.get("tempMin", "?")
        temp_max = day.get("tempMax", "?")
        wind_dir = day.get("windDirDay", "")
        wind_scale = day.get("windScaleDay", "")
        humidity = day.get("humidity", "")
        precip = _safe_float(day.get("precip"))

        day_hazard = classify_weather_text(text_day) or classify_weather_text(text_night)
        if day_hazard:
            hazard_days.append(f"{_DAY_LABELS[idx] if idx < 3 else day.get('fxDate')}{day_hazard[1]}")

        extra_parts = [f"{wind_dir}{wind_scale}级".strip()]
        if humidity != "":
            extra_parts.append(f"湿度{humidity}%")
        if precip > 0:
            extra_parts.append(f"降水{precip:.1f}mm")

        lines.append(f"• {header}：{weather_desc}，{temp_min}℃ ~ {temp_max}℃")
        lines.append(f"  {' · '.join(p for p in extra_parts if p)}")

    if hazard_days:
        lines.append("")
        lines.append(f"☂️ 提醒：{'、'.join(hazard_days)}，请注意携带雨具及出行安全。")

    if alerts:
        lines.append("")
        lines.append(f"⚠️ 当前生效预警（{len(alerts)}条）：")
        for alert in alerts[:3]:
            headline = alert.get("headline") or alert.get("description") or "气象预警"
            lines.append(f"- {headline}")

    return title, "\n".join(lines)


def _fetch_alerts_safe(client: QWeatherClient, location: LocationInfo) -> List[Dict[str, Any]]:
    try:
        return client.get_alerts(location)
    except (HttpError, QWeatherError) as exc:
        logger.warning("Failed to fetch weather alerts (continuing): %s", exc)
        return []


def _fetch_minutely_safe(
    client: QWeatherClient, location: LocationInfo, enabled: bool
) -> Optional[Dict[str, Any]]:
    if not enabled:
        return None
    try:
        return client.get_minutely_5m(location)
    except (HttpError, QWeatherError) as exc:
        logger.warning("Failed to fetch minutely forecast (continuing): %s", exc)
        return None


def detect_upcoming_hazard(
    hourly: List[Dict[str, Any]],
    minutely_data: Optional[Dict[str, Any]],
    lookahead_hours: int,
) -> Optional[HazardEvent]:
    """Inspect minutely and hourly forecasts to find the most severe upcoming hazard."""
    best_event: Optional[HazardEvent] = None

    for item in hourly[:lookahead_hours]:
        text = str(item.get("text", ""))
        precip = _safe_float(item.get("precip"))
        classified = classify_weather_text(text)
        if classified is None and precip > 0:
            classified = (1, "降水")
        if classified is None:
            continue

        level, category = classified
        fx_time = _format_hhmm(str(item.get("fxTime", "")))
        pop = item.get("pop", "")
        temp = item.get("temp", "")
        detail_parts = [f"预计 {fx_time} 起出现 {text}"]
        if temp != "":
            detail_parts.append(f"气温 {temp}℃")
        if pop != "":
            detail_parts.append(f"降水概率 {pop}%")
        if precip > 0:
            detail_parts.append(f"预计降水量 {precip:.1f}mm")

        candidate = HazardEvent(
            level=level,
            category=category,
            weather_text=text,
            start_time=fx_time,
            source="hourly",
            detail="，".join(detail_parts),
        )
        if best_event is None or candidate.level > best_event.level:
            best_event = candidate

    if minutely_data:
        summary = str(minutely_data.get("summary", "")).strip()
        minutely_list = minutely_data.get("minutely") or []
        first_precip = next(
            (m for m in minutely_list if _safe_float(m.get("precip")) > 0),
            None,
        )
        if first_precip is not None:
            m_type = str(first_precip.get("type", "rain")).lower()
            is_snow = m_type == "snow"
            category = "下雪" if is_snow else "下雨"
            level = 3 if is_snow else 1
            start_hhmm = _format_hhmm(str(first_precip.get("fxTime", "")))
            detail = summary or f"预计 {start_hhmm} 前后开始{category}"

            if best_event is None or level > best_event.level:
                best_event = HazardEvent(
                    level=level,
                    category=category,
                    weather_text=category,
                    start_time=start_hhmm,
                    source="minutely",
                    detail=detail,
                )
            elif best_event.source == "hourly" and summary and "无降水" not in summary:
                best_event = HazardEvent(
                    level=best_event.level,
                    category=best_event.category,
                    weather_text=best_event.weather_text,
                    start_time=start_hhmm or best_event.start_time,
                    source="minutely+hourly",
                    detail=f"{summary}；{best_event.detail}",
                )

    return best_event


def _deliver_or_log(
    config: Config, title: str, body: str, *, is_urgent: bool
) -> List[DeliveryResult]:
    if not config.has_any_notifier():
        logger.warning("No notification channel configured; printing message locally.")
        print(f"\n=== {title} ===\n{body}\n")
        return []

    results = send_notifications(config, title, body, is_urgent=is_urgent)
    for res in results:
        if res.ok:
            logger.info("Sent notification via %s", res.channel)
        else:
            logger.error("Failed notification via %s: %s", res.channel, res.detail)
    return results


@dataclass
class _NotificationTarget:
    """Resolved delivery target paired with its own deduplication state bucket."""

    name: str
    state_key: str
    config: Config
    location: LocationInfo
    enable_daily: bool
    enable_watch: bool
    watch_interval_minutes: int
    state_bucket: Dict[str, Any]


def _open_db(config: Config) -> Database:
    assert config.db_file is not None
    return Database(
        config.db_file,
        legacy_subscribers_file=config.subscribers_file,
        legacy_state_file=config.state_file,
    )


def _subscriber_config(base: Config, bark_url: str, quiet_hours_str: str) -> Config:
    try:
        quiet = parse_quiet_hours(quiet_hours_str)
    except ValueError:
        quiet = base.quiet_hours
    return replace(
        base,
        bark_url=bark_url,
        wecom_webhook="",
        feishu_webhook="",
        feishu_secret="",
        dingtalk_webhook="",
        dingtalk_secret="",
        serverchan_key="",
        pushplus_token="",
        telegram_bot_token="",
        telegram_chat_id="",
        quiet_hours=quiet,
    )


def _collect_targets(
    config: Config, api: QWeatherClient, db: Database
) -> List[_NotificationTarget]:
    targets: List[_NotificationTarget] = []
    sub_barks = set()

    for sub in db.list_subscribers():
        if not sub.bark_url or not (sub.lat and sub.lon):
            continue
        sub_barks.add(sub.bark_url.rstrip("/"))
        bucket = db.get_watch_bucket(sub.id)
        loc = LocationInfo(
            name=sub.location_name or f"{sub.lon},{sub.lat}",
            adm2="",
            adm1="",
            location_id=sub.location_id,
            lat=sub.lat,
            lon=sub.lon,
        )
        targets.append(
            _NotificationTarget(
                name=f"subscriber:{sub.id}",
                state_key=sub.id,
                config=_subscriber_config(config, sub.bark_url, sub.quiet_hours),
                location=loc,
                enable_daily=sub.enable_daily,
                enable_watch=sub.enable_watch,
                watch_interval_minutes=sub.watch_interval_minutes,
                state_bucket=bucket,
            )
        )

    env_bark_only = (
        config.bark_url
        and not any(
            [
                config.wecom_webhook,
                config.feishu_webhook,
                config.dingtalk_webhook,
                config.serverchan_key,
                config.pushplus_token,
                config.telegram_bot_token and config.telegram_chat_id,
            ]
        )
    )
    skip_env_dup = env_bark_only and config.bark_url.rstrip("/") in sub_barks

    if config.weather_location and (config.has_any_notifier() or not targets) and not skip_env_dup:
        geo_state: Dict[str, Any] = {"location_cache": {}}
        cached_loc = db.get_geo_cache(config.weather_location)
        if cached_loc:
            geo_state["location_cache"][config.weather_location] = cached_loc
        env_location = api.resolve_location(config.weather_location, geo_state)
        if not cached_loc and config.weather_location in geo_state["location_cache"]:
            db.set_geo_cache(
                config.weather_location, geo_state["location_cache"][config.weather_location]
            )
        targets.insert(
            0,
            _NotificationTarget(
                name="env",
                state_key="__env__",
                config=config,
                location=env_location,
                enable_daily=True,
                enable_watch=True,
                watch_interval_minutes=0,
                state_bucket=db.get_watch_bucket("__env__"),
            ),
        )

    return targets


def _cached_weather_fetch(
    cache: Dict[Tuple[str, str], Any],
    kind: str,
    location: LocationInfo,
    fetcher: Any,
) -> Any:
    cache_key = (kind, f"{location.query_id}|{location.lat},{location.lon}")
    if cache_key not in cache:
        cache[cache_key] = fetcher()
    return cache[cache_key]


def run_daily(config: Config, client: Optional[QWeatherClient] = None) -> List[DeliveryResult]:
    """Run the daily 06:00 3-day weather forecast push for all configured targets."""
    api = client or QWeatherClient(config.qweather_api_host, config.qweather_api_key)
    db = _open_db(config)
    targets = _collect_targets(config, api, db)
    if not targets:
        raise ValueError("未配置监控城市或 Web 订阅用户，请先在设置页保存定位或配置 WEATHER_LOCATION。")

    weather_cache: Dict[Tuple[str, str], Any] = {}
    all_results: List[DeliveryResult] = []
    for target in targets:
        if not target.enable_daily:
            continue
        daily = _cached_weather_fetch(
            weather_cache, "daily", target.location, lambda loc=target.location: api.get_daily_3d(loc)
        )
        alerts = _cached_weather_fetch(
            weather_cache, "alerts", target.location, lambda loc=target.location: _fetch_alerts_safe(api, loc)
        )
        title, body = build_daily_report(target.location, daily, alerts)
        all_results.extend(_deliver_or_log(target.config, title, body, is_urgent=False))

    return all_results


def _format_alert_message(location: LocationInfo, alerts: List[Dict[str, Any]]) -> Tuple[str, str]:
    event_names = []
    for alert in alerts:
        ev = alert.get("eventType") or {}
        name = ev.get("name") if isinstance(ev, dict) else ""
        if name and name not in event_names:
            event_names.append(name)

    tag = "、".join(event_names) if event_names else "气象预警"
    title = f"🚨 {location.display_name} 发布{tag}预警"
    blocks: List[str] = []
    for alert in alerts:
        headline = str(alert.get("headline") or "气象灾害预警")
        desc = str(alert.get("description") or "").strip()
        instruction = str(alert.get("instruction") or "").strip()
        expire = _format_hhmm(str(alert.get("expireTime") or ""))

        lines = [f"【{headline}】"]
        if desc:
            lines.append(desc)
        if expire:
            lines.append(f"有效至：{expire}")
        if instruction:
            short_inst = instruction[:160] + ("..." if len(instruction) > 160 else "")
            lines.append(f"防御建议：{short_inst}")
        blocks.append("\n".join(lines))

    return title, "\n\n".join(blocks)


def _is_high_severity_alert(alert: Dict[str, Any]) -> bool:
    severity = str(alert.get("severity") or "").lower()
    if severity in {"severe", "extreme"}:
        return True
    ev = alert.get("eventType") or {}
    ev_name = str(ev.get("name") if isinstance(ev, dict) else "")
    headline = str(alert.get("headline") or "")
    return classify_weather_text(f"{ev_name} {headline}") is not None


def _run_watch_for_target(
    api: QWeatherClient,
    target: _NotificationTarget,
    now_dt: datetime,
    weather_cache: Dict[Tuple[str, str], Any],
) -> List[DeliveryResult]:
    cfg = target.config
    location = target.location
    bucket = target.state_bucket

    now_ts = now_dt.timestamp()
    quiet = is_in_quiet_hours(cfg.quiet_hours, now_dt)
    results: List[DeliveryResult] = []

    alerts = _cached_weather_fetch(
        weather_cache, "alerts", location, lambda: _fetch_alerts_safe(api, location)
    )
    seen_list = list(bucket.get("seen_alert_ids") or [])
    seen_set = set(seen_list)

    new_alerts: List[Dict[str, Any]] = []
    for alert in alerts:
        alert_id = str(alert.get("id") or "")
        if not alert_id or alert_id in seen_set:
            continue
        if quiet and not _is_high_severity_alert(alert):
            logger.info("Deferring non-critical alert %s during quiet hours", alert_id)
            continue
        new_alerts.append(alert)

    if new_alerts:
        title, body = _format_alert_message(location, new_alerts)
        results.extend(_deliver_or_log(cfg, title, body, is_urgent=True))
        for alert in new_alerts:
            aid = str(alert.get("id") or "")
            if aid and aid not in seen_set:
                seen_list.append(aid)
                seen_set.add(aid)
            msg_type = alert.get("messageType") or {}
            if isinstance(msg_type, dict):
                for old_id in msg_type.get("supersedes") or []:
                    old_str = str(old_id)
                    if old_str and old_str not in seen_set:
                        seen_list.append(old_str)
                        seen_set.add(old_str)
        bucket["seen_alert_ids"] = seen_list[-200:]

    hourly = _cached_weather_fetch(
        weather_cache, "hourly", location, lambda: api.get_hourly_24h(location)
    )
    minutely = _cached_weather_fetch(
        weather_cache, "minutely", location, lambda: _fetch_minutely_safe(api, location, cfg.enable_minutely)
    )
    hazard = detect_upcoming_hazard(hourly, minutely, cfg.watch_lookahead_hours)

    watch_state = bucket.setdefault("watch", {})
    prev_level = int(watch_state.get("active_level") or 0)
    prev_category = str(watch_state.get("active_category") or "")
    last_notified_at = float(watch_state.get("last_notified_at") or 0.0)
    cooldown_seconds = cfg.alert_cooldown_minutes * 60

    if hazard is None:
        watch_state["active_level"] = 0
        watch_state["active_category"] = ""
        logger.info("No upcoming rain/snow/hail hazard for %s (%s)", location.display_name, target.name)
    else:
        escalated = hazard.level > prev_level and prev_level > 0
        newly_started = prev_level == 0
        category_changed = hazard.category != prev_category
        cooldown_ready = (now_ts - last_notified_at) >= cooldown_seconds

        should_notify = escalated or ((newly_started or category_changed) and cooldown_ready)
        if should_notify and quiet and hazard.level < 4:
            logger.info(
                "Suppressing level-%s (%s) onset notification during quiet hours (%s)",
                hazard.level,
                hazard.category,
                target.name,
            )
            should_notify = False

        if should_notify:
            title = f"☔ {location.display_name} 天气突变提醒：{hazard.category}"
            body = (
                f"{hazard.detail}\n"
                f"当前监测窗口：未来 {cfg.watch_lookahead_hours} 小时\n"
                f"请及时关注天气变化并做好防护。"
            )
            results.extend(_deliver_or_log(cfg, title, body, is_urgent=True))
            watch_state["active_level"] = hazard.level
            watch_state["active_category"] = hazard.category
            watch_state["last_notified_at"] = now_ts
        elif not quiet or hazard.level >= 4:
            watch_state["active_level"] = hazard.level
            watch_state["active_category"] = hazard.category

    return results


def run_watch(
    config: Config,
    client: Optional[QWeatherClient] = None,
    *,
    now_dt: Optional[datetime] = None,
) -> List[DeliveryResult]:
    """Monitor sudden precipitation/snow/sleet/hail changes and new weather alerts."""
    api = client or QWeatherClient(config.qweather_api_host, config.qweather_api_key)
    db = _open_db(config)
    targets = _collect_targets(config, api, db)
    if not targets:
        raise ValueError("未配置监控城市或 Web 订阅用户，请先在设置页保存定位或配置 WEATHER_LOCATION。")

    now = now_dt or datetime.now()
    now_ts = now.timestamp()
    weather_cache: Dict[Tuple[str, str], Any] = {}
    results: List[DeliveryResult] = []
    for target in targets:
        if not target.enable_watch:
            continue
        watch_state = target.state_bucket.setdefault("watch", {})
        if target.watch_interval_minutes > 0:
            last_checked_at = float(watch_state.get("last_checked_at") or 0.0)
            # Allow 30s cron jitter tolerance so exact 5-minute ticks never skip.
            min_gap = max(0, target.watch_interval_minutes * 60 - 30)
            if last_checked_at > 0 and (now_ts - last_checked_at) < min_gap:
                logger.info(
                    "Skipping watch check for %s (interval=%dm)",
                    target.name,
                    target.watch_interval_minutes,
                )
                continue
        results.extend(_run_watch_for_target(api, target, now, weather_cache))
        watch_state["last_checked_at"] = now_ts
        db.save_watch_bucket(target.state_key, target.state_bucket)

    return results


def send_test_for_location(
    config: Config,
    location: LocationInfo,
    *,
    bark_url: str = "",
    client: Optional[QWeatherClient] = None,
) -> List[DeliveryResult]:
    """Fetch live 3-day weather and send a test notification for a specific location."""
    api = client or QWeatherClient(config.qweather_api_host, config.qweather_api_key)
    daily = api.get_daily_3d(location)
    alerts = _fetch_alerts_safe(api, location)

    _, forecast_body = build_daily_report(location, daily, alerts)
    title = f"✅ 天气通知测试成功（{location.display_name}）"
    body = (
        f"和风天气接口连通正常，位置 {location.display_name} "
        f"({location.lon}, {location.lat})。\n\n{forecast_body}"
    )
    target_cfg = _subscriber_config(config, bark_url, "") if bark_url else config
    return _deliver_or_log(target_cfg, title, body, is_urgent=False)


def run_test(config: Config, client: Optional[QWeatherClient] = None) -> List[DeliveryResult]:
    """Verify QWeather connectivity and send a live test notification."""
    api = client or QWeatherClient(config.qweather_api_host, config.qweather_api_key)
    db = _open_db(config)
    targets = _collect_targets(config, api, db)
    if not targets:
        raise ValueError("未配置监控城市或 Web 订阅用户，请先在设置页保存定位或配置 WEATHER_LOCATION。")

    results: List[DeliveryResult] = []
    for target in targets:
        results.extend(send_test_for_location(target.config, target.location, client=api))
    return results
