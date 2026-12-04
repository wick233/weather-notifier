"""Multi-channel notification dispatchers using Python standard library only."""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Tuple

from config import Config
from http_client import HttpError, request_json


@dataclass(frozen=True)
class DeliveryResult:
    """Outcome for a single notification channel."""

    channel: str
    ok: bool
    detail: str = ""


def _hmac_sha256_b64(secret: bytes, message: bytes) -> str:
    digest = hmac.new(secret, message, digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def _send_bark(config: Config, title: str, content: str, is_urgent: bool) -> None:
    payload: Dict[str, Any] = {
        "title": title,
        "body": content,
        "group": "天气提醒",
    }
    if is_urgent:
        payload["level"] = "timeSensitive"
    resp = request_json("POST", config.bark_url.rstrip("/"), json_body=payload)
    if isinstance(resp, dict) and resp.get("code") not in (None, 200):
        raise RuntimeError(f"Bark error: {resp}")


def _send_wecom(config: Config, title: str, content: str, is_urgent: bool) -> None:
    del is_urgent
    payload = {
        "msgtype": "markdown",
        "markdown": {"content": f"### {title}\n{content}"},
    }
    resp = request_json("POST", config.wecom_webhook, json_body=payload)
    if isinstance(resp, dict) and resp.get("errcode", 0) != 0:
        raise RuntimeError(f"WeCom error: {resp}")


def _send_feishu(config: Config, title: str, content: str, is_urgent: bool) -> None:
    del is_urgent
    payload: Dict[str, Any] = {
        "msg_type": "text",
        "content": {"text": f"{title}\n\n{content}"},
    }
    if config.feishu_secret:
        ts = str(int(time.time()))
        sign = _hmac_sha256_b64(f"{ts}\n{config.feishu_secret}".encode("utf-8"), b"")
        payload["timestamp"] = ts
        payload["sign"] = sign

    resp = request_json("POST", config.feishu_webhook, json_body=payload)
    if isinstance(resp, dict) and resp.get("code", 0) != 0 and resp.get("StatusCode", 0) != 0:
        raise RuntimeError(f"Feishu error: {resp}")


def _send_dingtalk(config: Config, title: str, content: str, is_urgent: bool) -> None:
    del is_urgent
    url = config.dingtalk_webhook
    if config.dingtalk_secret:
        ts = str(int(time.time() * 1000))
        sign = _hmac_sha256_b64(
            config.dingtalk_secret.encode("utf-8"),
            f"{ts}\n{config.dingtalk_secret}".encode("utf-8"),
        )
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}timestamp={ts}&sign={urllib.parse.quote_plus(sign)}"

    payload = {
        "msgtype": "markdown",
        "markdown": {"title": title, "text": f"### {title}\n\n{content}"},
    }
    resp = request_json("POST", url, json_body=payload)
    if isinstance(resp, dict) and resp.get("errcode", 0) != 0:
        raise RuntimeError(f"DingTalk error: {resp}")


def _send_serverchan(config: Config, title: str, content: str, is_urgent: bool) -> None:
    del is_urgent
    url = f"https://sctapi.ftqq.com/{config.serverchan_key}.send"
    resp = request_json("POST", url, json_body={"title": title, "desp": content})
    if isinstance(resp, dict) and resp.get("code", 0) != 0:
        raise RuntimeError(f"ServerChan error: {resp}")


def _send_pushplus(config: Config, title: str, content: str, is_urgent: bool) -> None:
    del is_urgent
    payload = {
        "token": config.pushplus_token,
        "title": title,
        "content": content,
        "template": "markdown",
    }
    resp = request_json("POST", "https://www.pushplus.plus/send", json_body=payload)
    if isinstance(resp, dict) and resp.get("code") not in (None, 200):
        raise RuntimeError(f"PushPlus error: {resp}")


def _send_telegram(config: Config, title: str, content: str, is_urgent: bool) -> None:
    del is_urgent
    url = f"https://api.telegram.org/bot{config.telegram_bot_token}/sendMessage"
    payload = {
        "chat_id": config.telegram_chat_id,
        "text": f"{title}\n\n{content}",
    }
    resp = request_json("POST", url, json_body=payload)
    if isinstance(resp, dict) and not resp.get("ok", False):
        raise RuntimeError(f"Telegram error: {resp}")


_ChannelSpec = Tuple[str, Callable[[Config], bool], Callable[[Config, str, str, bool], None]]

_CHANNELS: Tuple[_ChannelSpec, ...] = (
    ("Bark", lambda c: bool(c.bark_url), _send_bark),
    ("企业微信", lambda c: bool(c.wecom_webhook), _send_wecom),
    ("飞书", lambda c: bool(c.feishu_webhook), _send_feishu),
    ("钉钉", lambda c: bool(c.dingtalk_webhook), _send_dingtalk),
    ("Server酱", lambda c: bool(c.serverchan_key), _send_serverchan),
    ("PushPlus", lambda c: bool(c.pushplus_token), _send_pushplus),
    ("Telegram", lambda c: bool(c.telegram_bot_token and c.telegram_chat_id), _send_telegram),
)


def send_notifications(
    config: Config, title: str, content: str, *, is_urgent: bool = False
) -> List[DeliveryResult]:
    """Send a message to every configured notification channel."""
    results: List[DeliveryResult] = []
    for name, is_enabled, sender in _CHANNELS:
        if not is_enabled(config):
            continue
        try:
            sender(config, title, content, is_urgent)
            results.append(DeliveryResult(channel=name, ok=True))
        except (HttpError, RuntimeError, OSError) as exc:
            results.append(DeliveryResult(channel=name, ok=False, detail=str(exc)))
    return results
