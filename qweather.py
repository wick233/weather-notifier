"""QWeather (和风天气) API client supporting custom API Host and v7 / weatheralert v1 endpoints."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional

from http_client import HttpError, request_json

_COORD_PATTERN = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$")


class QWeatherError(RuntimeError):
    """Raised when QWeather returns a non-success response."""


@dataclass(frozen=True)
class LocationInfo:
    """Resolved QWeather location metadata."""

    name: str
    adm2: str
    adm1: str
    location_id: str
    lat: str
    lon: str

    @property
    def display_name(self) -> str:
        """Human-friendly city label without redundant province/city repetition."""
        if self.adm2 and self.adm2 != self.name:
            return f"{self.adm2} · {self.name}"
        if self.adm1 and self.adm1 != self.name:
            return f"{self.adm1} · {self.name}"
        return self.name or f"{self.lon},{self.lat}"

    @property
    def query_id(self) -> str:
        """Best location parameter for v7 weather endpoints."""
        return self.location_id or f"{self.lon},{self.lat}"

    def to_dict(self) -> Dict[str, str]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "LocationInfo":
        return cls(
            name=str(raw.get("name", "")),
            adm2=str(raw.get("adm2", "")),
            adm1=str(raw.get("adm1", "")),
            location_id=str(raw.get("location_id", "")),
            lat=str(raw.get("lat", "")),
            lon=str(raw.get("lon", "")),
        )


class QWeatherClient:
    """Client for QWeather custom API Host with X-QW-Api-Key authentication."""

    def __init__(self, api_host: str, api_key: str, timeout: int = 15) -> None:
        self.base_url = f"https://{api_host}"
        self.headers = {"X-QW-Api-Key": api_key}
        self.timeout = timeout

    def _get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        data = request_json("GET", url, headers=self.headers, params=params, timeout=self.timeout)
        if not isinstance(data, dict):
            raise QWeatherError(f"Unexpected non-object response from {path}")
        return data

    def _get_v7(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        data = self._get_json(path, params=params)
        code = str(data.get("code", ""))
        if code != "200":
            raise QWeatherError(f"QWeather {path} failed with code={code!r}: {data}")
        return data

    def search_cities(self, location_query: str, limit: int = 5) -> List[LocationInfo]:
        """Search matching cities/districts via GeoAPI v2."""
        params: Dict[str, Any] = {"location": location_query, "number": max(1, min(limit, 20))}
        coord_match = _COORD_PATTERN.match(location_query)
        if not coord_match:
            parts = [p.strip() for p in re.split(r"[,，]", location_query) if p.strip()]
            if len(parts) >= 2:
                params["location"] = parts[0]
                params["adm"] = parts[1]

        data = self._get_v7("/geo/v2/city/lookup", params=params)
        locations = data.get("location") or []
        if not locations:
            raise QWeatherError(f"No city found for query: {location_query!r}")
        return [
            LocationInfo(
                name=str(item.get("name", location_query)),
                adm2=str(item.get("adm2", "")),
                adm1=str(item.get("adm1", "")),
                location_id=str(item.get("id", "")),
                lat=str(item.get("lat", "")),
                lon=str(item.get("lon", "")),
            )
            for item in locations
        ]

    def lookup_city(self, location_query: str) -> LocationInfo:
        """Resolve a city name, 'district,city', LocationID, or 'lon,lat' via GeoAPI v2."""
        return self.search_cities(location_query, limit=1)[0]

    def resolve_location(self, location_query: str, state: Dict[str, Any]) -> LocationInfo:
        """Resolve location with persistent cache stored inside state['location_cache']."""
        cache = state.setdefault("location_cache", {})
        cached = cache.get(location_query)
        if isinstance(cached, dict) and cached.get("lat") and cached.get("lon"):
            return LocationInfo.from_dict(cached)

        coord_match = _COORD_PATTERN.match(location_query)
        try:
            info = self.lookup_city(location_query)
        except (HttpError, QWeatherError):
            if not coord_match:
                raise
            lon, lat = coord_match.group(1), coord_match.group(2)
            info = LocationInfo(
                name=f"{lon},{lat}",
                adm2="",
                adm1="",
                location_id="",
                lat=lat,
                lon=lon,
            )

        cache[location_query] = info.to_dict()
        return info

    def get_daily_3d(self, location: LocationInfo) -> List[Dict[str, Any]]:
        """Fetch 3-day daily weather forecast (/v7/weather/3d)."""
        data = self._get_v7("/v7/weather/3d", params={"location": location.query_id})
        return list(data.get("daily") or [])

    def get_hourly_24h(self, location: LocationInfo) -> List[Dict[str, Any]]:
        """Fetch 24-hour hourly forecast (/v7/weather/24h)."""
        data = self._get_v7("/v7/weather/24h", params={"location": location.query_id})
        return list(data.get("hourly") or [])

    def get_minutely_5m(self, location: LocationInfo) -> Dict[str, Any]:
        """Fetch 2-hour 5-minute precipitation forecast (/v7/minutely/5m)."""
        return self._get_v7(
            "/v7/minutely/5m",
            params={"location": f"{location.lon},{location.lat}"},
        )

    def get_alerts(self, location: LocationInfo) -> List[Dict[str, Any]]:
        """Fetch active official weather alerts (/weatheralert/v1/current/{lat}/{lon})."""
        path = f"/weatheralert/v1/current/{location.lat}/{location.lon}"
        data = self._get_json(path)
        return list(data.get("alerts") or [])
