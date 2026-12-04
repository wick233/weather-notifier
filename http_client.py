"""Minimal standard-library HTTP client with gzip support."""

from __future__ import annotations

import gzip
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional


class HttpError(RuntimeError):
    """Raised when an HTTP request fails or returns a non-2xx status."""

    def __init__(self, status: Optional[int], message: str) -> None:
        super().__init__(message)
        self.status = status


def _decode_body(raw: bytes, content_encoding: str) -> str:
    encoding_header = content_encoding.lower()
    if "gzip" in encoding_header or raw.startswith(b"\x1f\x8b"):
        raw = gzip.decompress(raw)
    return raw.decode("utf-8", errors="replace")


def request_json(
    method: str,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, Any]] = None,
    json_body: Optional[Dict[str, Any]] = None,
    timeout: int = 15,
) -> Any:
    """Send an HTTP request and parse the JSON response body."""
    target_url = url
    if params:
        query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        separator = "&" if "?" in target_url else "?"
        if query:
            target_url = f"{target_url}{separator}{query}"

    req_headers = {
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "User-Agent": "weather-notifier/1.0",
    }
    if headers:
        req_headers.update(headers)

    data: Optional[bytes] = None
    if json_body is not None:
        data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json; charset=utf-8")

    request = urllib.request.Request(
        target_url, data=data, headers=req_headers, method=method.upper()
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            raw = resp.read()
            text = _decode_body(raw, resp.headers.get("Content-Encoding", ""))
            return json.loads(text) if text.strip() else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read() if exc.fp else b""
        text = _decode_body(raw, exc.headers.get("Content-Encoding", "") if exc.headers else "")
        raise HttpError(exc.code, f"HTTP {exc.code} from {target_url}: {text[:300]}") from exc
    except urllib.error.URLError as exc:
        raise HttpError(None, f"Network error requesting {target_url}: {exc.reason}") from exc
    except json.JSONDecodeError as exc:
        raise HttpError(None, f"Invalid JSON from {target_url}: {exc}") from exc
