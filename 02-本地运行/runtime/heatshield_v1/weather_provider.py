"""Weather provider interfaces and the Batch 1B/Forecast adapters.

The frozen ERA5-Land table remains the reproducible reference provider. The
AMap adapter is an opt-in live observation provider: it reads a Web Service key
from the process environment, never from source or a report, and returns a
redacted source URL. EnvironmentService owns the provider hierarchy and keeps
the live/cache/fallback state explicit. Open-Meteo is a separate no-secret
hourly forecast provider and is never represented as an AMap observation.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from hashlib import sha256
import json
import os
from pathlib import Path
from time import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import numpy as np
import pandas as pd

from .common import CFG, paths

REQUIRED_FIELDS = ("air_temperature_c", "relative_humidity_pct",
                   "solar_radiation_wm2", "wind_speed_ms")
OPTIONAL_FIELDS = ("dewpoint_c", "wind_direction_deg", "precipitation_mm")
LIVE_KEY_ENV_NAMES = (
    "AMAP_WEATHER_API_KEY",
    "HEATSHIELD_WEATHER_API_KEY",
    # Existing geocoding integrations use this same AMap Web Service key type.
    "HEATSHIELD_GEOCODE_API_KEY",
)
FORECAST_FIELDS = (
    "temperature_c", "humidity_pct", "wind_speed_ms", "solar_radiation_wm2",
)
NOWCAST_FIELDS = (*FORECAST_FIELDS, "precipitation_mm", "weather_code")


def forecast_snapshot_id(raw: dict) -> str:
    """Identify provider inputs, independent of fetch time or cache delivery."""
    canonical = {
        "provider": raw.get("provider"),
        "location": raw.get("location"),
        "timezone": raw.get("timezone"),
        "issue_time": raw.get("forecast_issue_time_utc"),
        "rows": [{"timestamp_utc": row.get("timestamp_utc"),
                  "values": {field: row.get(field) for field in FORECAST_FIELDS},
                  "sources": row.get("field_provenance", {})}
                 for row in raw.get("forecast", [])],
    }
    return "forecast-" + sha256(json.dumps(
        canonical, sort_keys=True, separators=(",", ":"), allow_nan=False,
        default=str).encode()).hexdigest()[:20]

WMO_WEATHER_LABELS = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Depositing rime fog", 51: "Light drizzle",
    53: "Drizzle", 55: "Dense drizzle", 56: "Freezing drizzle",
    57: "Dense freezing drizzle", 61: "Slight rain", 63: "Rain",
    65: "Heavy rain", 66: "Freezing rain", 67: "Heavy freezing rain",
    71: "Slight snow", 73: "Snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Slight rain showers", 81: "Rain showers", 82: "Violent rain showers",
    85: "Snow showers", 86: "Heavy snow showers", 95: "Thunderstorm",
    96: "Thunderstorm with hail", 99: "Thunderstorm with heavy hail",
}


class WeatherProviderError(RuntimeError):
    """A provider failed without exposing credentials or a full request URL."""


def _float_or_none(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if np.isfinite(number) else None


def _utc_now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC")


def _parse_amap_report_time(value) -> pd.Timestamp | None:
    if not value:
        return None
    try:
        ts = pd.Timestamp(value)
    except (TypeError, ValueError):
        return None
    # AMap reports local China time without an offset.
    if ts.tzinfo is None:
        ts = ts.tz_localize("Asia/Shanghai")
    return ts.tz_convert("UTC")


def _first_secret(env_names: tuple[str, ...]) -> tuple[str | None, str | None]:
    for name in env_names:
        value = os.environ.get(name)
        if value:
            return value, name
    return None, None


class WeatherProvider(ABC):
    """A source of hourly weather on a lon/lat grid."""

    name: str = "abstract"
    resolution_note: str = ""
    is_forecast: bool = False
    data_class: str = "UNKNOWN"
    state: str = "UNKNOWN"

    @abstractmethod
    def hours(self) -> list[pd.Timestamp]:
        """Available UTC timestamps, sorted."""

    @abstractmethod
    def at(self, timestamp) -> pd.DataFrame:
        """Rows for one UTC hour: grid_lon, grid_lat + REQUIRED_FIELDS."""

    def grid(self) -> pd.DataFrame:
        frames = [self.at(t) for t in self.hours()[:1]]
        if not frames:
            return pd.DataFrame(columns=["grid_lon", "grid_lat"])
        return frames[0][["grid_lon", "grid_lat"]].drop_duplicates().reset_index(drop=True)

    def coverage(self) -> dict:
        h = self.hours()
        return {
            "provider": self.name,
            "n_hours": len(h),
            "first_utc": h[0].isoformat() if h else None,
            "last_utc": h[-1].isoformat() if h else None,
            "is_forecast": self.is_forecast,
            "data_class": self.data_class,
            "state": self.state,
            "resolution_note": self.resolution_note,
        }

    def dataframe(self) -> pd.DataFrame:
        """Return the normalized source table used by the batch runtime."""
        raise NotImplementedError(f"{type(self).__name__} has no table view")


class ERA5Provider(WeatherProvider):
    """The packaged ERA5-Land historical replay table."""

    name = "era5_land_v0_table"
    resolution_note = (
        "ERA5-Land reanalysis, ~9-11 km grid. Not street-level. "
        "All roads in one cell share the same macro weather."
    )
    is_forecast = False
    data_class = "HISTORICAL"
    state = "CACHED"

    def __init__(self, path: Path | str | None = None):
        self.path = Path(path or paths()["weather_table"])
        w = pd.read_parquet(self.path)
        w["timestamp"] = pd.to_datetime(w["timestamp"])
        if w.timestamp.dt.tz is None:
            w["timestamp"] = w.timestamp.dt.tz_localize("UTC")
        else:
            w["timestamp"] = w.timestamp.dt.tz_convert("UTC")
        self._w = w.sort_values("timestamp")
        self._by_ts = {t: g for t, g in self._w.groupby("timestamp", sort=True)}
        self._hours = sorted(self._by_ts)
        self._grid = (self._w[["grid_lon", "grid_lat"]].astype(float)
                      .round(4).drop_duplicates().reset_index(drop=True))
        missing = [f for f in REQUIRED_FIELDS if f not in self._w.columns]
        if missing:
            raise ValueError(f"weather table is missing {missing}")

    def hours(self) -> list[pd.Timestamp]:
        return list(self._hours)

    def dataframe(self) -> pd.DataFrame:
        return self._w.copy()

    def at(self, timestamp) -> pd.DataFrame:
        ts = pd.Timestamp(timestamp)
        ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
        if not self._hours:
            raise WeatherProviderError("historical weather table has no covered hours")
        if ts < self._hours[0] or ts > self._hours[-1]:
            raise WeatherProviderError(
                f"timestamp {ts.isoformat()} is outside historical coverage "
                f"{self._hours[0].isoformat()} .. {self._hours[-1].isoformat()}")
        g = self._by_ts.get(ts)
        if g is None:
            nearest = min(self._hours, key=lambda h: abs(h - ts))
            g = self._by_ts[nearest]
        optional = [c for c in OPTIONAL_FIELDS if c in g.columns]
        out = g[["grid_lon", "grid_lat", *REQUIRED_FIELDS, *optional]].copy()
        out["grid_lon"] = out.grid_lon.astype(float).round(4)
        out["grid_lat"] = out.grid_lat.astype(float).round(4)
        for c in REQUIRED_FIELDS:
            out[c] = pd.to_numeric(out[c], errors="coerce")
        out["timestamp"] = ts
        return out.reset_index(drop=True)

    def grid(self) -> pd.DataFrame:
        return self._grid.copy()

    def empirical_distribution(self, field: str) -> np.ndarray:
        """All values of a field, sorted -- the rank basis for macro components."""
        v = pd.to_numeric(self._w[field], errors="coerce").dropna().to_numpy(dtype=float)
        return np.sort(v)


class AMapLiveWeatherProvider(WeatherProvider):
    """AMap city weather observations with an environment-only credential seam.

    AMap's base weather response provides city temperature, humidity, condition,
    and wind-force text, but not a calibrated wind speed or solar-radiation
    measurement. Those unavailable fields remain ``None`` here. The
    EnvironmentService may attach clearly labelled historical proxy values for
    RHES; this provider never invents them.
    """

    name = "amap_weather_live"
    resolution_note = (
        "AMap city observation; temperature/humidity/condition are live, "
        "wind speed and solar radiation are not supplied by the base endpoint."
    )
    data_class = "REAL_TIME"
    state = "LIVE"
    is_forecast = False
    base_url = "https://restapi.amap.com/v3/weather/weatherInfo"

    def __init__(self, *, request_fn=None, api_key: str | None = None,
                 api_key_env: str | None = None, city: str | None = None,
                 latitude: float | None = None, longitude: float | None = None,
                 timeout_seconds: float | None = None,
                 recent_cache_ttl_seconds: int | None = None):
        cfg = CFG.get("weather", {}) or {}
        live_cfg = cfg.get("live", {}) or {}
        location = live_cfg.get("location", {}) or {}
        self.city = str(city or os.environ.get("AMAP_WEATHER_CITY")
                        or live_cfg.get("city") or "330100")
        self.latitude = _float_or_none(
            latitude if latitude is not None else location.get("latitude", 30.31))
        self.longitude = _float_or_none(
            longitude if longitude is not None else location.get("longitude", 120.35))
        self.timeout_seconds = float(
            timeout_seconds if timeout_seconds is not None
            else live_cfg.get("timeout_seconds", 5))
        self.recent_cache_ttl_seconds = int(
            recent_cache_ttl_seconds if recent_cache_ttl_seconds is not None
            else live_cfg.get("recent_cache_ttl_seconds", 900))
        env_names = (api_key_env,) if api_key_env else LIVE_KEY_ENV_NAMES
        self.api_key, self.api_key_env = ((api_key, api_key_env)
                                         if api_key else _first_secret(env_names))
        self.request_fn = request_fn
        self._last_current: dict | None = None
        self._last_forecast: dict | None = None
        self.last_error: str | None = None

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    @property
    def credentials_mechanism(self) -> str:
        return self.api_key_env or "environment variable not configured"

    def _redacted_url(self, extensions: str) -> str:
        return self.base_url + "?" + urlencode({
            "city": self.city,
            "extensions": extensions,
        })

    def _request_json(self, extensions: str) -> tuple[dict, pd.Timestamp]:
        if not self.api_key:
            raise WeatherProviderError(
                "AMap live weather credentials are not configured "
                f"({', '.join(LIVE_KEY_ENV_NAMES)})")
        params = {"city": self.city, "key": self.api_key, "extensions": extensions}
        try:
            if self.request_fn is not None:
                payload = self.request_fn(dict(params), self.timeout_seconds)
            else:
                request = Request(
                    self.base_url + "?" + urlencode(params),
                    headers={"User-Agent": "HeatShield/Stage10-Batch1B"},
                )
                with urlopen(request, timeout=self.timeout_seconds) as response:
                    payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            raise WeatherProviderError(f"AMap weather HTTP {exc.code}") from None
        except (URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
            raise WeatherProviderError(
                f"AMap weather request failed: {type(exc).__name__}") from None
        if not isinstance(payload, dict):
            raise WeatherProviderError("AMap weather returned a non-object response")
        if str(payload.get("status")) != "1":
            info = str(payload.get("info", "provider rejected request"))
            infocode = str(payload.get("infocode", "unknown"))
            raise WeatherProviderError(f"AMap weather rejected request ({infocode}): {info}")
        return payload, _utc_now()

    def fetch_current(self) -> dict:
        payload, retrieved = self._request_json("base")
        lives = payload.get("lives") or []
        if not lives or not isinstance(lives[0], dict):
            raise WeatherProviderError("AMap weather response has no live observation")
        row = lives[0]
        observation = _parse_amap_report_time(row.get("reporttime")) or retrieved
        value = {
            "provider": self.name,
            "provider_name": "AMap Weather API",
            "source_url": self._redacted_url("base"),
            "location": {
                "city": row.get("city") or self.city,
                "adcode": row.get("adcode"),
                "latitude": self.latitude,
                "longitude": self.longitude,
            },
            "latitude": self.latitude,
            "longitude": self.longitude,
            "temperature_c": _float_or_none(row.get("temperature_float", row.get("temperature"))),
            "relative_humidity_pct": _float_or_none(row.get("humidity_float", row.get("humidity"))),
            "wind_speed_m_s": None,
            "wind_direction": row.get("winddirection"),
            "wind_power": row.get("windpower"),
            "solar_radiation_wm2": None,
            "weather_condition": row.get("weather"),
            "observation_time": observation,
            "retrieved_at": retrieved,
            "is_live": True,
            "is_cached": False,
            "is_fallback": False,
            "wind_speed_provenance": "UNAVAILABLE",
            "solar_radiation_provenance": "UNAVAILABLE",
        }
        self._last_current = value
        self.last_error = None
        return value

    def cached_current(self) -> dict | None:
        if not self._last_current:
            return None
        age = max(0.0, time() - self._last_current["retrieved_at"].timestamp())
        if age > self.recent_cache_ttl_seconds:
            return None
        return dict(self._last_current)

    def fetch_forecast(self) -> dict:
        payload, retrieved = self._request_json("all")
        forecasts = payload.get("forecasts") or []
        if not forecasts or not isinstance(forecasts[0], dict):
            raise WeatherProviderError("AMap weather response has no forecast")
        casts = forecasts[0].get("casts") or []
        result = {
            "provider": self.name,
            "provider_name": "AMap Weather API",
            "source_url": self._redacted_url("all"),
            "location": forecasts[0].get("city") or self.city,
            "retrieved_at": retrieved,
            "forecast": [
                {
                    "date": cast.get("date"),
                    "day_weather": cast.get("dayweather"),
                    "night_weather": cast.get("nightweather"),
                    "day_temperature_c": _float_or_none(cast.get("daytemp")),
                    "night_temperature_c": _float_or_none(cast.get("nighttemp")),
                    "day_wind": cast.get("daywind"),
                    "night_wind": cast.get("nightwind"),
                    "day_wind_power": cast.get("daypower"),
                    "night_wind_power": cast.get("nightpower"),
                }
                for cast in casts if isinstance(cast, dict)
            ],
        }
        if not result["forecast"]:
            raise WeatherProviderError("AMap weather response has no forecast casts")
        self._last_forecast = result
        self.last_error = None
        return result

    def cached_forecast(self) -> dict | None:
        if not self._last_forecast:
            return None
        age = max(0.0, time() - self._last_forecast["retrieved_at"].timestamp())
        if age > self.recent_cache_ttl_seconds:
            return None
        return dict(self._last_forecast)

    def hours(self) -> list[pd.Timestamp]:
        if not self._last_current:
            return []
        return [self._last_current["observation_time"]]

    def at(self, timestamp) -> pd.DataFrame:
        value = self.fetch_current()
        return pd.DataFrame([{
            "grid_lon": value["longitude"],
            "grid_lat": value["latitude"],
            "air_temperature_c": value["temperature_c"],
            "relative_humidity_pct": value["relative_humidity_pct"],
            "wind_speed_ms": value["wind_speed_m_s"],
            "solar_radiation_wm2": value["solar_radiation_wm2"],
            "timestamp": value["observation_time"],
        }])

    def dataframe(self) -> pd.DataFrame:
        return self.at(_utc_now())


class OpenMeteoCurrentProvider:
    """No-secret current-condition nowcast used when AMap is unavailable.

    This is a model-derived current estimate, not a station observation. The
    distinction is carried in ``provider_class`` so the UI can say so plainly.
    """

    name = "open_meteo_current"
    provider_name = "Open-Meteo Current Model"
    provider_class = "MODEL_NOWCAST"
    base_url = "https://api.open-meteo.com/v1/forecast"

    def __init__(self, *, request_fn=None, latitude: float | None = None,
                 longitude: float | None = None, timezone: str | None = None,
                 timeout_seconds: float | None = None,
                 recent_cache_ttl_seconds: int | None = None):
        cfg = CFG.get("weather", {}) or {}
        current_cfg = cfg.get("nowcast", {}) or {}
        location = current_cfg.get("location", {}) or {}
        live_cfg = cfg.get("live", {}) or {}
        live_location = live_cfg.get("location", {}) or {}
        self.latitude = _float_or_none(latitude if latitude is not None else location.get(
            "latitude", live_location.get("latitude", 30.31)))
        self.longitude = _float_or_none(longitude if longitude is not None else location.get(
            "longitude", live_location.get("longitude", 120.35)))
        self.timezone = str(timezone or current_cfg.get(
            "timezone", CFG.get("project", {}).get("local_timezone", "Asia/Shanghai")))
        self.timeout_seconds = float(timeout_seconds if timeout_seconds is not None else current_cfg.get("timeout_seconds", 6))
        self.recent_cache_ttl_seconds = int(recent_cache_ttl_seconds if recent_cache_ttl_seconds is not None else current_cfg.get("recent_cache_ttl_seconds", 900))
        self.request_fn = request_fn
        self._last_current: dict | None = None
        self.last_error: str | None = None

    @property
    def available(self) -> bool:
        return self.latitude is not None and self.longitude is not None

    def _params(self) -> dict[str, Any]:
        return {
            "latitude": self.latitude, "longitude": self.longitude,
            "current": ",".join(("temperature_2m", "relative_humidity_2m",
                                   "wind_speed_10m", "shortwave_radiation",
                                   "precipitation", "weather_code")),
            "timezone": self.timezone, "wind_speed_unit": "ms",
        }

    def _redacted_url(self) -> str:
        return self.base_url + "?" + urlencode(self._params())

    def _request_json(self) -> tuple[dict, pd.Timestamp]:
        if not self.available:
            raise WeatherProviderError("nowcast location is not configured")
        params = self._params()
        try:
            if self.request_fn is not None:
                payload = self.request_fn(dict(params), self.timeout_seconds)
            else:
                request = Request(self.base_url + "?" + urlencode(params),
                                  headers={"User-Agent": "HeatShield/Stage11-Nowcast"})
                with urlopen(request, timeout=self.timeout_seconds) as response:
                    payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            raise WeatherProviderError(f"Open-Meteo current HTTP {exc.code}") from None
        except (URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
            raise WeatherProviderError(
                f"Open-Meteo current request failed: {type(exc).__name__}") from None
        if not isinstance(payload, dict) or payload.get("error"):
            reason = str((payload or {}).get("reason") or "provider rejected request")
            raise WeatherProviderError(f"Open-Meteo current rejected request: {reason}")
        return payload, _utc_now()

    def fetch_current(self) -> dict:
        payload, retrieved = self._request_json()
        row = payload.get("current") or {}
        if not row:
            raise WeatherProviderError("Open-Meteo current response has no current row")
        try:
            observation = pd.Timestamp(row.get("time"))
            if observation.tzinfo is None:
                observation = observation.tz_localize(payload.get("timezone") or self.timezone)
            observation = observation.tz_convert("UTC")
        except (TypeError, ValueError):
            observation = retrieved
        code = _float_or_none(row.get("weather_code"))
        values = {
            "temperature_c": _float_or_none(row.get("temperature_2m")),
            "relative_humidity_pct": _float_or_none(row.get("relative_humidity_2m")),
            "wind_speed_m_s": _float_or_none(row.get("wind_speed_10m")),
            "solar_radiation_wm2": _float_or_none(row.get("shortwave_radiation")),
            "precipitation_mm": _float_or_none(row.get("precipitation")),
            "weather_code": int(code) if code is not None else None,
        }
        value = {
            "provider": self.name, "provider_name": self.provider_name,
            "provider_class": self.provider_class, "source_url": self._redacted_url(),
            "location": {"city": "Hangzhou / Xiasha", "latitude": self.latitude,
                          "longitude": self.longitude, "timezone": payload.get("timezone") or self.timezone},
            "latitude": self.latitude, "longitude": self.longitude,
            **values, "observation_time": observation, "retrieved_at": retrieved,
            "is_live": True, "is_cached": False, "is_fallback": False,
            "field_provenance": {field: self.provider_class for field in NOWCAST_FIELDS},
        }
        value["weather_condition"] = WMO_WEATHER_LABELS.get(values["weather_code"], "Current model condition")
        self._last_current = value
        self.last_error = None
        return value

    def cached_current(self) -> dict | None:
        if not self._last_current:
            return None
        age = max(0.0, time() - self._last_current["retrieved_at"].timestamp())
        return dict(self._last_current) if age <= self.recent_cache_ttl_seconds else None


class OpenMeteoForecastProvider:
    """No-secret hourly forecast adapter for the Hangzhou planning horizon.

    Open-Meteo returns local wall-clock timestamps when a timezone is supplied.
    They are normalized to UTC at the provider boundary while retaining the
    local display time in each row. The forecast is model output, so every
    weather field is labelled ``FORECAST_MODEL``; it is never exposed as an
    AMap real-time observation.
    """

    name = "open_meteo_forecast"
    provider_name = "Open-Meteo Forecast API"
    base_url = "https://api.open-meteo.com/v1/forecast"
    forecast_class = "FORECAST_MODEL"

    def __init__(self, *, request_fn=None, latitude: float | None = None,
                 longitude: float | None = None, timezone: str | None = None,
                 forecast_days: int | None = None,
                 timeout_seconds: float | None = None,
                 recent_cache_ttl_seconds: int | None = None):
        cfg = CFG.get("weather", {}) or {}
        forecast_cfg = cfg.get("forecast", {}) or {}
        location = forecast_cfg.get("location", {}) or {}
        live_cfg = cfg.get("live", {}) or {}
        live_location = live_cfg.get("location", {}) or {}
        self.latitude = _float_or_none(
            latitude if latitude is not None else location.get(
                "latitude", live_location.get("latitude", 30.31)))
        self.longitude = _float_or_none(
            longitude if longitude is not None else location.get(
                "longitude", live_location.get("longitude", 120.35)))
        self.timezone = str(timezone or forecast_cfg.get(
            "timezone", CFG.get("project", {}).get("local_timezone", "Asia/Shanghai")))
        self.forecast_days = max(1, min(16, int(
            forecast_days if forecast_days is not None
            else forecast_cfg.get("forecast_days", 2))))
        self.timeout_seconds = float(
            timeout_seconds if timeout_seconds is not None
            else forecast_cfg.get("timeout_seconds", 8))
        self.recent_cache_ttl_seconds = int(
            recent_cache_ttl_seconds if recent_cache_ttl_seconds is not None
            else forecast_cfg.get("recent_cache_ttl_seconds", 3600))
        self.request_fn = request_fn
        self._last_forecast: dict | None = None
        self.last_error: str | None = None

    @property
    def available(self) -> bool:
        return self.latitude is not None and self.longitude is not None

    def _params(self) -> dict[str, Any]:
        return {
            "latitude": self.latitude,
            "longitude": self.longitude,
            "hourly": ",".join((
                "temperature_2m", "relative_humidity_2m", "wind_speed_10m",
                "shortwave_radiation",
            )),
            "timezone": self.timezone,
            "forecast_days": self.forecast_days,
            "wind_speed_unit": "ms",
        }

    def _redacted_url(self) -> str:
        return self.base_url + "?" + urlencode(self._params())

    def _request_json(self) -> tuple[dict, pd.Timestamp]:
        if not self.available:
            raise WeatherProviderError("forecast location is not configured")
        params = self._params()
        try:
            if self.request_fn is not None:
                payload = self.request_fn(dict(params), self.timeout_seconds)
            else:
                request = Request(
                    self.base_url + "?" + urlencode(params),
                    headers={"User-Agent": "HeatShield/Stage10-Forecast"},
                )
                with urlopen(request, timeout=self.timeout_seconds) as response:
                    payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            raise WeatherProviderError(f"Open-Meteo forecast HTTP {exc.code}") from None
        except (URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
            raise WeatherProviderError(
                f"Open-Meteo forecast request failed: {type(exc).__name__}") from None
        if not isinstance(payload, dict):
            raise WeatherProviderError("Open-Meteo forecast returned a non-object response")
        if payload.get("error"):
            reason = str(payload.get("reason") or "provider rejected request")
            raise WeatherProviderError(f"Open-Meteo forecast rejected request: {reason}")
        return payload, _utc_now()

    def fetch_forecast(self) -> dict:
        payload, retrieved = self._request_json()
        hourly = payload.get("hourly") or {}
        times = hourly.get("time") or []
        if not isinstance(times, list) or not times:
            raise WeatherProviderError("Open-Meteo forecast has no hourly timestamps")
        arrays = {
            "temperature_c": hourly.get("temperature_2m") or [],
            "humidity_pct": hourly.get("relative_humidity_2m") or [],
            "wind_speed_ms": hourly.get("wind_speed_10m") or [],
            "solar_radiation_wm2": hourly.get("shortwave_radiation") or [],
        }
        rows: list[dict[str, Any]] = []
        for index, raw_time in enumerate(times):
            try:
                stamp = pd.Timestamp(raw_time)
                if stamp.tzinfo is None:
                    stamp = stamp.tz_localize(payload.get("timezone") or self.timezone)
                stamp = stamp.tz_convert("UTC")
            except (TypeError, ValueError) as exc:
                raise WeatherProviderError(
                    "Open-Meteo returned an invalid hourly timestamp") from exc
            values = {
                field: _float_or_none(values[index] if index < len(values) else None)
                for field, values in arrays.items()
            }
            local = stamp.tz_convert(payload.get("timezone") or self.timezone)
            rows.append({
                "timestamp_utc": stamp.isoformat(),
                "local_time": local.strftime("%Y-%m-%d %H:%M"),
                **values,
                "field_provenance": {
                    field: self.forecast_class for field in FORECAST_FIELDS},
                "forecast_class": self.forecast_class,
                "source_resolution_minutes": 60,
                "source_resolution": "1h",
            })
        if not rows:
            raise WeatherProviderError("Open-Meteo forecast returned no normalized hourly rows")
        # Only a complete hourly revision may replace the last usable cache.
        # An HTTP 200 with missing/non-finite fields is a provider failure too.
        stamps = [pd.Timestamp(row["timestamp_utc"]) for row in rows]
        if (len(rows) < 24 or any(pd.isna(stamp) or stamp != stamp.floor("h") for stamp in stamps)
                or any(right - left != pd.Timedelta(hours=1)
                       for left, right in zip(stamps, stamps[1:]))
                or any(row[field] is None for row in rows for field in FORECAST_FIELDS)):
            raise WeatherProviderError("Open-Meteo forecast is not a complete finite hourly RHES series")
        result = {
            "provider": self.name,
            "provider_name": self.provider_name,
            "source_url": self._redacted_url(),
            "location": {
                "latitude": self.latitude,
                "longitude": self.longitude,
                "timezone": payload.get("timezone") or self.timezone,
            },
            "timezone": payload.get("timezone") or self.timezone,
            "retrieved_at": retrieved,
            "forecast_issue_time_utc": payload.get("current_weather", {}).get("time"),
            "model_metadata": {
                key: payload.get(key) for key in (
                    "latitude", "longitude", "elevation", "generationtime_ms",
                    "utc_offset_seconds", "timezone_abbreviation",
                ) if payload.get(key) is not None
            },
            "provenance": {
                "provider": self.name,
                "provider_class": self.forecast_class,
                "timezone": payload.get("timezone") or self.timezone,
                "source_resolution": "1h",
                "fields": {
                    field: self.forecast_class for field in FORECAST_FIELDS},
            },
            "forecast": rows,
        }
        result["forecast_snapshot_id"] = forecast_snapshot_id(result)
        self._last_forecast = result
        self.last_error = None
        return result

    def cached_forecast(self) -> dict | None:
        if not self._last_forecast:
            return None
        age = max(0.0, time() - self._last_forecast["retrieved_at"].timestamp())
        if age > self.recent_cache_ttl_seconds:
            return None
        return dict(self._last_forecast)

    def coverage(self) -> dict[str, Any]:
        cached = self._last_forecast
        rows = (cached or {}).get("forecast") or []
        return {
            "provider": self.name,
            "provider_name": self.provider_name,
            "timezone": self.timezone,
            "n_hours": len(rows),
            "first_utc": rows[0].get("timestamp_utc") if rows else None,
            "last_utc": rows[-1].get("timestamp_utc") if rows else None,
            "source_resolution": "1h",
            "forecast_class": self.forecast_class,
        }


class ReplayForecastProvider(WeatherProvider):
    """Serves ERA5 hours as replay only; it is not a predictive forecast."""

    name = "era5_replay"
    resolution_note = (
        "Replays historical ERA5 hours. NOT a forecast: no predictive model is applied."
    )
    is_forecast = True
    data_class = "HISTORICAL"
    state = "CACHED"

    def __init__(self, base: ERA5Provider | None = None):
        self.base = base or ERA5Provider()

    def hours(self):
        return self.base.hours()

    def at(self, timestamp):
        return self.base.at(timestamp)

    def dataframe(self):
        return self.base.dataframe()


AVAILABLE_PROVIDERS = {
    "era5_land_v0_table": ERA5Provider,
    "era5_replay": ReplayForecastProvider,
    "amap_weather_live": AMapLiveWeatherProvider,
}
FORECAST_PROVIDERS = {
    "open_meteo_forecast": OpenMeteoForecastProvider,
}
NOWCAST_PROVIDERS = {
    "open_meteo_current": OpenMeteoCurrentProvider,
}
NOT_AVAILABLE = {
    "street_level_observation": "no street-level measurement exists in this project",
}


def get_provider(name: str | None = None, **kw) -> WeatherProvider:
    key = name or CFG.get("weather", {}).get("provider", "era5_land_v0_table")
    if key not in AVAILABLE_PROVIDERS:
        raise ValueError(f"unknown weather provider '{key}'. "
                         f"available: {sorted(AVAILABLE_PROVIDERS)}")
    return AVAILABLE_PROVIDERS[key](**kw)


def get_live_provider() -> AMapLiveWeatherProvider | None:
    """Build the configured live adapter without making a network request."""
    weather_cfg = CFG.get("weather", {}) or {}
    if not bool(weather_cfg.get("live_enabled", True)):
        return None
    live_cfg = weather_cfg.get("live", {}) or {}
    provider_name = live_cfg.get("provider", "amap_weather_live")
    if provider_name != "amap_weather_live":
        raise ValueError(f"unknown live weather provider '{provider_name}'")
    return AMapLiveWeatherProvider()


def get_forecast_provider():
    """Build the configured hourly forecast adapter without network I/O."""
    weather_cfg = CFG.get("weather", {}) or {}
    if not bool(weather_cfg.get("forecast_enabled", True)):
        return None
    forecast_cfg = weather_cfg.get("forecast", {}) or {}
    provider_name = forecast_cfg.get("provider", "open_meteo_forecast")
    provider = FORECAST_PROVIDERS.get(provider_name)
    if provider is None:
        raise ValueError(
            f"unknown forecast provider '{provider_name}'; "
            f"available: {sorted(FORECAST_PROVIDERS)}")
    return provider()


def get_nowcast_provider():
    """Build the configured current model adapter without network I/O."""
    weather_cfg = CFG.get("weather", {}) or {}
    if not bool(weather_cfg.get("nowcast_enabled", True)):
        return None
    nowcast_cfg = weather_cfg.get("nowcast", {}) or {}
    provider_name = nowcast_cfg.get("provider", "open_meteo_current")
    provider = NOWCAST_PROVIDERS.get(provider_name)
    if provider is None:
        raise ValueError(
            f"unknown nowcast provider '{provider_name}'; "
            f"available: {sorted(NOWCAST_PROVIDERS)}")
    return provider()


if __name__ == "__main__":
    import json as _json

    p = get_provider()
    print(_json.dumps(p.coverage(), ensure_ascii=False, indent=2))
    print("grid cells:", len(p.grid()))
    s = p.at("2026-07-20T04:00:00")
    print(s.describe().round(2).to_string())
