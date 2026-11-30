"""Normalized environmental snapshots and the Batch 1B provider hierarchy.

The hierarchy is deliberately visible:

    AMap LIVE observation -> recent live cache -> ERA5 historical fallback

AMap base weather does not provide calibrated wind speed or solar radiation.
Those fields remain clearly labelled historical proxies when they are used to
complete the RHES input vector; no value is invented or silently called live.
"""

from __future__ import annotations

from collections import OrderedDict
from time import time
from typing import Any

import pandas as pd

from .weather_provider import (
    AMapLiveWeatherProvider,
    WeatherProvider,
    WeatherProviderError,
    forecast_snapshot_id,
    get_forecast_provider,
    get_live_provider,
    get_nowcast_provider,
    get_provider,
)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    else:
        ts = ts.tz_convert("UTC")
    return ts.isoformat()


def _mean(frame: pd.DataFrame, field: str) -> float | None:
    if field not in frame.columns:
        return None
    values = pd.to_numeric(frame[field], errors="coerce").dropna()
    return round(float(values.mean()), 3) if len(values) else None


def _condition(frame: pd.DataFrame, temperature_c: float | None,
               solar_wm2: float | None) -> dict[str, Any]:
    """Derive a display condition without pretending the source observed it."""
    rain = _mean(frame, "precipitation_mm")
    if rain is not None and rain >= 0.1:
        value = "Rain / precipitation signal"
    elif solar_wm2 is not None and solar_wm2 >= 500:
        value = "Sunny / high solar signal"
    elif temperature_c is not None and temperature_c >= 30:
        value = "Warm / low solar signal"
    else:
        value = "Cloud / low solar signal"
    return {
        "value": value,
        "source": "DERIVED_FROM_PACKAGED_FIELDS",
        "status": "DERIVED",
        "precipitation_mm": rain,
    }


def _age_seconds(value) -> float | None:
    if value is None:
        return None
    return round(max(0.0, time() - pd.Timestamp(value).timestamp()), 1)


def _forecast_capability(rows: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Classify whether a forecast can drive hourly RHES planning.

    AMap's city forecast is real provider output, but its daily casts do not
    contain hourly humidity, wind speed, or solar radiation.  Calling that
    payload a usable RHES forecast would silently turn a proxy into today's
    plan input, so the boundary is explicit here.
    """
    rows = [row for row in (rows or []) if isinstance(row, dict)]
    required = ("temperature_c", "humidity_pct", "wind_speed_ms",
                "solar_radiation_wm2")
    time_keys = ("timestamp_utc", "timestamp", "datetime", "time")
    if not rows:
        return {
            "forecast_class": "UNAVAILABLE",
            "rhes_compatible": False,
            "forecast_hours": 0,
            "forecast_reason": "No provider forecast is available.",
        }
    complete = []
    for row in rows:
        stamp = next((row.get(key) for key in time_keys if row.get(key)), None)
        if stamp is None or any(row.get(field) is None for field in required):
            return {
                "forecast_class": "PROXY",
                "rhes_compatible": False,
                "forecast_hours": len(rows),
                "forecast_reason": (
                    "Provider forecast is real output but lacks hourly RHES "
                    "fields (temperature, humidity, wind, and solar)."
                ),
            }
        try:
            complete.append(pd.Timestamp(stamp))
        except (TypeError, ValueError):
            return {
                "forecast_class": "PROXY",
                "rhes_compatible": False,
                "forecast_hours": len(rows),
                "forecast_reason": "Provider forecast timestamps are not hourly timestamps.",
            }
    complete = sorted(set(complete))
    if len(complete) < 24:
        return {
            "forecast_class": "PROXY",
            "rhes_compatible": False,
            "forecast_hours": len(complete),
            "forecast_reason": "Provider forecast has fewer than 24 hourly RHES points.",
        }
    gaps = pd.Series(complete).diff().dropna()
    if not gaps.empty and not bool((gaps == pd.Timedelta(hours=1)).all()):
        return {
            "forecast_class": "PROXY",
            "rhes_compatible": False,
            "forecast_hours": len(complete),
            "forecast_reason": "Provider forecast is not a complete hourly series.",
        }
    provenance = set()
    for row in rows:
        field_provenance = row.get("field_provenance") or {}
        provenance.update(str(value) for value in field_provenance.values() if value)
    return {
        "forecast_class": "FORECAST",
        "forecast_provenance_class": (
            sorted(provenance)[0] if len(provenance) == 1 else "FORECAST_DERIVED"),
        "rhes_compatible": True,
        "forecast_hours": len(complete),
        "forecast_resolution": "1h",
        "forecast_reason": "Hourly provider forecast contains all RHES input fields.",
    }


def _future_forecast_rows(rows: list[dict[str, Any]] | None,
                          now: Any) -> tuple[list[dict[str, Any]], int]:
    """Keep only timestamps strictly after now; malformed rows stay visible to validation."""
    current = pd.Timestamp(now)
    current = current.tz_localize("UTC") if current.tzinfo is None else current.tz_convert("UTC")
    future: list[dict[str, Any]] = []
    future_count = 0
    time_keys = ("timestamp_utc", "timestamp", "datetime", "time")
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        stamp_value = next((row.get(key) for key in time_keys if row.get(key)), None)
        if stamp_value is None:
            # Preserve malformed provider output so compatibility fails explicitly.
            future.append(row)
            continue
        try:
            stamp = pd.Timestamp(stamp_value)
            stamp = stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")
        except (TypeError, ValueError):
            future.append(row)
            continue
        if stamp > current:
            future.append(row)
            future_count += 1
    return future, future_count


class EnvironmentService:
    """Normalize provider data and keep live/cache/fallback state explicit."""

    def __init__(self, provider: WeatherProvider | None = None,
                 live_provider: AMapLiveWeatherProvider | None = None,
                 forecast_provider=None, nowcast_provider=None,
                 max_cache_entries: int = 96, enable_live: bool = True,
                 enable_forecast: bool = True, enable_nowcast: bool = True):
        self.historical_provider = provider or get_provider("era5_land_v0_table")
        # Backward-compatible alias for callers that inspect the reference source.
        self.provider = self.historical_provider
        self.live_provider = (
            live_provider if live_provider is not None
            else (get_live_provider() if enable_live else None)
        )
        self.forecast_provider = (
            forecast_provider if forecast_provider is not None
            else (get_forecast_provider() if enable_forecast else None)
        )
        self.nowcast_provider = (
            nowcast_provider if nowcast_provider is not None
            else (get_nowcast_provider() if enable_nowcast else None)
        )
        self.max_cache_entries = max(1, int(max_cache_entries))
        self._cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._last_status: str | None = None
        self._last_error: str | None = None
        self._last_forecast_error: str | None = None

    def _key(self, timestamp: Any) -> str:
        ts = pd.Timestamp(timestamp)
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        else:
            ts = ts.tz_convert("UTC")
        return ts.isoformat()

    def _rhes_input(self, values: dict[str, Any], field_provenance: dict[str, str],
                    source: str, status: str, observed_at) -> dict[str, Any]:
        return {
            "temperature_c": values.get("temperature_c"),
            "humidity_pct": values.get("humidity_pct"),
            "wind_speed_ms": values.get("wind_speed_ms"),
            "solar_radiation_wm2": values.get("solar_radiation_wm2"),
            "source": source,
            "status": status,
            "observed_at_utc": _iso(observed_at),
            "field_provenance": field_provenance,
        }

    def _historical_snapshot(self, timestamp: Any, *, status: str = "CACHED",
                             note: str | None = None,
                             error: str | None = None) -> dict[str, Any]:
        frame = self.historical_provider.at(timestamp)
        if frame.empty:
            raise WeatherProviderError("historical environment provider returned no rows")
        requested = pd.Timestamp(timestamp)
        source_time = frame["timestamp"].iloc[0] if "timestamp" in frame else requested
        values = {
            "temperature_c": _mean(frame, "air_temperature_c"),
            "humidity_pct": _mean(frame, "relative_humidity_pct"),
            "wind_speed_ms": _mean(frame, "wind_speed_ms"),
            "solar_radiation_wm2": _mean(frame, "solar_radiation_wm2"),
        }
        coverage = self.historical_provider.coverage()
        field_provenance = {field: "HISTORICAL_PROXY" for field in values}
        result = {
            "status": status,
            "mode": "HISTORICAL_REPLAY" if status == "CACHED" else "FALLBACK",
            "data_class": "HISTORICAL",
            "source": self.historical_provider.name,
            "provider_name": "ERA5-Land hourly reanalysis",
            "source_url": None,
            "location": {"city": "Hangzhou / Xiasha", "latitude": None, "longitude": None},
            "latitude": None,
            "longitude": None,
            "live": False,
            "is_live": False,
            "is_cached": status == "CACHED",
            "is_fallback": status == "FALLBACK",
            "fallback_active": status == "FALLBACK",
            "requested_time_utc": _iso(requested),
            "observation_time_utc": _iso(source_time),
            "retrieved_at_utc": None,
            "age_seconds": None,
            "coverage_start_utc": coverage.get("first_utc"),
            "coverage_end_utc": coverage.get("last_utc"),
            "is_stale": True,
            **values,
            "wind_direction_deg": _mean(frame, "wind_direction_deg"),
            "weather_condition": _condition(
                frame, values["temperature_c"], values["solar_radiation_wm2"]),
            "rhes_input": self._rhes_input(
                values, field_provenance, self.historical_provider.name, status, source_time),
            "rhes_input_field_status": field_provenance,
            "resolution_note": coverage.get("resolution_note"),
            "status_note": note or "Packaged historical replay; no live observation was used.",
        }
        if error:
            result["error"] = error
        return result

    def _live_snapshot(self, timestamp: Any, raw: dict, *, status: str,
                       note: str | None = None) -> dict[str, Any]:
        # A live snapshot is not a historical lookup. AMap does not measure
        # calibrated wind speed or solar radiation, and substituting the nearest
        # ERA5 row here silently binds CURRENT to the replay window. Temporal
        # RHES combines AMap observations with the current model-nowcast where
        # those two fields are required; otherwise they stay explicitly absent.
        provider_class = raw.get("provider_class") or (
            "LIVE_DIRECT" if raw.get("provider") == "amap_weather_live"
            else "MODEL_NOWCAST")
        values = {
            "temperature_c": raw.get("temperature_c"),
            "humidity_pct": raw.get("relative_humidity_pct"),
            "wind_speed_ms": raw.get("wind_speed_m_s"),
            "solar_radiation_wm2": raw.get("solar_radiation_wm2"),
        }
        field_provenance = dict(raw.get("field_provenance") or {
            "temperature_c": "LIVE_DIRECT",
            "humidity_pct": "LIVE_DIRECT",
            "wind_speed_ms": "LIVE_DIRECT" if values["wind_speed_ms"] is not None else "UNAVAILABLE",
            "solar_radiation_wm2": "LIVE_DIRECT" if values["solar_radiation_wm2"] is not None else "UNAVAILABLE",
        })
        for field in ("wind_speed_ms", "solar_radiation_wm2"):
            if values[field] is None:
                field_provenance[field] = "UNAVAILABLE"
        is_cached = status == "CACHED"
        observation = raw.get("observation_time")
        retrieved = raw.get("retrieved_at")
        live_condition = raw.get("weather_condition")
        condition = {
            "value": live_condition,
            "source": provider_class,
            "status": provider_class,
            "precipitation_mm": raw.get("precipitation_mm"),
            "weather_code": raw.get("weather_code"),
        } if live_condition else _condition(
            pd.DataFrame(), values["temperature_c"], values["solar_radiation_wm2"])
        return {
            "status": status,
            "mode": "LIVE_OBSERVATION" if status == "LIVE" else "LIVE_CACHE",
            "data_class": "REAL_TIME",
            "source": raw.get("provider", "amap_weather_live"),
            "provider_name": raw.get("provider_name", "AMap Weather API"),
            "provider_class": provider_class,
            "source_url": raw.get("source_url"),
            "location": raw.get("location"),
            "latitude": raw.get("latitude"),
            "longitude": raw.get("longitude"),
            "live": status == "LIVE",
            "is_live": status == "LIVE",
            "is_cached": is_cached,
            "is_fallback": False,
            "fallback_active": False,
            "requested_time_utc": _iso(timestamp),
            "observation_time_utc": _iso(observation),
            "retrieved_at_utc": _iso(retrieved),
            "age_seconds": _age_seconds(retrieved),
            "coverage_start_utc": None,
            "coverage_end_utc": None,
            "is_stale": is_cached,
            **values,
            "wind_direction": raw.get("wind_direction"),
            "wind_power": raw.get("wind_power"),
            "wind_direction_deg": None,
            "weather_condition": condition,
            "rhes_input": self._rhes_input(
                values, field_provenance, raw.get("provider", "amap_weather_live"),
                status, observation),
            "rhes_input_field_status": field_provenance,
            "resolution_note": (
                "AMap temperature/humidity/condition are direct observations; "
                "Open-Meteo current is model nowcast; missing current RHES fields "
                "remain unavailable rather than using historical proxies."
            ),
            "status_note": note or "Live observation fetched and normalized.",
        }

    @staticmethod
    def _error_snapshot(timestamp: Any, error: str) -> dict[str, Any]:
        return {
            "status": "ERROR",
            "mode": "ERROR",
            "data_class": "UNKNOWN",
            "source": None,
            "provider_name": None,
            "source_url": None,
            "location": None,
            "latitude": None,
            "longitude": None,
            "live": False,
            "is_live": False,
            "is_cached": False,
            "is_fallback": False,
            "fallback_active": False,
            "requested_time_utc": _iso(timestamp),
            "observation_time_utc": None,
            "retrieved_at_utc": None,
            "age_seconds": None,
            "is_stale": True,
            "temperature_c": None,
            "humidity_pct": None,
            "wind_speed_ms": None,
            "solar_radiation_wm2": None,
            "weather_condition": None,
            "rhes_input": None,
            "rhes_input_field_status": {},
            "status_note": "No live, recent-cache, or historical environment source is available.",
            "error": error,
        }

    def _remember(self, timestamp: Any, result: dict[str, Any], mode: str = "auto") -> dict[str, Any]:
        key = f"{mode}:{self._key(timestamp)}"
        self._cache[key] = result
        self._cache.move_to_end(key)
        while len(self._cache) > self.max_cache_entries:
            self._cache.popitem(last=False)
        self._last_status = result.get("status")
        return result

    def current(self, timestamp: Any, *, refresh: bool = False,
                mode: str = "auto") -> dict[str, Any]:
        mode = str(mode or "auto").lower()
        if mode not in {"auto", "live", "historical", "replay"}:
            raise ValueError(f"unknown environment mode '{mode}'")
        cache_mode = "historical" if mode in {"historical", "replay"} else mode
        key = f"{cache_mode}:{self._key(timestamp)}"
        if not refresh and key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]

        if mode in {"historical", "replay"}:
            try:
                return self._remember(
                    timestamp,
                    self._historical_snapshot(
                        timestamp,
                        status="CACHED",
                        note="User-selected historical replay; LIVE provider was not used.",
                    ),
                    cache_mode,
                )
            except Exception as exc:
                result = self._error_snapshot(timestamp, f"{type(exc).__name__}: {exc}")
                self._last_error = result["error"]
                return self._remember(timestamp, result, cache_mode)

        def try_nowcast(note: str):
            provider = self.nowcast_provider
            if provider is None or not getattr(provider, "available", True):
                return None
            if not refresh:
                cached_nowcast = provider.cached_current()
                if cached_nowcast is not None:
                    return self._remember(
                        timestamp,
                        self._live_snapshot(
                            timestamp, cached_nowcast, status="CACHED",
                            note="Using a recent Open-Meteo nowcast within the configured provider TTL."),
                        cache_mode,
                    )
            try:
                raw_nowcast = provider.fetch_current()
                return self._remember(
                    timestamp,
                    self._live_snapshot(timestamp, raw_nowcast, status="LIVE", note=note),
                    cache_mode,
                )
            except Exception as nowcast_exc:
                self._last_error = f"{type(nowcast_exc).__name__}: {nowcast_exc}"
                cached_nowcast = provider.cached_current()
                if cached_nowcast is not None:
                    return self._remember(
                        timestamp,
                        self._live_snapshot(
                            timestamp, cached_nowcast, status="CACHED",
                            note="Current model fetch failed; using a recent model nowcast cache."),
                        cache_mode,
                    )
                return None

        if self.live_provider is None:
            nowcast = try_nowcast("AMap is disabled; using an Open-Meteo model nowcast.")
            if nowcast is not None:
                return nowcast
            try:
                return self._remember(timestamp, self._historical_snapshot(timestamp), cache_mode)
            except Exception as exc:
                result = self._error_snapshot(timestamp, f"{type(exc).__name__}: {exc}")
                self._last_error = result["error"]
                return self._remember(timestamp, result, cache_mode)

        if not self.live_provider.available:
            nowcast = try_nowcast(
                "AMap credentials are absent; using an Open-Meteo model nowcast."
            )
            if nowcast is not None:
                return nowcast
            note = (
                "LIVE provider is configured but credentials are absent; "
                "using ERA5-Land historical fallback."
            )
            try:
                return self._remember(
                    timestamp, self._historical_snapshot(timestamp, status="FALLBACK", note=note),
                    cache_mode)
            except Exception as exc:
                result = self._error_snapshot(timestamp, f"{type(exc).__name__}: {exc}")
                self._last_error = result["error"]
                return self._remember(timestamp, result, cache_mode)

        if not refresh:
            cached_live = self.live_provider.cached_current()
            if cached_live is not None:
                return self._remember(
                    timestamp,
                    self._live_snapshot(
                        timestamp, cached_live, status="CACHED",
                        note="Using a recent AMap observation within the configured provider TTL."),
                    cache_mode,
                )

        try:
            raw = self.live_provider.fetch_current()
            return self._remember(
                timestamp, self._live_snapshot(timestamp, raw, status="LIVE"), cache_mode)
        except Exception as exc:
            self._last_error = f"{type(exc).__name__}: {exc}"
            cached = self.live_provider.cached_current()
            try:
                if cached is not None:
                    result = self._live_snapshot(
                        timestamp, cached, status="CACHED",
                        note="LIVE fetch failed; using a recent cached live observation.")
                else:
                    nowcast = try_nowcast(
                        "AMap fetch failed and no recent cache is available; using an Open-Meteo model nowcast."
                    )
                    if nowcast is not None:
                        return nowcast
                    result = self._historical_snapshot(
                        timestamp, status="FALLBACK",
                        note="LIVE fetch and recent cache failed; using ERA5-Land historical fallback.",
                        error=self._last_error)
            except Exception as fallback_exc:
                result = self._error_snapshot(
                    timestamp, f"{type(fallback_exc).__name__}: {fallback_exc}")
            return self._remember(timestamp, result, cache_mode)

    def forecast(self, *, refresh: bool = True, now: Any | None = None) -> dict[str, Any]:
        provider = self.forecast_provider
        if provider is None or not getattr(provider, "available", True):
            return {
                "status": "UNAVAILABLE",
                "mode": "NO_FORECAST_PROVIDER",
                "data_class": "UNKNOWN",
                "forecast_class": "UNAVAILABLE",
                "rhes_compatible": False,
                "forecast_hours": 0,
                "provider_hour_count": 0,
                "strictly_future_hours": 0,
                "available": False,
                "source": None,
                "live": False,
                "is_live": False,
                "is_cached": False,
                "is_fallback": False,
                "forecast": [],
                "reason": "No forecast provider is configured; historical replay is not presented as a forecast.",
            }
        now_ts = pd.Timestamp(now) if now is not None else pd.Timestamp.now(tz="UTC")
        now_ts = now_ts.tz_localize("UTC") if now_ts.tzinfo is None else now_ts.tz_convert("UTC")

        def response(raw: dict, *, status: str, reason: str,
                     error: str | None = None) -> dict[str, Any]:
            provider_rows = raw.get("forecast") or []
            future_rows, future_count = _future_forecast_rows(provider_rows, now_ts)
            capability = _forecast_capability(future_rows)
            available = bool(capability.get("rhes_compatible")
                             and capability.get("forecast_class") == "FORECAST")
            result = {
                "status": status,
                "mode": "FORECAST_PROVIDER" if status == "LIVE" else "FORECAST_CACHE",
                "data_class": "FORECAST",
                **capability,
                "provider_hour_count": len(provider_rows),
                "strictly_future_hours": future_count,
                "available": available,
                "source": raw.get("provider"),
                "provider_name": raw.get("provider_name"),
                "source_url": raw.get("source_url"),
                "retrieved_at_utc": _iso(raw.get("retrieved_at")),
                "age_seconds": _age_seconds(raw.get("retrieved_at")),
                "live": status == "LIVE",
                "is_live": status == "LIVE",
                "is_cached": status == "CACHED",
                "is_fallback": False,
                "forecast": future_rows,
                "forecast_snapshot_id": (raw.get("forecast_snapshot_id")
                    or forecast_snapshot_id(raw)) if available else None,
                "timezone": raw.get("timezone"),
                "forecast_issue_time_utc": raw.get("forecast_issue_time_utc"),
                "model_metadata": raw.get("model_metadata", {}),
                "provenance": raw.get("provenance", {}),
                "reason": (reason if available else capability.get("forecast_reason", reason)),
            }
            if error:
                result["error"] = error
            return result

        if not refresh:
            cached = provider.cached_forecast()
            if cached is not None:
                cached_result = response(
                    cached, status="CACHED",
                    reason=("Forecast fetch failed; using recent forecast cache."
                            if self._last_forecast_error
                            else "Using the recent Open-Meteo forecast within the configured provider TTL."),
                    error=self._last_forecast_error)
                # Age-valid provider hours can lose the required future horizon
                # at an hour/day boundary. Refill once instead of waiting for
                # the TTL; the failure path still applies TTL and validation.
                if cached_result["available"]:
                    return cached_result

        try:
            raw = provider.fetch_forecast()
            self._last_forecast_error = None
            return response(raw, status="LIVE", reason="Hourly future forecast returned by the configured provider.")
        except Exception as exc:
            self._last_error = f"{type(exc).__name__}: {exc}"
            self._last_forecast_error = self._last_error
            cached = provider.cached_forecast()
            if cached is not None:
                return response(cached, status="CACHED",
                                reason="Forecast fetch failed; using recent forecast cache.",
                                error=self._last_error)
            return {
                "status": "UNAVAILABLE",
                "mode": "FORECAST_PROVIDER_ERROR",
                "data_class": "UNKNOWN",
                "forecast_class": "UNAVAILABLE",
                "rhes_compatible": False,
                "forecast_hours": 0,
                "provider_hour_count": 0,
                "strictly_future_hours": 0,
                "available": False,
                "source": None,
                "live": False,
                "is_live": False,
                "is_cached": False,
                "is_fallback": False,
                "forecast": [],
                "reason": "Forecast fetch failed and no forecast cache is available; historical replay is not presented as a forecast.",
                "error": self._last_error,
            }

    def data_status(self) -> dict[str, Any]:
        coverage = self.historical_provider.coverage()
        live_available = bool(self.live_provider and self.live_provider.available)
        nowcast_available = bool(
            self.nowcast_provider and getattr(self.nowcast_provider, "available", True))
        forecast_available = bool(
            self.forecast_provider and getattr(self.forecast_provider, "available", True))
        current = next(reversed(self._cache.values()), None) if self._cache else None
        status = (current or {}).get("status") or (
            "LIVE" if live_available else ("CACHED" if self.live_provider is None else "FALLBACK")
        )
        return {
            "overall_status": status,
            "environment": {
                "provider": (current or {}).get("source") or self.historical_provider.name,
                "status": status,
                "data_class": (current or {}).get("data_class") or "HISTORICAL",
                "live_available": live_available,
                "credentials_mechanism": (
                    self.live_provider.credentials_mechanism
                    if self.live_provider else None
                ),
                "forecast_available": forecast_available,
                "nowcast_available": nowcast_available,
                "coverage_start_utc": coverage.get("first_utc"),
                "coverage_end_utc": coverage.get("last_utc"),
                "cached_snapshots": len(self._cache),
                "last_error": self._last_error,
            },
            "rhes": {
                "status": "DERIVED",
                "source": "HeatEngine.road_heat",
                "input_provider": (current or {}).get("source") or self.historical_provider.name,
                "refresh_chain": [
                    "AMap current provider -> Open-Meteo model nowcast -> historical fallback",
                    "hourly forecast provider fetch or recent forecast cache",
                    "EnvironmentService normalize",
                    "normalized environmental snapshot",
                    "HeatEngine.apply_environment_snapshot",
                    "HeatEngine.road_heat(timestamp)",
                    "HeatLookup cache invalidation",
                    "frontend heatmap / environment card",
                ],
                "field_policy": "LIVE_DIRECT, HISTORICAL_PROXY, or UNAVAILABLE per field",
            },
            "map": {
                "status": "FROZEN",
                "source": "packaged roads_web.geojson",
                "live_available": False,
            },
            "route": {
                "status": "DERIVED",
                "source": "static RoadGraph + time-dependent RHES lookup",
                "live_available": False,
            },
            "fallback_policy": {
                "provider_hierarchy": ["LIVE", "CACHED", "FALLBACK", "ERROR"],
                "provider_failure": "recent live cache, then model nowcast, then ERA5 historical fallback",
                "ui_must_show": [
                    "status", "source", "observation_time_utc", "retrieved_at_utc",
                    "age_seconds", "fallback_active", "rhes_input_field_status",
                ],
                "never_claim": ["LIVE", "forecast", "street-level observation", "station observation for model nowcast"],
            },
        }
