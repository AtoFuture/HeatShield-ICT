"""Forecast-to-RHES adapter for the existing frozen HeatEngine pipeline.

This module does not implement a second heat or recommendation algorithm. It
normalizes provider forecast rows into the same weather-table shape consumed by
``HeatEngine.road_heat`` and then delegates RHES calculation to that existing
engine. The Batch2 ``recommend_work_windows`` function remains the only window
selection engine.
"""

from __future__ import annotations

from copy import copy
from typing import Any

import numpy as np
import pandas as pd

from .work_planning import WorkPlanningError
from .release_profile import is_public_profile, profile_contract


FORECAST_FIELD_NAMES = (
    "temperature_c", "humidity_pct", "wind_speed_ms", "solar_radiation_wm2",
)
FORECAST_TO_ENGINE_FIELDS = {
    "temperature_c": "air_temperature_c",
    "humidity_pct": "relative_humidity_pct",
    "wind_speed_ms": "wind_speed_ms",
    "solar_radiation_wm2": "solar_radiation_wm2",
}


def _utc_naive(value: Any) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    else:
        ts = ts.tz_convert("UTC")
    return ts.tz_localize(None)


def _local_date(value: Any, timezone: str) -> str:
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return ts.tz_convert(timezone).strftime("%Y-%m-%d")


def _forecast_engine(engine, rows: list[dict[str, Any]]):
    """Create a shallow engine view with forecast weather and frozen assets."""
    template_ts = pd.Timestamp(engine.weather_ts[0])
    template = engine.weather[engine.weather["timestamp"] == template_ts].copy()
    if template.empty:
        raise WorkPlanningError("the frozen RHES weather grid is unavailable")
    frames = []
    for row in rows:
        ts = _utc_naive(row["timestamp_utc"])
        frame = template.copy()
        frame["timestamp"] = ts
        for source, target in FORECAST_TO_ENGINE_FIELDS.items():
            frame[target] = float(row[source])
        frames.append(frame)
    view = copy(engine)
    view.weather = pd.concat(frames, ignore_index=True)
    view.weather_ts = np.array(sorted({_utc_naive(row["timestamp_utc"]) for row in rows}),
                               dtype="datetime64[ns]")
    view._ts_index = {pd.Timestamp(ts): index for index, ts in enumerate(view.weather_ts)}
    return view


def build_forecast_rhes_profile(engine, forecast_rows: list[dict[str, Any]],
                                task_date: str, *, timezone: str = "Asia/Shanghai",
                                include_shadow: bool = True,
                                after: Any | None = None) -> tuple[list[dict], dict]:
    """Compute a forecast RHES profile, excluding elapsed hours for today's plan."""
    after_utc = _utc_naive(after) if after is not None else None
    selected = [
        row for row in forecast_rows
        if isinstance(row, dict)
        and _local_date(row.get("timestamp_utc"), timezone) == str(task_date)
        and (after_utc is None or _utc_naive(row.get("timestamp_utc")) > after_utc)
    ]
    selected.sort(key=lambda row: _utc_naive(row["timestamp_utc"]))
    if not selected:
        raise WorkPlanningError(
            f"no strictly future hourly forecast covers {task_date}")
    stamps = [_utc_naive(row["timestamp_utc"]) for row in selected]
    if len(set(stamps)) != len(stamps):
        raise WorkPlanningError("forecast contains duplicate hourly timestamps")
    gaps = pd.Series(sorted(stamps)).diff().dropna()
    if not gaps.empty and not bool((gaps == pd.Timedelta(hours=1)).all()):
        raise WorkPlanningError("forecast local-day rows are not a contiguous hourly series")

    view = _forecast_engine(engine, selected)
    profile: list[dict[str, Any]] = []
    for row in selected:
        timestamp = _utc_naive(row["timestamp_utc"])
        result = view.road_heat(timestamp, include_shadow=include_shadow)
        values = pd.to_numeric(result["rhes"], errors="coerce").dropna()
        if values.empty:
            raise WorkPlanningError(
                f"forecast RHES is unavailable for {row['timestamp_utc']}")
        local = timestamp.tz_localize("UTC").tz_convert(timezone)
        field_provenance = dict(row.get("field_provenance") or {})
        field_provenance.update({
            "urban_morphology": "REAL_STATIC",
            "spatial_thermal_modifier": "REAL_STATIC",
            "rhes": "FORECAST_DERIVED",
        })
        if is_public_profile(engine.cfg):
            field_provenance.update({"spatial_thermal_modifier": "UNAVAILABLE",
                                     "building_shadow": "UNAVAILABLE",
                                     "urban_morphology": "WORLDCOVER_2021_2D_TREE_COVER",
                                     "thermal_profile": "public_baseline_v1"})
        profile.append({
            "timestamp_utc": timestamp.tz_localize("UTC").isoformat(),
            "local_time": local.strftime("%Y-%m-%d %H:%M"),
            "minute_of_day": local.hour * 60 + local.minute,
            "mean_rhes": round(float(values.mean()), 3),
            "forecast_rhes": round(float(values.mean()), 3),
            "peak_rhes": round(float(values.max()), 3),
            "mean_temperature_c": row.get("temperature_c"),
            "mean_humidity_pct": row.get("humidity_pct"),
            "wind_speed_ms": row.get("wind_speed_ms"),
            "solar_radiation_wm2": row.get("solar_radiation_wm2"),
            "environment_status": "LIVE_FORECAST",
            "environment_state": "FORECAST",
            "source": "open_meteo_forecast",
            "field_provenance": field_provenance,
            "source_resolution": "1h",
            "planning_resolution": "30min",
            "interpolation_method": "linear_between_hourly_forecast_rhes",
        })
    provenance = {
        "state": "FORECAST",
        "source": "open_meteo_forecast",
        "provider_name": "Open-Meteo Forecast API",
        "data_class": "FORECAST",
        "forecast_class": "FORECAST",
        "forecast_provenance_class": "FORECAST_MODEL",
        "is_live": False,
        "used_for_recommendation": True,
        "date_local": str(task_date),
        "n_hours": len(profile),
        "source_resolution": "1h",
        "planning_resolution": "30min",
        "interpolation_method": "linear_between_hourly_forecast_rhes",
        "fields": {
            "temperature_c": "FORECAST_MODEL",
            "humidity_pct": "FORECAST_MODEL",
            "wind_speed_ms": "FORECAST_MODEL",
            "solar_radiation_wm2": "FORECAST_MODEL",
            "urban_morphology": "REAL_STATIC",
            "rhes": "FORECAST_DERIVED",
        },
        "note": (
            "Future hourly weather drives RHES; frozen static spatial features "
            "remain explicit REAL_STATIC inputs."
        ),
    }
    if is_public_profile(engine.cfg):
        provenance.update({"runtime_profile": "public_baseline_v1", "profile_contract": profile_contract(),
                           "note": profile_contract()["scientific_boundary"]})
        provenance["fields"].update({"spatial_thermal_modifier": "UNAVAILABLE",
            "building_shadow": "UNAVAILABLE", "urban_morphology": "WORLDCOVER_2021_2D_TREE_COVER"})
    return profile, provenance
