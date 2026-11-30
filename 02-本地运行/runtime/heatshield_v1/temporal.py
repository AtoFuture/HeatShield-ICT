"""Request-local temporal RHES contexts.

This module supplies weather to the existing HeatEngine.road_heat() formula;
it does not implement a second RHES formula and never extends the historical
weather table by nearest-hour lookup.
"""

from __future__ import annotations

from copy import copy
from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Any

import numpy as np
import pandas as pd

from .common import CFG
from .routing import HeatLookup

FIELDS = ("temperature_c", "humidity_pct", "wind_speed_ms", "solar_radiation_wm2")
BUCKET_MINUTES = int((CFG.get("shade") or {}).get("cache_bucket_minutes", 15))


class TemporalContextError(ValueError):
    """The requested route has no reliable non-historical weather context."""


def _utc(value: Any) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        return ts.tz_localize("UTC")
    return ts.tz_convert("UTC")


def _iso(value: Any) -> str:
    return _utc(value).isoformat()


def _hour(value: Any) -> pd.Timestamp:
    return _utc(value).floor("h")


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if np.isfinite(number) else None


@dataclass(frozen=True)
class TemporalBucket:
    timestamp_utc: str
    values: tuple[tuple[str, float], ...]
    field_sources: tuple[tuple[str, str], ...]

    def value_dict(self) -> dict[str, float]:
        return dict(self.values)

    def source_dict(self) -> dict[str, str]:
        return dict(self.field_sources)


@dataclass(frozen=True)
class TemporalHeatContext:
    mode: str
    departure: str
    valid_from: str
    valid_to: str
    hourly_buckets: tuple[TemporalBucket, ...]
    source_metadata: tuple[tuple[str, Any], ...]
    environment_snapshot_id: str
    heat_basis: str

    @property
    def buckets(self) -> dict[pd.Timestamp, TemporalBucket]:
        return {_utc(bucket.timestamp_utc): bucket for bucket in self.hourly_buckets}

    def bucket_for(self, timestamp: Any) -> TemporalBucket:
        stamp = _utc(timestamp).floor(f"{BUCKET_MINUTES}min")
        bucket = self.buckets.get(stamp)
        if bucket is None:
            raise TemporalContextError(
                f"该出发时间暂无可用环境数据（缺少 {stamp.isoformat()} 环境桶）。")
        return bucket

    def metadata_dict(self) -> dict[str, Any]:
        metadata = dict(self.source_metadata)
        return {
            "mode": self.mode,
            "departure": self.departure,
            "basis": self.heat_basis,
            "valid_range": {"from": self.valid_from, "to": self.valid_to},
            "source_summary": metadata.get("source_summary", []),
            "environment_snapshot_id": self.environment_snapshot_id,
            **({"forecast_input": metadata["forecast_input"]}
               if metadata.get("forecast_input") else {}),
        }


def _snapshot_id(mode: str, departure: pd.Timestamp, buckets: list[TemporalBucket], metadata: dict) -> str:
    canonical = {
        "mode": mode,
        "departure": _iso(departure),
        "buckets": [
            {"timestamp": b.timestamp_utc, "values": dict(b.values), "sources": dict(b.field_sources)}
            for b in buckets
        ],
        "metadata": metadata,
    }
    return "temporal-" + sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()[:20]


def _make_buckets(start: pd.Timestamp, end: pd.Timestamp,
                  hourly: dict[pd.Timestamp, tuple[dict[str, float], dict[str, str]]],
                  *, mode: str, departure: pd.Timestamp, metadata: dict) -> TemporalHeatContext:
    if start > end:
        raise TemporalContextError("该出发时间暂无可用环境数据。")
    stamps = pd.date_range(start, end, freq=f"{BUCKET_MINUTES}min", tz="UTC")
    buckets: list[TemporalBucket] = []
    for stamp in stamps:
        hour = stamp.floor("h")
        row = hourly.get(hour)
        if row is None:
            raise TemporalContextError(
                f"该出发时间暂无可用环境数据（缺少 {hour.isoformat()} 小时环境输入）。")
        values, sources = row
        if any(_finite(values.get(field)) is None for field in FIELDS):
            raise TemporalContextError("该出发时间暂无可用环境数据（RHES 输入字段不完整）。")
        buckets.append(TemporalBucket(
            timestamp_utc=stamp.isoformat(),
            values=tuple((field, float(values[field])) for field in FIELDS),
            field_sources=tuple((field, str(sources[field])) for field in FIELDS),
        ))
    source_summary = sorted({source for bucket in buckets for source in bucket.source_dict().values()})
    metadata = dict(metadata)
    metadata["source_summary"] = source_summary
    basis = {"CURRENT": "CURRENT_DERIVED", "FORECAST": "FORECAST_DERIVED", "HISTORICAL": "HISTORICAL_DERIVED"}[mode]
    snapshot_id = _snapshot_id(mode, departure, buckets, metadata)
    return TemporalHeatContext(
        mode=mode,
        departure=_iso(departure),
        valid_from=buckets[0].timestamp_utc,
        valid_to=buckets[-1].timestamp_utc,
        hourly_buckets=tuple(buckets),
        source_metadata=tuple(sorted(metadata.items(), key=lambda item: item[0])),
        environment_snapshot_id=snapshot_id,
        heat_basis=basis,
    )


def _forecast_hourly(forecast: dict, *, after: pd.Timestamp | None = None
                    ) -> dict[pd.Timestamp, tuple[dict[str, float], dict[str, str]]]:
    if not forecast or not forecast.get("available") or not forecast.get("rhes_compatible"):
        return {}
    out = {}
    for row in forecast.get("forecast") or []:
        exact_stamp = _utc(row.get("timestamp_utc"))
        if after is not None and exact_stamp <= _utc(after):
            continue
        stamp = exact_stamp.floor("h")
        values = {field: _finite(row.get(field)) for field in FIELDS}
        if any(value is None for value in values.values()):
            continue
        source = dict(row.get("field_provenance") or {})
        out[stamp] = (values, {field: "OPEN_METEO_FORECAST" for field in FIELDS})
    return out


def _forecast_input(forecast: dict, hourly: dict) -> dict:
    """Describe the exact provider revision consumed by temporal RHES."""
    if not hourly:
        return {}
    return {
        "snapshot_id": forecast.get("forecast_snapshot_id"),
        "provider": forecast.get("source"),
        "data_class": "FORECAST",
        "status": forecast.get("status"),
        "retrieved_at_utc": forecast.get("retrieved_at_utc"),
        "issue_time_utc": forecast.get("forecast_issue_time_utc"),
        "valid_range": {"from": min(hourly).isoformat(), "to": max(hourly).isoformat()},
        "recovery": "RECENT_CACHE_AFTER_FAILURE" if forecast.get("is_cached") and forecast.get("error")
                    else "RECENT_CACHE" if forecast.get("is_cached") else "PROVIDER",
    }


def _current_hourly(service, departure: pd.Timestamp, *, refresh: bool = True
                    ) -> tuple[dict[pd.Timestamp, tuple[dict[str, float], dict[str, str]]], dict, dict]:
    """Build a current bucket without accepting historical proxy wind/solar."""
    base = service.current(departure, refresh=refresh, mode="live")
    nowcast = None
    provider = getattr(service, "nowcast_provider", None)
    if str(base.get("provider_class")) == "MODEL_NOWCAST":
        nowcast = {
            "temperature_c": base.get("temperature_c"),
            "relative_humidity_pct": base.get("humidity_pct"),
            "wind_speed_m_s": base.get("wind_speed_ms"),
            "solar_radiation_wm2": base.get("solar_radiation_wm2"),
            "field_provenance": base.get("rhes_input_field_status") or {},
        }
    elif provider is not None and getattr(provider, "available", True):
        try:
            nowcast = provider.cached_current() if not refresh else None
            if nowcast is None:
                nowcast = provider.fetch_current()
        except Exception:
            nowcast = provider.cached_current()
    if str(base.get("source")) == "amap_weather_live" and nowcast:
        values = {
            "temperature_c": base.get("temperature_c"),
            "humidity_pct": base.get("humidity_pct"),
            "wind_speed_ms": nowcast.get("wind_speed_m_s"),
            "solar_radiation_wm2": nowcast.get("solar_radiation_wm2"),
        }
        amap_label = "AMAP_CURRENT" if base.get("status") == "LIVE" else "AMAP_CURRENT_CACHE"
        sources = {
            "temperature_c": amap_label,
            "humidity_pct": amap_label,
            "wind_speed_ms": "OPEN_METEO_MODEL_NOWCAST",
            "solar_radiation_wm2": "OPEN_METEO_MODEL_NOWCAST",
        }
    elif nowcast:
        values = {
            "temperature_c": nowcast.get("temperature_c"),
            "humidity_pct": nowcast.get("relative_humidity_pct"),
            "wind_speed_ms": nowcast.get("wind_speed_m_s"),
            "solar_radiation_wm2": nowcast.get("solar_radiation_wm2"),
        }
        sources = {field: "OPEN_METEO_MODEL_NOWCAST" for field in FIELDS}
    else:
        raise TemporalContextError("该出发时间暂无可用环境数据（当前风速/太阳辐射模型输入不可用）。")
    if any(_finite(values.get(field)) is None for field in FIELDS):
        raise TemporalContextError("该出发时间暂无可用环境数据（当前 RHES 输入字段不完整）。")
    display = dict(base)
    display.update({
        "temperature_c": values["temperature_c"],
        "humidity_pct": values["humidity_pct"],
        "wind_speed_ms": values["wind_speed_ms"],
        "solar_radiation_wm2": values["solar_radiation_wm2"],
        "status": "LIVE" if base.get("status") == "LIVE" else base.get("status", "CACHED"),
        "mode": "CURRENT_DERIVED",
        "heat_basis": "CURRENT_DERIVED",
        "rhes_input_field_status": sources,
        "environment_sources": sorted(set(sources.values())),
        "rhes_input": {
            "temperature_c": values["temperature_c"],
            "humidity_pct": values["humidity_pct"],
            "wind_speed_ms": values["wind_speed_ms"],
            "solar_radiation_wm2": values["solar_radiation_wm2"],
            "source": "temporal_current_context",
            "status": "CURRENT_DERIVED",
            "observed_at_utc": base.get("observation_time_utc"),
            "field_provenance": sources,
        },
        "resolution_note": "AMap temperature/humidity/condition are direct observations; Open-Meteo model nowcast supplies missing current RHES fields. Historical weather is not used as CURRENT RHES input.",
        "status_note": "CURRENT RHES is derived from current observation/model inputs; it is not a street-level measurement.",
    })
    return {_hour(departure): (values, sources)}, display, {"source_summary": sorted(set(sources.values()))}


def build_temporal_context(engine, service, departure: Any, *, now: Any | None = None,
                           refresh: bool = True,
                           require_forecast: bool = False) -> tuple[TemporalHeatContext, dict]:
    departure_ts = _utc(departure)
    now_ts = _utc(now or pd.Timestamp.now(tz="UTC"))
    current_window = (not require_forecast
                      and now_ts - pd.Timedelta(minutes=15) <= departure_ts <= now_ts + pd.Timedelta(minutes=15))
    historical_hours = {_utc(ts).floor("h") for ts in engine.weather_ts}
    if (not current_window and departure_ts.floor("h") in historical_hours
            and departure_ts <= max(_utc(ts) for ts in engine.weather_ts)):
        return _historical_context(engine, departure_ts), {}

    forecast_payload = service.forecast(refresh=refresh)
    forecast_hourly = _forecast_hourly(forecast_payload, after=now_ts)
    forecast_input = _forecast_input(forecast_payload, forecast_hourly)
    if current_window:
        current_hourly, display, current_metadata = _current_hourly(
            service, departure_ts, refresh=refresh)
        merged = dict(forecast_hourly)
        merged.update(current_hourly)
        end = max(merged) if merged else _hour(departure_ts)
        context = _make_buckets(_hour(departure_ts), end, merged, mode="CURRENT", departure=departure_ts,
                                metadata={"environment_snapshot": display.get("retrieved_at_utc"), **current_metadata,
                                          "forecast_provider": forecast_payload.get("source"),
                                          "forecast_retrieved_at_utc": forecast_payload.get("retrieved_at_utc"),
                                          "forecast_issue_time_utc": forecast_payload.get("forecast_issue_time_utc"),
                                          "forecast_input": forecast_input})
        display["temporal_context"] = context.metadata_dict()
        return context, display

    if forecast_hourly:
        first, last = min(forecast_hourly), max(forecast_hourly)
        if first <= _hour(departure_ts) <= last:
            context = _make_buckets(_hour(departure_ts), last, forecast_hourly, mode="FORECAST",
                                    departure=departure_ts,
                                    metadata={"forecast_provider": forecast_payload.get("source"),
                                              "forecast_retrieved_at_utc": forecast_payload.get("retrieved_at_utc"),
                                              "forecast_issue_time_utc": forecast_payload.get("forecast_issue_time_utc"),
                                              "forecast_input": forecast_input})
            return context, {"status": forecast_payload.get("status"), "mode": "FORECAST_PROVIDER",
                             "source": forecast_payload.get("source"),
                             "heat_basis": "FORECAST_DERIVED", "environment_sources": ["OPEN_METEO_FORECAST"],
                             "temperature_c": None, "humidity_pct": None, "wind_speed_ms": None,
                             "solar_radiation_wm2": None, "temporal_context": context.metadata_dict()}
    raise TemporalContextError("该出发时间暂无可用环境数据。")


def _historical_context(engine, departure: pd.Timestamp) -> TemporalHeatContext:
    first = _hour(departure)
    bucket = TemporalBucket(
        timestamp_utc=first.isoformat(),
        values=tuple((field, 0.0) for field in FIELDS),
        field_sources=tuple((field, "ERA5_LAND_HISTORICAL") for field in FIELDS),
    )
    metadata = {"source_summary": ["ERA5_LAND_HISTORICAL"], "historical_engine": "packaged_weather_hourly.parquet"}
    return TemporalHeatContext("HISTORICAL", _iso(departure), first.isoformat(), first.isoformat(),
                               (bucket,), tuple(sorted(metadata.items())),
                               _snapshot_id("HISTORICAL", departure, [bucket], metadata), "HISTORICAL_DERIVED")


def temporal_engine(engine, context: TemporalHeatContext):
    """Shallow-copy frozen spatial assets and replace only request weather."""
    view = copy(engine)
    template_ts = pd.Timestamp(engine.weather_ts[0])
    template = engine.weather[engine.weather["timestamp"] == template_ts].copy()
    frames = []
    for bucket in context.hourly_buckets:
        frame = template.copy()
        stamp = _utc(bucket.timestamp_utc).tz_localize(None)
        frame["timestamp"] = stamp
        values = bucket.value_dict()
        for source, target in {
            "temperature_c": "air_temperature_c",
            "humidity_pct": "relative_humidity_pct",
            "wind_speed_ms": "wind_speed_ms",
            "solar_radiation_wm2": "solar_radiation_wm2",
        }.items():
            frame[target] = float(values[source])
        frames.append(frame)
    view.weather = pd.concat(frames, ignore_index=True)
    view.weather_ts = np.array(sorted({pd.Timestamp(frame) for frame in view.weather["timestamp"].unique()}), dtype="datetime64[ns]")
    view._ts_index = {pd.Timestamp(ts): index for index, ts in enumerate(view.weather_ts)}
    view._grid = view.weather.set_index(["timestamp", "glon", "glat"])
    return view


class TemporalHeatLookup(HeatLookup):
    """HeatLookup bound to one immutable context and one request."""

    def __init__(self, engine, context: TemporalHeatContext):
        super().__init__(engine)
        self.base_engine = engine
        self.context = context

    def rhes_map(self, ts) -> dict[str, float]:
        bucket = self.context.bucket_for(ts)
        key = bucket.timestamp_utc
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            self.hits += 1
            return cached
        self.misses += 1
        # Materialize one exact request bucket at a time. A full forecast can
        # span hundreds of 15-minute buckets; materializing all of them would
        # copy the 18k-road frame unnecessarily and is not a semantic change.
        single = TemporalHeatContext(
            self.context.mode, self.context.departure, bucket.timestamp_utc,
            bucket.timestamp_utc, (bucket,), self.context.source_metadata,
            self.context.environment_snapshot_id, self.context.heat_basis)
        frame = temporal_engine(self.base_engine, single).road_heat(_utc(bucket.timestamp_utc))
        result = dict(zip(frame.road_id.to_numpy(), frame.rhes.to_numpy(dtype=float)))
        self._cache[key] = result
        while len(self._cache) > self.max_buckets:
            self._cache.popitem(last=False)
        return result
