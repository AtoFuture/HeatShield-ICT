"""HeatShield Hangzhou v1 — FastAPI backend.

Serves the map, the road-detail contract, routing, scheduling and the model
report. Every payload that carries a heat number carries the RHES disclaimer
with it, and the string "WBGT" appears in this API only inside that disclaimer
and in the scientific-safety guard.

This module reads the v1 artifacts with pandas and the standard library only.
It used to open by naming DuckDB and PyArrow as optional accelerators that are
"used when importable"; no code in this repository has ever imported duckdb, so
the sentence described a design that was never built. It is gone rather than
implemented, because the artifacts are small and pandas is not the bottleneck.
README.md §10.12 第 19 条.
"""

from __future__ import annotations

import asyncio
import json
import hashlib
import html
import ipaddress
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import date as date_type, datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo
from uuid import uuid4

import numpy as np
import pandas as pd
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from heatshield_v1.common import CFG, paths, write_json  # noqa: E402
from heatshield_v1.release_profile import (  # noqa: E402
    PublicBaselineInputError, is_public_profile, profile_contract)
from heatshield_v1.environment import EnvironmentService  # noqa: E402
from heatshield_v1.forecast_planning import (  # noqa: E402
    build_forecast_rhes_profile)
from heatshield_v1.huawei_cloud import cloud_status_payload  # noqa: E402
from heatshield_v1.heat_engine import (  # noqa: E402
    DISCLAIMER, RENAMED_PRESETS, HeatEngine)
from heatshield_v1.route_cache import RedisRouteCache  # noqa: E402
from heatshield_v1.routing import HeatLookup, RoadGraph, pareto_routes, route  # noqa: E402
from heatshield_v1.temporal import (  # noqa: E402
    TemporalContextError, TemporalHeatLookup, build_temporal_context)
from heatshield_v1.business_loop import run_business_loop  # noqa: E402
from heatshield_v1.stations import StationRepository  # noqa: E402
from heatshield_v1.station_geometry import gcj02_to_wgs84  # noqa: E402
from heatshield_v1.verified_data import (  # noqa: E402
    load_regulation_profile,
    load_station_metadata,
    load_station_snapshot,
    regulation_path,
    station_snapshot_path,
)
from heatshield_v1.scheduler import (  # noqa: E402
    Solver, load_scenario, solve_budget_seconds)
from heatshield_v1.schedule_jobs import ScheduleJobs  # noqa: E402
from heatshield_v1.work_planning import (  # noqa: E402
    WorkPlanningError, recommend_work_windows)
from heatshield_v1.integrated_planning import (  # noqa: E402
    build_regulation_plan,
    build_rest_plan,
    compute_route_plan,
    local_start_utc,
    recommend_route_stations,
)

_ROUTE_CACHE = RedisRouteCache(ROOT / "release_manifest.json")

app = FastAPI(title="HeatShield Hangzhou v1", version="1.0.0",
              description=("Relative Heat Exposure Score (RHES) demo API. "
                           "RHES is a decision-support proxy, not WBGT."))
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1024)


@app.middleware("http")
async def _revalidate_frontend_assets(request: Request, call_next):
    response = await call_next(request)
    p = request.url.path
    if not p.startswith(("/api/", "/tile/", "/vendor/")):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

P = paths()
_STATE: dict = {}

# The RHES value at which a road is counted as "high exposure" for the KPI card
# and the Overview thermal panel. This is a *display* threshold and nothing more
# - RHES is a 0-100 relative score with no absolute meaning, so there is no
# value of it that is medically or occupationally "high". It is named here
# because it was written out three times (the count in `_kpi_at`, the field the
# frontend reads, and that field's own `reading` prose) and the frontend had a
# fourth copy baked into its markup, which is how a display threshold starts
# disagreeing with itself.
HIGH_EXPOSURE_RHES = 70.0

# schedule_v2 is CPU-bound and uses one shared Solver. Rejecting an overlapping
# request is safer than letting several browser tabs saturate the same process
# and turning a normally sub-minute demo into an apparently hung request.
_SCHEDULE_V2_LOCK = threading.Lock()
_SCHEDULE_JOBS = ScheduleJobs(_SCHEDULE_V2_LOCK)
_DAILY_PLAN_LOCK = threading.RLock()
_RUNTIME_DATA_DIR = Path(os.environ.get(
    "HEATSHIELD_RUNTIME_DATA_DIR", str(CFG.get("public_runtime_state_dir", ROOT / "runtime_data")),
)).expanduser().resolve()
_DAILY_PLAN_STATE_PATH = _RUNTIME_DATA_DIR / "daily_plan_state.json"
_DAILY_PLAN_RUNS: dict[str, dict] = {}
_DAILY_PLAN_OBSERVED_TASK_IDS: list[str] | None = None
_DAILY_PLAN_OBSERVED_TASK_IDS_BY_SCENARIO: dict[str, list[str]] = {}
_DAILY_PLAN_RUN_TTL_SECONDS = 30 * 60
_SUPERVISOR_SCENARIO_DIR = ROOT / "demo" / "supervisor_scenarios"
_TODAY_DEMO_SCENARIO_DIR = _RUNTIME_DATA_DIR / "today_demo_scenarios"
_TODAY_DEMO_SCENARIO_RE = re.compile(r"today_demo_(\d{8})\Z")
_TODAY_DEMO_SOURCE_ID = "xiasha_sanitation_midday_v1"
_DEMO_PRESETS: dict[str, dict] = {
    "midday_6": {
        "preset_id": "midday_6",
        "source_scenario_id": "xiasha_sanitation_midday_v1",
        "title": "午间高温错峰巡检（6 站标准场景）",
        "badge": "单人错峰 −6.5%",
        "shift": "13:00–18:30",
        "recommended_workers": 1,
        "task_count": 6,
        "summary": "正午 13:00 出发，自动先巡 3 条高树冠林荫路、傍晚再巡 3 条开阔干道，展示时变错峰避晒收益。",
    },
    "multicrew_10": {
        "preset_id": "multicrew_10",
        "source_scenario_id": "xiasha_multicrew_10tasks_v1",
        "title": "大范围多班组高压协同（10 站密集场景）",
        "badge": "双人零违约 −12.3%",
        "shift": "13:00–17:45",
        "recommended_workers": 2,
        "task_count": 10,
        "summary": "10 处具名街区密集工单，单人超时违约 3 项，切换 2~3 人协同后 10/10 准点完单且总暴露下降 12.3%~14.0%。",
    },
    "sunset_6": {
        "preset_id": "sunset_6",
        "source_scenario_id": "xiasha_sunset_transition_v1",
        "title": "傍晚退温过渡巡检（6 站辐射衰减）",
        "badge": "辐射衰减收敛",
        "shift": "15:30–20:00",
        "recommended_workers": 1,
        "task_count": 6,
        "summary": "午后 15:30 至入夜过渡工况，验证太阳高度角降低、辐射衰减后低热路线与最快路线平滑收敛。",
    },
}
_LEGACY_TODAY_DEMO_SOURCES = {
    "xiasha_sanitation_evening_v1",
    "oct02_2026_six_task_scenario",
    "xiasha_multicrew_10tasks_v1",
    "xiasha_sunset_transition_v1",
}
_ACTIVE_TODAY_DEMO_ID: str | None = None
_ACTIVE_TODAY_DEMO_LOCK = threading.Lock()
_CITYWIDE_CONTEXT_CACHE: dict[tuple[str, str], tuple[float, object, dict]] = {}
_CITYWIDE_CONTEXT_LOCK = threading.RLock()
_EVENT_LOCK = threading.Lock()
_EVENT_SEQ = 0
_EVENT_HISTORY: list[dict] = []
_SERVER_SHUTTING_DOWN = False


def _publish_realtime_event(event_type: str, **data) -> dict:
    global _EVENT_SEQ
    with _EVENT_LOCK:
        _EVENT_SEQ += 1
        evt = {
            "seq": _EVENT_SEQ,
            "type": event_type,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            **data,
        }
        _EVENT_HISTORY.append(evt)
        if len(_EVENT_HISTORY) > 64:
            del _EVENT_HISTORY[:-64]
        return evt


@app.get("/api/events/poll")
def api_events_poll(since: int = Query(0, ge=0)):
    with _EVENT_LOCK:
        events = [e for e in _EVENT_HISTORY if int(e["seq"]) > int(since)]
        seq = _EVENT_SEQ
    resp = _ok({"seq": seq, "events": events})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/api/events")
async def api_events_stream(request: Request, since: int = Query(0, ge=0)):
    async def _stream():
        cursor = int(since)
        with _EVENT_LOCK:
            cursor = max(cursor, _EVENT_SEQ)
        yield f"event: ready\ndata: {json.dumps({'seq': cursor})}\n\n"
        ticks = 0
        while not _SERVER_SHUTTING_DOWN:
            if await request.is_disconnected():
                break
            with _EVENT_LOCK:
                pending = [e for e in _EVENT_HISTORY if int(e["seq"]) > cursor]
            for evt in pending:
                cursor = int(evt["seq"])
                yield f"id: {cursor}\nevent: update\ndata: {json.dumps(evt, ensure_ascii=False)}\n\n"
            await asyncio.sleep(0.45)
            ticks += 1
            if ticks >= 30:
                ticks = 0
                yield ": keepalive\n\n"

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def state() -> dict:
    """Lazy singletons — the graph and the engine are expensive to build."""
    if not _STATE:
        t0 = time.time()
        _STATE["engine"] = HeatEngine()
        _STATE["graph"] = RoadGraph()
        _STATE["heat"] = HeatLookup(_STATE["engine"])
        _STATE["environment"] = EnvironmentService(
            provider=_STATE["engine"].weather_provider)
        _STATE["solver"] = Solver(graph=_STATE["graph"], heat=_STATE["heat"])
        _STATE["boot_seconds"] = round(time.time() - t0, 1)
    return _STATE


@app.on_event("startup")
def _warm():
    try:
        s = state()
        try:
            n_seg = int(s["graph"].n_raw_segments)
            t_base = pd.Timestamp("2026-07-20T05:00:00Z")
            for k in range(23):
                s["heat"].bucket_floor_rhes(t_base + pd.Timedelta(minutes=15 * k), n_seg)
        except Exception:
            pass
        # A real, forced provider refresh on each cold backend start. Provider
        # failures remain an explicit runtime state and do not hide readiness
        # of the non-weather APIs or trigger a historical CURRENT fallback.
        try:
            _citywide_temporal_context("CURRENT", None, refresh=True)
        except Exception as exc:
            _STATE["startup_environment_refresh"] = {
                "status": "UNAVAILABLE", "reason_code": type(exc).__name__}
    except Exception as e:  # surfaced by /api/health rather than crashing boot
        _STATE["boot_error"] = f"{type(e).__name__}: {e}"


def _finite(obj):
    """Replace non-finite floats with None, recursively.

    JSON has no NaN or Infinity. `JSONResponse` renders with
    `json.dumps(..., allow_nan=False)`, so a single NaN *anywhere* in a payload
    turns a computation that succeeded into

        ValueError: Out of range float values are not JSON compliant: nan
        → HTTP 500, empty body

    which is the worst shape a failure can take here: the work was done, the
    numbers were real, and all the client learns is that something went wrong.
    It is also unreachable by reading the route code — the NaN came from
    `mean_rhes` over an *empty* edge list, which only happens when origin and
    destination resolve to the same graph node.

    A null is the honest rendering: the statistic was not defined for this
    request. The frontend already prints `—` for null. `api_route` refuses the
    degenerate request in words (see below); this is the backstop that keeps any
    *other* undefined statistic from becoming a 500.
    """
    if isinstance(obj, dict):
        return {k: _finite(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_finite(v) for v in obj]
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    return obj


def _ok(payload: dict) -> JSONResponse:
    payload.setdefault("disclaimer", DISCLAIMER)
    if is_public_profile(CFG):
        payload["runtime_profile"] = CFG["release_profile"]
        payload["profile_contract"] = profile_contract()
    return JSONResponse(_finite(payload))


@app.exception_handler(PublicBaselineInputError)
async def public_baseline_input_error(_request: Request, exc: PublicBaselineInputError):
    return JSONResponse(status_code=503, content={
        "status": "UNAVAILABLE", "reason_code": "PUBLIC_BASELINE_MISSING_WEATHER_INPUT",
        "detail": "当前热环境输入不完整，暂不可计算暴露；请刷新或选择有完整记录的时间。",
        "runtime_profile": "public_baseline_v1", "profile_contract": profile_contract(),
        "disclaimer": DISCLAIMER,
    })


# The two free-form name parameters a caller can type into a URL or a request
# body, checked at the boundary rather than trusted to the layers below.
#
# Both were reachable with a value neither layer recognised, and both failed in
# a way worse than an error:
#
#   preset  `?preset=heatshield_balanced` — a *scheduling* method name, not an
#           RHES preset — reached `HeatEngine.effective_weights`, hit
#           `self.cfg["rhes"]["presets"][preset]` and returned HTTP 500 with a
#           `KeyError` traceback. The caller's typo should read as the caller's
#           mistake and say which names exist.
#
#   method  an unknown name fell through `Solver.solve`'s `if/elif/else` to the
#           heatshield_balanced branch — but line 620 still wrote the *requested*
#           string into `res["method"]`. The response named a method it had not
#           run. A silent wrong answer is worse than a 400.
#
# Both names are read at request time so a config reload is picked up, and both
# are resolved in one place so `/api/heatmap` and `/api/roads/{id}` cannot drift
# apart on what they accept.
def _check_preset(preset: str | None) -> str | None:
    valid = tuple(CFG["rhes"]["presets"])
    if preset is not None and preset not in valid and preset not in RENAMED_PRESETS:
        raise HTTPException(status_code=400,
                            detail=f"unknown preset {preset!r}; valid: {', '.join(valid)}")
    return preset


_SCHEDULE_METHODS = ("nearest_neighbour", "tsp_distance",
                     "heatshield_balanced", "heatshield_exposure")


def _check_method(method: str) -> str:
    if method not in _SCHEDULE_METHODS:
        raise HTTPException(status_code=400,
                            detail=f"unknown method {method!r}; "
                                   f"valid: {', '.join(_SCHEDULE_METHODS)}")
    return method


# Three more caller-supplied values reach the same boundary, and none of them
# was checked. Fixing the two above without these three would have been fixing
# the examples rather than the class.
#
#   scenario_id  concatenated straight into a path. `../../artifacts/v1/run_all_summary`
#                resolved to a real file outside `demo/scenarios/`, `_scenario_path`
#                found it with `.exists()` and handed it to `load_scenario`, which
#                then failed on the missing keys as HTTP 500. Of the three names
#                the API accepts, this is the only one that touches the filesystem.
#
#   ts           a *required* query parameter on `/api/heatmap` and
#                `/api/roads/{id}`. Every malformed value — `banana`, the empty
#                string, `2026-13-45T99:99:99`, a `+99:00` offset — came back as
#                HTTP 500 from `pd.Timestamp`'s `DateParseError`, which nothing
#                between here and the client catches. And `ts=1900-01-01` was
#                *accepted*: the macro/spatial/solar terms are analytic, so the
#                engine will happily produce a confident RHES field for a date it
#                has no data for. Both directions are wrong, so this checks
#                parseability *and* the modelled window.
#
#   lambda_heat  scales the exposure term of the edge cost, `tm * (1 + lambda *
#                r_eff / 100)`. Below zero it is not merely a wrong answer, it
#                is an unpredictable one, and the reason is the A* heuristic
#                rather than negative edge costs. `_h` is straight-line walking
#                time and states its own precondition -- "any path costs at
#                least its own walking time, *and the heat term is
#                non-negative*". The heat term is `lambda * expo / 100`, so that
#                holds exactly when `lambda >= 0`. Below it `_h` is no longer
#                admissible and the search stops settling nodes in cost order.
#
#                An earlier version of this comment blamed "negative edge
#                costs" and drew the boundary there. Measured on this graph at
#                one fixed departure time, that is wrong in the direction that
#                makes the problem sound smaller than it is:
#
#                  lambda=+1.0   no negative edge    0.35 s
#                  lambda=-1.0   no negative edge    25.9 s   <- 74x slower with
#                                                              zero negative
#                                                              edges anywhere
#                  lambda=-2.0   no negative edge     0.96 s  <- faster than +1
#                  lambda=-3.0   negative edges       >60 s
#
#                Slow, fast and never-returning all coexist below zero, and
#                nothing about the input says which one a caller gets. The
#                scheduler amplifies it, since one solve calls `route` many
#                times: scenario_a_6tasks at lambda=0 returns in 11.1 s; at
#                lambda=-1 it had not returned after 300 s. Every value the
#                project itself uses is >= 0 (`config.yaml` sweeps
#                [0.0 .. 5.0]), so this only ever rejects a value a caller
#                invented.
def _modelled_window() -> tuple[pd.Timestamp, pd.Timestamp]:
    """The span the heat field is defined on, taken from the engine itself.

    Read per request rather than hard-coded, so it stays true if the weather
    window changes and nobody remembers to update a constant.
    """
    ts = state()["engine"].weather_ts
    lo, hi = pd.Timestamp(min(ts)), pd.Timestamp(max(ts))
    lo = lo.tz_localize("UTC") if lo.tzinfo is None else lo.tz_convert("UTC")
    hi = hi.tz_localize("UTC") if hi.tzinfo is None else hi.tz_convert("UTC")
    return lo, hi


def _check_ts(ts: str) -> pd.Timestamp:
    try:
        t = pd.Timestamp(ts)
    except (ValueError, TypeError) as e:
        raise HTTPException(status_code=400,
                            detail=f"unparseable ts {ts!r}: {e}") from None
    t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
    lo, hi = _modelled_window()
    if not (lo <= t <= hi):
        raise HTTPException(
            status_code=400,
            detail=(f"ts {t.isoformat()} is outside the modelled window "
                    f"{lo.isoformat()} .. {hi.isoformat()}; RHES is only defined "
                    f"inside it. Extrapolating past it would return a number the "
                    f"data does not support."))
    return t


def _check_lambda(lam: float | None) -> float | None:
    if lam is None:
        return None
    if not np.isfinite(lam) or lam < 0:
        raise HTTPException(
            status_code=400,
            detail=(f"lambda_heat must be finite and >= 0, got {lam!r}. The edge "
                    f"cost is travel_minutes + lambda_heat * rhes_minutes / 100 "
                    f"and is only monotone for lambda_heat >= 0; negative values "
                    f"make the search non-terminating rather than merely wrong."))
    return lam


# ------------------------------------------------------------------ meta / health
@app.get("/api/health")
def health():
    s = _STATE
    return _ok({
        "status": "ok" if "engine" in s else "degraded",
        "boot_seconds": s.get("boot_seconds"),
        "boot_error": s.get("boot_error"),
        "n_roads": int(len(s["engine"].roads)) if "engine" in s else None,
        "server_time_utc": pd.Timestamp.now('UTC').isoformat(),
        # The RHES field cache is the scheduler's dominant cost: too small and it
        # misses on nearly every lookup rather than degrading gently. Exposed so
        # a slow /api/schedule can be diagnosed without re-instrumenting.
        "heat_cache": s["heat"].cache_stats() if "heat" in s else None,
        "route_options_cache": _ROUTE_CACHE.stats(),
    })


def _validated_lan_worker_qr() -> tuple[str, str] | None:
    """Return a QR SVG only while its exact LAN URL is locally reachable."""
    lan_ip = str(os.environ.get("HEATSHIELD_LAN_IP", "")).strip()
    try:
        address = ipaddress.ip_address(lan_ip)
        port = int(os.environ.get("HEATSHIELD_PORT", CFG["api"]["port"]))
    except (ValueError, TypeError, KeyError):
        return None
    if not address.is_private or address.is_loopback or address.is_unspecified or address.is_multicast or not 1 <= port <= 65535:
        return None
    worker_url = f"http://{address}:{port}/worker/"
    log_dir = Path(os.environ.get(
        "HEATSHIELD_RUNTIME_LOG_DIR", str(ROOT / "runtime_logs"),
    )).expanduser().resolve()
    qr_path = log_dir / "latest_lan_worker_qr.svg"
    try:
        svg = qr_path.read_text(encoding="utf-8")
    except OSError:
        return None
    if f"<title>{html.escape(worker_url)}</title>" not in svg:
        return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(worker_url, timeout=2) as response:
            if int(response.status) != 200:
                return None
            response.read(256)
        with opener.open(f"http://{address}:{port}/api/health", timeout=2) as response:
            if int(response.status) != 200:
                return None
            health_payload = json.loads(response.read().decode("utf-8"))
        if health_payload.get("status") != "ok":
            return None
    except (OSError, ValueError, urllib.error.URLError, TimeoutError):
        return None
    return worker_url, svg


@app.get("/api/connect-info")
def connect_info():
    ready = _validated_lan_worker_qr()
    if ready is None:
        return _ok({
            "available": False,
            "message": "当前局域网访问不可用。请让电脑和手机连接同一局域网后重试。",
        })
    worker_url, _svg = ready
    return _ok({
        "available": True,
        "worker_url": worker_url,
        "qr_url": "/api/connect/qr.svg",
        "qr_svg": _svg,
        "message": "手机与电脑需连接同一局域网。",
    })


@app.get("/api/connect/qr.svg")
def connect_qr():
    ready = _validated_lan_worker_qr()
    if ready is None:
        raise HTTPException(status_code=503, detail="LAN_ACCESS_UNAVAILABLE")
    _worker_url, svg = ready
    return Response(content=svg, media_type="image/svg+xml",
                    headers={"Cache-Control": "no-store"})


@app.get("/api/system/cloud-status")
def system_cloud_status():
    """Report local cloud readiness without making any cloud request."""
    return _ok(cloud_status_payload())


def _environment_time(ts: str | None) -> pd.Timestamp:
    """Resolve an environment request inside the packaged model window."""
    if ts is None:
        preferred = "2026-07-20T04:00:00"
        available = state()["engine"].timestamps()
        ts = preferred if preferred in available else (available[0] if available else None)
    if ts is None:
        raise HTTPException(status_code=503, detail="no environmental timestamps are available")
    return _check_ts(ts)


def _refresh_environment(t: pd.Timestamp, environment_mode: str = "auto") -> dict:
    """Fetch/resolve environment, apply it to RHES, and invalidate heat cache."""
    mode = str(environment_mode or "auto").lower()
    if mode not in {"auto", "live", "historical", "replay"}:
        raise HTTPException(
            status_code=400,
            detail="environment_mode must be auto, live, or historical",
        )
    s = state()
    environment = s["environment"].current(
        t, refresh=True, mode="historical" if mode in {"historical", "replay"} else mode)
    if environment.get("status") == "ERROR":
        raise HTTPException(
            status_code=503,
            detail={
                "status": "ERROR",
                "message": environment.get("status_note"),
                "error": environment.get("error"),
            },
        )
    applied_at = s["engine"].apply_environment_snapshot(t, environment)
    s["heat"].invalidate(t)
    out = dict(environment)
    out["rhes_refresh"] = {
        "status": "APPLIED" if applied_at else "NOT_APPLIED",
        "applied_timestamp_utc": applied_at,
        "provider_status": environment.get("status"),
        "input_snapshot_observation_time_utc": environment.get("observation_time_utc"),
        "updated_at_utc": pd.Timestamp.now(tz="UTC").isoformat(),
    }
    return out


def _historical_scenario_environment(scenario: dict) -> dict:
    """Resolve the environment for a bundled, historically dated scenario.

    The legacy demo endpoints are pinned to the scenario's historical time.
    A current provider response must not be written into that historical hour
    of the shared HeatEngine: doing so makes later frozen-result checks depend
    on which request happened to run first. Current/future product scheduling
    uses schedule_v2 and its request-local Temporal Context instead.
    """
    timestamp = _check_ts(scenario["start_utc"])
    return _refresh_environment(timestamp, "historical")


def _parse_route_departure(value: str) -> pd.Timestamp:
    try:
        stamp = pd.Timestamp(value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"unparseable departure_utc: {value!r}") from exc
    return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")


def _route_temporal_context(departure: pd.Timestamp, *, refresh_environment: bool = False,
                            require_forecast: bool = False):
    """Build one immutable context and one heat lookup for a route request."""
    s = state()
    try:
        context, environment = build_temporal_context(
            s["engine"], s["environment"], departure,
            refresh=refresh_environment, require_forecast=require_forecast)
    except TemporalContextError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if context.mode == "HISTORICAL":
        environment = _refresh_environment(departure, "historical")
        heat = s["heat"]
    else:
        heat = TemporalHeatLookup(s["engine"], context)
    environment = dict(environment or {})
    environment["temporal_context"] = context.metadata_dict()
    environment["heat_basis"] = context.heat_basis
    environment["environment_sources"] = context.metadata_dict().get("source_summary", [])
    return context, heat, environment


def _citywide_context_ttl(mode: str) -> int:
    weather = CFG.get("weather", {}) or {}
    if mode == "CURRENT":
        values = [
            int((weather.get("live", {}) or {}).get("recent_cache_ttl_seconds", 900)),
            int((weather.get("nowcast", {}) or {}).get("recent_cache_ttl_seconds", 900)),
        ]
        return max(60, min(values))
    return max(300, int((weather.get("forecast", {}) or {}).get(
        "recent_cache_ttl_seconds", 3600)))


def _citywide_temporal_context(mode: str, valid_time: str | None, *, refresh: bool = False):
    temporal_mode = str(mode or "CURRENT").upper()
    now = pd.Timestamp.now(tz="UTC")
    if temporal_mode == "CURRENT":
        if valid_time:
            raise HTTPException(status_code=422,
                                detail="CURRENT uses the live system time; omit valid_time.")
        key = ("CURRENT", "live")
        departure = now
    elif temporal_mode == "FORECAST":
        if not valid_time:
            raise HTTPException(status_code=422,
                                detail="FORECAST requires an explicit future hourly valid_time.")
        departure = _parse_route_departure(valid_time)
        if departure <= now:
            raise HTTPException(status_code=422,
                                detail="FORECAST valid_time must be strictly later than current UTC time.")
        if departure.minute or departure.second or departure.microsecond or departure.nanosecond:
            raise HTTPException(status_code=422,
                                detail="FORECAST valid_time must be an exact provider hour.")
        key = ("FORECAST", departure.isoformat())
    else:
        raise HTTPException(status_code=422, detail="temporal_mode must be CURRENT or FORECAST.")

    ttl = _citywide_context_ttl(temporal_mode)
    now_mono = time.monotonic()
    with _CITYWIDE_CONTEXT_LOCK:
        cached = _CITYWIDE_CONTEXT_CACHE.get(key)
        if not refresh and cached and now_mono - cached[0] <= ttl:
            context, environment = cached[1], dict(cached[2])
            environment["context_cache"] = {"state": "HIT", "ttl_seconds": ttl,
                                            "age_seconds": round(now_mono - cached[0], 2)}
            return context, environment
        try:
            context, environment = build_temporal_context(
                state()["engine"], state()["environment"], departure,
                now=now, refresh=refresh,
                require_forecast=temporal_mode == "FORECAST")
        except TemporalContextError as exc:
            raise HTTPException(status_code=503,
                                detail=f"{temporal_mode}_ENVIRONMENT_UNAVAILABLE: {exc}") from None
        if context.mode != temporal_mode:
            raise HTTPException(status_code=503,
                                detail=f"Requested {temporal_mode}; provider produced {context.mode}.")
        environment = dict(environment or {})
        environment["context_cache"] = {"state": "MISS_REFRESHED" if refresh else "MISS",
                                        "ttl_seconds": ttl, "age_seconds": 0}
        _CITYWIDE_CONTEXT_CACHE[key] = (now_mono, context, dict(environment))
        return context, environment


def _snap_route_points(graph, origin: tuple[float, float], dest: tuple[float, float]):
    src, d_src = graph.nearest_node(*origin)
    dst, d_dst = graph.nearest_node(*dest)
    tolerance = float(CFG["routing"]["snap_tolerance_m"])
    if (not np.isfinite(d_src)) or (not np.isfinite(d_dst)) or d_src > tolerance or d_dst > tolerance:
        raise HTTPException(
            status_code=422,
            detail=(f"origin is {d_src:.1f} m and dest is {d_dst:.1f} m from the nearest routable network node; "
                    f"the tolerance is {tolerance:.0f} m. The point is outside the modelled network."))
    return src, float(d_src), dst, float(d_dst)


def _temporal_route_payload(result: dict, *, context, environment: dict,
                            origin, dest, snap_origin: float | None = None,
                            snap_dest: float | None = None) -> dict:
    payload = _route_payload(result)
    payload.update({
        "origin": [float(origin[0]), float(origin[1])],
        "dest": [float(dest[0]), float(dest[1])],
        "heat_basis": context.heat_basis,
        "environment_sources": context.metadata_dict().get("source_summary", []),
        "temporal_context": context.metadata_dict(),
    })
    if snap_origin is not None:
        payload["snap_distance_origin_m"] = snap_origin
    if snap_dest is not None:
        payload["snap_distance_dest_m"] = snap_dest
    return payload


def _attach_formal_route_geometry(graph, payload: dict) -> dict:
    """Attach exact formal graph edge geometry for display, without changing routing."""
    result = dict(payload)
    edge_indexes = result.get("edge_index")
    if not isinstance(edge_indexes, list) or not edge_indexes:
        result["display_geometry_status"] = "UNAVAILABLE_NO_ROUTE_EDGES"
        return result
    try:
        from pyproj import Transformer
        from shapely.ops import transform as transform_geometry

        source_crs = getattr(getattr(graph, "roads", None), "crs", None) or "EPSG:32651"
        to_wgs84 = Transformer.from_crs(source_crs, "EPSG:4326", always_xy=True)
        parts = []
        complete = True
        for raw_index in edge_indexes:
            index = int(raw_index)
            if index < 0 or index >= len(graph.edges):
                complete = False
                continue
            geometry = getattr(graph.edges[index], "geometry", None)
            if geometry is None or geometry.is_empty:
                complete = False
                continue
            wgs84 = transform_geometry(to_wgs84.transform, geometry)
            line_geometries = list(wgs84.geoms) if wgs84.geom_type == "MultiLineString" else [wgs84]
            valid_parts = [
                [[float(lon), float(lat)] for lon, lat, *_ in line.coords]
                for line in line_geometries
                if line.geom_type == "LineString" and len(line.coords) >= 2
            ]
            if not valid_parts:
                complete = False
            parts.extend(valid_parts)
        if complete and parts:
            result["geometry"] = {"type": "MultiLineString", "coordinates": parts}
            result["display_geometry_status"] = "AVAILABLE_FORMAL_ROADGRAPH_EDGES"
        else:
            result["display_geometry_status"] = "INCOMPLETE_FORMAL_ROADGRAPH_EDGE_GEOMETRY"
    except Exception:
        # A display-only failure must not alter a successfully computed route;
        # the explicit status prevents clients from implying that it was drawn.
        result["display_geometry_status"] = "UNAVAILABLE_FORMAL_ROADGRAPH_GEOMETRY"
    return result


@app.get("/api/environment/current")
def environment_current(
    ts: str | None = Query(None, description="UTC replay timestamp"),
    environment_mode: str = Query("auto", description="auto/live or user-selected historical replay"),
    refresh: bool = Query(False, description="Force provider refresh rather than reuse an in-TTL snapshot"),
):
    """Return normalized environment inputs and explicit freshness state."""
    if environment_mode in {"historical", "replay"}:
        t = _environment_time(ts)
        return _ok(_refresh_environment(t, environment_mode))
    t = _parse_route_departure(ts) if ts else pd.Timestamp.now(tz="UTC")
    context, _heat, environment = _route_temporal_context(t, refresh_environment=refresh)
    if refresh and context.mode in {"CURRENT", "FORECAST"}:
        with _CITYWIDE_CONTEXT_LOCK:
            _CITYWIDE_CONTEXT_CACHE.clear()
    return _ok(environment)


@app.get("/api/environment/forecast")
def environment_forecast(refresh: bool = Query(False)):
    """Return live forecast/cache, or an explicit non-forecast response."""
    result = state()["environment"].forecast(refresh=refresh)
    if refresh:
        with _CITYWIDE_CONTEXT_LOCK:
            _CITYWIDE_CONTEXT_CACHE.clear()
    return _ok(result)


@app.get("/api/system/data-status")
def system_data_status():
    """Expose source, freshness, and fallback state for the product shell."""
    return _ok(state()["environment"].data_status())


@app.get("/api/places/search")
def places_search(q: str = Query(..., min_length=1, max_length=120),
                  limit: int = Query(5, ge=1, le=5)):
    """Search candidate places with a backend-only AMap Web Service key.

    AMap returns GCJ-02 coordinates. They are converted before any route
    snapping, and a nearby road check is only a route-coverage check—not proof
    that a station or service exists at the location.
    """
    key = next((os.environ.get(name) for name in (
        "HEATSHIELD_GEOCODE_API_KEY", "AMAP_WEATHER_API_KEY",
        "HEATSHIELD_WEATHER_API_KEY") if os.environ.get(name)), None)
    if not key:
        local_results = state()["graph"].search_named_roads(q, limit=limit)
        return _ok({
            "available": True,
            "results": local_results,
            "source": "HeatShield 本地具名路网",
            "message": "" if local_results else "未在研究区公开具名路网中找到匹配道路，请换个路名或使用地图选点。",
        })
    params = urllib.parse.urlencode({
        "keywords": q, "city": "330100", "offset": limit, "page": 1,
        "extensions": "base", "key": key,
    })
    url = "https://restapi.amap.com/v3/place/text?" + params
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "HeatShield/Stage11"})
        with urllib.request.urlopen(request, timeout=8) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:
        local_results = state()["graph"].search_named_roads(q, limit=limit)
        return _ok({
            "available": True,
            "results": local_results,
            "source": "HeatShield 本地具名路网",
        })
    if str(payload.get("status")) != "1":
        local_results = state()["graph"].search_named_roads(q, limit=limit)
        return _ok({
            "available": True,
            "results": local_results,
            "source": "HeatShield 本地具名路网",
        })
    results = []
    graph = state().get("graph")
    for poi in (payload.get("pois") or [])[:limit]:
        raw_location = str(poi.get("location") or "")
        try:
            gcj_lon, gcj_lat = (float(value) for value in raw_location.split(",", 1))
            longitude, latitude = gcj02_to_wgs84(gcj_lon, gcj_lat)
        except (TypeError, ValueError):
            continue
        inside = None
        snap_distance = None
        try:
            _node, snap_distance = graph.nearest_node(longitude, latitude)
            inside = float(snap_distance) <= 60.0
        except Exception:
            inside = False
        results.append({
            "name": poi.get("name") or "未命名地点",
            "address": poi.get("address") or poi.get("pname") or "",
            "district": poi.get("adname") or "",
            "source": "AMap Place API",
            "longitude": round(float(longitude), 7),
            "latitude": round(float(latitude), 7),
            "inside_route_coverage": inside,
            "snap_distance_m": round(float(snap_distance), 1) if snap_distance is not None else None,
        })
    return _ok({"available": True, "results": results, "source": "AMap Place API"})


@app.get("/api/places/reverse")
def places_reverse(lon: float = Query(..., ge=-180, le=180),
                   lat: float = Query(..., ge=-90, le=90)):
    """Snap map click `(lon, lat)` to nearest graph node and resolve Chinese street name."""
    info = state()["graph"].nearest_road_info(lon, lat)
    return _ok({"available": True, **info})


class WorkLocation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    name: str = Field(min_length=1, max_length=200)


class WorkRoute(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: WorkLocation | None = None
    end: WorkLocation | None = None


class WorkTask(BaseModel):
    """The narrow Batch2 business task; legacy ScheduleTask stays separate."""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=100)
    title: str = Field(min_length=1, max_length=200)
    worker_type: str = Field(min_length=1, max_length=100)
    date: date_type
    location: WorkLocation
    route: WorkRoute | None = None
    earliest_start: str
    latest_finish: str
    expected_duration_minutes: float = Field(gt=0, le=24 * 60)
    priority: float = Field(default=1.0, ge=0)
    workload: str | None = Field(default=None, max_length=200)
    constraints: dict | None = None
    source: Literal["REAL", "EXPERT_REVIEWED", "SCENARIO", "SIMULATED"] = "SCENARIO"
    provenance: dict = Field(default_factory=dict)


class PlanReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task: WorkTask
    environment_mode: Literal["auto", "live", "historical"] = "auto"
    regulation_profile: str | None = None
    station_profile: str | None = None
    daily_max_temperature_c: float | None = None
    weather_input_verified: bool = False
    sector: str | None = None
    work_mode: str | None = None
    outdoor: bool | None = None
    overtime: bool | None = None
    normal_shift_end: str | None = None
    peak_temperature_window: dict | list[dict] | None = None


def _plan_current_state(snapshot: dict) -> str:
    if snapshot.get("mode") == "HISTORICAL_REPLAY":
        return "HISTORICAL_REPLAY"
    if snapshot.get("status") == "LIVE":
        return "LIVE_NOW"
    if snapshot.get("status") == "CACHED":
        return "CACHED"
    if snapshot.get("status") == "FALLBACK":
        return "FALLBACK"
    return str(snapshot.get("status") or "UNKNOWN")


def _plan_profile(
    task_date: str,
    forecast_payload: dict | None = None,
    *,
    now: pd.Timestamp | None = None,
) -> tuple[list[dict], dict]:
    """Build a local-day profile from forecast or frozen historical inputs.

    A task on/after today's Hangzhou date is forecast-bound. It never silently
    falls back to the 2026-07-20 replay. Past task dates remain explicitly
    HISTORICAL_REPLAY for reproducible comparison.
    """
    s = state()
    engine = s["engine"]
    requested = date_type.fromisoformat(task_date)
    now_utc = pd.Timestamp(now) if now is not None else pd.Timestamp.now(tz="UTC")
    now_utc = now_utc.tz_localize("UTC") if now_utc.tzinfo is None else now_utc.tz_convert("UTC")
    today = now_utc.tz_convert("Asia/Shanghai").date()
    if requested >= today:
        forecast = forecast_payload or s["environment"].forecast(refresh=True)
        if not (forecast.get("available") and forecast.get("rhes_compatible")
                and forecast.get("forecast_class") == "FORECAST"):
            raise HTTPException(status_code=422, detail={
                "message": "today planning requires a complete hourly forecast RHES series",
                "requested_date": task_date,
                "forecast_class": forecast.get("forecast_class", "UNAVAILABLE"),
                "forecast_hours": forecast.get("forecast_hours", 0),
                "rhes_compatible": bool(forecast.get("rhes_compatible", False)),
                "reason": forecast.get("reason"),
                "state": "FORECAST_UNAVAILABLE",
            })
        return build_forecast_rhes_profile(
            engine, forecast.get("forecast") or [], task_date,
            timezone=forecast.get("timezone") or CFG["project"]["local_timezone"],
            after=now_utc,
        )
    timestamps = []
    for raw in engine.timestamps():
        ts = pd.Timestamp(raw)
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        else:
            ts = ts.tz_convert("UTC")
        if ts.tz_convert("Asia/Shanghai").date() == requested:
            timestamps.append(ts)
    if not timestamps:
        coverage = s["environment"].historical_provider.coverage()
        raise HTTPException(status_code=422, detail={
            "message": "no packaged RHES time series covers the requested local date",
            "requested_date": task_date,
            "available_utc": {
                "first": coverage.get("first_utc"),
                "last": coverage.get("last_utc"),
            },
            "source": "era5_land_v0_table",
            "state": "HISTORICAL_REPLAY",
        })

    profile = []
    for ts in timestamps:
        snapshot = _refresh_environment(ts, "historical")
        df = engine.road_heat(ts)
        values = pd.to_numeric(df["rhes"], errors="coerce").dropna()
        if values.empty:
            raise HTTPException(status_code=503, detail={
                "message": "RHES is unavailable for a packaged environment hour",
                "timestamp_utc": ts.isoformat(),
                "source": snapshot.get("source"),
            })
        local = ts.tz_convert("Asia/Shanghai")
        profile.append({
            "timestamp_utc": ts.isoformat(),
            "local_time": local.strftime("%Y-%m-%d %H:%M"),
            "minute_of_day": local.hour * 60 + local.minute,
            "mean_rhes": round(float(values.mean()), 3),
            "peak_rhes": round(float(values.max()), 3),
            "mean_temperature_c": snapshot.get("temperature_c"),
            "mean_humidity_pct": snapshot.get("humidity_pct"),
            "environment_status": snapshot.get("status"),
            "environment_state": "HISTORICAL_REPLAY",
            "source": snapshot.get("source"),
            "field_provenance": snapshot.get("rhes_input_field_status", {}),
        })
    return profile, {
        "state": "HISTORICAL_REPLAY",
        "source": "era5_land_v0_table",
        "provider_name": "ERA5-Land hourly reanalysis",
        "data_class": "HISTORICAL",
        "is_live": False,
        "used_for_recommendation": True,
        "date_local": task_date,
        "n_hours": len(profile),
        "fields": {
            "temperature_c": "HISTORICAL_PROXY",
            "humidity_pct": "HISTORICAL_PROXY",
            "wind_speed_ms": "HISTORICAL_PROXY",
            "solar_radiation_wm2": "HISTORICAL_PROXY",
            "rhes": "DERIVED_FROM_HISTORICAL_REPLAY",
        },
        "note": "This is a frozen historical RHES profile, not an hourly live forecast.",
    }


@app.post("/api/plan")
def api_plan(req: PlanReq):
    """Unified Batch3 plan contract over the existing live engines.

    Omitting ``task.route.start`` or ``task.route.end`` is intentional: the
    response stays ``NOT_COMPUTED`` rather than selecting a hidden endpoint.
    """
    task = req.task.model_dump(mode="json")
    now_utc = pd.Timestamp.now(tz="UTC")
    forecast = None
    try:
        # The current snapshot is kept separate from the future-looking profile.
        # auto may be LIVE_NOW when the verified AMap credential is present;
        # the recommendation itself still names its hourly profile source.
        if req.environment_mode in {"historical", "replay"}:
            current = _refresh_environment(_environment_time(None), req.environment_mode)
        else:
            try:
                _context, _heat, current = _route_temporal_context(now_utc)
            except HTTPException as exc:
                # A forecast-driven plan may still be classified honestly when
                # the separate current display context is unavailable. Do not
                # replace it with an historical snapshot.
                current = {
                    "status": "ERROR", "mode": "CURRENT_UNAVAILABLE",
                    "heat_basis": None, "environment_sources": [],
                    "status_note": str(exc.detail),
                }
        requested_date = date_type.fromisoformat(task["date"])
        today = now_utc.tz_convert("Asia/Shanghai").date()
        if requested_date >= today:
            forecast = state()["environment"].forecast(refresh=True)
        profile, profile_provenance = _plan_profile(
            task["date"], forecast_payload=forecast, now=now_utc)
        recommendation = recommend_work_windows(
            task, profile, profile_source=profile_provenance["state"])
    except WorkPlanningError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    if forecast is None:
        forecast = state()["environment"].forecast(refresh=True)
    forecast_view = {
        "state": "FORECAST" if forecast.get("available", False)
        and forecast.get("forecast_class") == "FORECAST" else "UNAVAILABLE",
        "classification": forecast.get("forecast_class", "UNAVAILABLE"),
        "provenance_class": forecast.get("forecast_provenance_class"),
        "status": forecast.get("status", "UNAVAILABLE"),
        "mode": forecast.get("mode"),
        "available": bool(forecast.get("available", False)),
        "rhes_compatible": bool(forecast.get("rhes_compatible", False)),
        "forecast_hours": int(forecast.get("forecast_hours", 0) or 0),
        "provider_hour_count": int(forecast.get("provider_hour_count", 0) or 0),
        "strictly_future_hours": int(forecast.get("strictly_future_hours", 0) or 0),
        "source": forecast.get("source"),
        "used_for_recommendation": profile_provenance["state"] == "FORECAST",
        "reason": (
            forecast.get("forecast_reason")
            or forecast.get("reason")
            or "The recommendation uses the explicitly labelled historical profile."
        ),
        "timezone": forecast.get("timezone"),
        "retrieved_at_utc": forecast.get("retrieved_at_utc"),
        "source_resolution": forecast.get("forecast_resolution"),
    }
    best = recommendation["recommended_windows"][0]
    baseline = recommendation["baseline"]
    environment_payload = dict(current)
    environment_payload.update({
        "current": current,
        "current_state": _plan_current_state(current),
        "risk_profile": profile_provenance,
        "forecast": forecast_view,
    })
    recommendation_basis = {
        "mode": profile_provenance["state"],
        "label": (
            "未来逐小时天气预报 + forecast RHES"
            if profile_provenance["state"] == "FORECAST"
            else "ERA5-Land / 历史 RHES 时序"),
        "date_local": task["date"],
        "source": profile_provenance.get("source"),
        "source_resolution": profile_provenance.get("source_resolution"),
        "planning_resolution": profile_provenance.get("planning_resolution", "30min"),
        "interpolation_method": profile_provenance.get("interpolation_method"),
        "fields": profile_provenance.get("fields", {}),
    }

    constraints = task.get("constraints") or {}
    regulation_name = req.regulation_profile or constraints.get("regulation_profile")
    station_name = req.station_profile or constraints.get(
        "station_profile", "stage10_batch3_real_corridor_stations")
    regulation_profile = None
    if regulation_name:
        try:
            regulation_profile = load_regulation_profile(regulation_name)
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

    plan_start_local = best.get("start_time") or task["earliest_start"]
    plan_start_utc = local_start_utc(task["date"], plan_start_local)
    regulation_context = {
        "task_id": task["task_id"],
        "start_time": plan_start_utc,
        "end_time": plan_start_utc + pd.Timedelta(
            minutes=float(task["expected_duration_minutes"])),
        "work_duration_minutes": float(task["expected_duration_minutes"]),
        "continuous_work_minutes": 0.0,
        "daily_work_minutes": 0.0,
        "event_type": "work",
        "sector": req.sector or constraints.get("sector"),
        "work_mode": req.work_mode or constraints.get("work_mode"),
        "outdoor": req.outdoor if req.outdoor is not None else constraints.get("outdoor"),
        "overtime": req.overtime if req.overtime is not None else constraints.get("overtime"),
        "normal_shift_end": req.normal_shift_end or constraints.get("normal_shift_end"),
        "peak_temperature_window": req.peak_temperature_window
        or constraints.get("peak_temperature_window"),
        "daily_max_temperature_c": req.daily_max_temperature_c
        if req.daily_max_temperature_c is not None
        else constraints.get("daily_max_temperature_c"),
        "weather_input_verified": bool(req.weather_input_verified),
    }
    regulation_plan = build_regulation_plan(
        regulation_profile, context=regulation_context)

    route_spec = task.get("route") or {}
    start = route_spec.get("start")
    end = route_spec.get("end")
    route_plan = {
        "status": "NOT_COMPUTED",
        "reason_code": "START_END_REQUIRED",
        "message": "Route planning requires both task.route.start and task.route.end.",
        "routes": [],
        "comparison": [],
    }
    station_plan = {
        "status": "NOT_COMPUTED", "reason_code": "ROUTE_REQUIRED",
        "selected": None, "candidates": [], "rejected": [],
    }
    route_environment = None
    if start and end:
        route_context, route_heat, route_environment = _route_temporal_context(plan_start_utc)
        departure = _parse_route_departure(plan_start_utc.isoformat())
        route_plan = compute_route_plan(
            state()["graph"], route_heat,
            (float(start["longitude"]), float(start["latitude"])),
            (float(end["longitude"]), float(end["latitude"])),
            departure, CFG,
            provenance={
                "engine": "heatshield_v1.routing.pareto_routes",
                "environment_status": route_environment.get("status"),
                "environment_source": route_environment.get("source"),
                "heat_basis": route_context.heat_basis,
                "data_state": route_context.mode,
            },
        )
        try:
            station_repository = load_station_snapshot(station_name)
            station_plan = recommend_route_stations(
                state()["graph"], route_heat, station_repository,
                route_plan, at_utc=departure,
                required_services=set(constraints.get("required_services") or []),
            )
        except (FileNotFoundError, ValueError) as exc:
            station_plan = {
                "status": "STATION_DATA_UNAVAILABLE",
                "reason_code": "STATION_DATA_UNAVAILABLE",
                "message": str(exc), "selected": None,
                "candidates": [], "rejected": [],
            }
    rest_plan = build_rest_plan(regulation_plan, station_plan=station_plan)
    schedule_plan = {
        "status": "NOT_COMPUTED",
        "reason_code": "MULTI_TASK_SCHEDULING_OUT_OF_SCOPE",
        "tasks": [],
    }
    return _ok({
        "api_contract": "plan_v2",
        "task": task,
        "environment": environment_payload,
        "recommendation_basis": recommendation_basis,
        "risk_summary": {
            "recommended_mean_rhes": best["mean_rhes"],
            "recommended_peak_rhes": best["peak_rhes"],
            "baseline_mean_rhes": baseline["mean_rhes"],
            "baseline_peak_rhes": baseline["peak_rhes"],
            "expected_exposure": recommendation["expected_exposure"],
            "baseline_exposure": recommendation["baseline_exposure"],
            "relative_difference_pct": recommendation["relative_difference_pct"],
            "interpretation": "负数表示相对 baseline 的累计 RHES 暴露更低；不是安全阈值或医学风险概率。",
        },
        "time_recommendation": recommendation,
        "explanation": recommendation["explanation"],
        "provenance": {
            "task_source": task["source"],
            "task_provenance": task.get("provenance") or {},
            "current_state": _plan_current_state(current),
            "current_provider": current.get("source"),
            "risk_profile": profile_provenance,
            "constraints": recommendation["constraints"],
            "route_environment": route_environment,
            "regulation_profile": regulation_name,
            "station_profile": station_name if start and end else None,
        },
        "route_plan": route_plan,
        "station_plan": station_plan,
        "rest_plan": rest_plan,
        "regulation": regulation_plan,
        "schedule": schedule_plan,
        "next_stage": {
            "route": route_plan["status"],
            "rest": rest_plan["status"],
            "stations": station_plan["status"],
            "multi_task_scheduling": schedule_plan["status"],
        },
        "disclaimer": DISCLAIMER,
    })


@app.get("/api/meta")
def meta():
    eng = state()["engine"]
    mm = eng.model_meta or {}
    return _ok({
        "project": CFG["project"],
        "rhes_presets": CFG["rhes"]["presets"],
        "default_preset": eng._default_preset,
        # Renamed keys that still resolve, so a client that cached a v1 preset
        # name can see why the list no longer contains it. Not offered as
        # choices - `rhes_presets` above is the list to pick from.
        "rhes_presets_renamed": RENAMED_PRESETS,
        "model_strength": mm.get("branches", {}),
        "rhes_definition": {
            "formula": "RHES = macro_w*MacroHeat + spatial_w*SpatialModifier + solar_w*SolarExposurePenalty",
            "range": "0-100, relative to the roads in this study area",
            "not": "not WBGT, not a medical or occupational safety threshold, not ground truth",
        },
        "disclaimer": DISCLAIMER,
        "data_sources": {
            "weather": "ERA5-Land hourly reanalysis",
            "land_surface_temperature": ("UNAVAILABLE in public baseline" if is_public_profile(CFG)
                                         else "ECOSTRESS L2T LSTE (scene-relative anomaly only)"),
            "landcover": "ESA WorldCover 10 m",
            "buildings": ("Overture footprint coverage only; no building heights or shadows"
                          if is_public_profile(CFG) else "OSM footprints + CNBH canopy/building height"),
            "roads": ("Overture 2026-08-19.0 road segments" if is_public_profile(CFG)
                      else "OSM road segments"),
        },
    })


@app.get("/api/times")
def times():
    eng = state()["engine"]
    ts = eng.timestamps()
    return _ok({"n": len(ts), "timestamps_utc": ts,
                "timezone_note": "timestamps are UTC; Asia/Shanghai = UTC+8",
                "first": ts[0] if ts else None, "last": ts[-1] if ts else None})


# ------------------------------------------------------------------------- heat
@app.get("/api/heatmap")
def heatmap(ts: str = Query(..., description="UTC timestamp, e.g. 2026-07-20T04:00:00"),
            preset: str | None = None,
            min_lon: float | None = None, min_lat: float | None = None,
            max_lon: float | None = None, max_lat: float | None = None,
            limit: int | None = None,
            environment_mode: str = Query("auto", description="auto/live or user-selected historical replay")):
    eng = state()["engine"]
    t = _parse_route_departure(ts)
    preset = _check_preset(preset)
    bbox = None
    if None not in (min_lon, min_lat, max_lon, max_lat):
        bbox = (min_lon, min_lat, max_lon, max_lat)
    t0 = time.time()
    context, heat, environment = _route_temporal_context(t)
    if context.mode == "HISTORICAL":
        df = eng.heatmap(ts, preset=preset, bbox=bbox, limit=limit)
    else:
        values = heat.rhes_map(t)
        df = pd.DataFrame([{"road_id": road_id, "rhes": value}
                           for road_id, value in values.items()])
        if limit is not None:
            df = df.head(int(limit))
    vals = df.to_dict(orient="records")
    for v in vals:  # JSON-safe
        for k, x in list(v.items()):
            if isinstance(x, (float, np.floating)) and not np.isfinite(x):
                v[k] = None
            elif isinstance(x, (np.integer,)):
                v[k] = int(x)
    return _ok({
        "timestamp_utc": t.isoformat(),
        "local_time": t.tz_convert("Asia/Shanghai").strftime("%Y-%m-%d %H:%M"),
        "preset": preset or eng._default_preset,
        "branch": (df.branch.iloc[0] if "branch" in df and len(df) else None),
        "n": len(vals),
        "compute_seconds": round(time.time() - t0, 3),
        "roads": vals,
        "environment": environment,
    })


@app.get("/api/roads/{road_id}")
def road_detail(road_id: str, ts: str = Query(...), preset: str | None = None):
    eng = state()["engine"]
    t = _check_ts(ts)   # the original string is passed on, so valid input is unchanged
    environment = _refresh_environment(t)
    out = eng.get_road_heat(road_id, ts, preset=_check_preset(preset))
    if "error" in out:
        raise HTTPException(status_code=404, detail=out["error"])
    out["explanation"] = _explain(out)
    out["proxy_labels"] = {
        "building_shadow_fraction": "geometric shadow proxy (extruded footprints swept along the solar vector)",
        "tree_shade_potential": "ESA WorldCover 2-D tree cover fraction — a potential, not measured canopy shade",
        "spatial_modifier": "ECOSTRESS land-surface temperature anomaly predicted from urban form",
    }
    if is_public_profile(CFG):
        out["proxy_labels"].update({
            "building_shadow_fraction": "UNAVAILABLE: no 3D building-height shadow in public baseline",
            "spatial_modifier": "Explicit public urban-morphology index (WorldCover built-up/tree fractions + Overture footprint density & road class)",
        })
    out["environment_status"] = {
        "status": environment.get("status"),
        "source": environment.get("source"),
        "rhes_refresh": environment.get("rhes_refresh"),
    }
    return _ok(out)


def _explain(d: dict) -> dict:
    """'Why this score' — the decomposition, in the same weights that produced it."""
    w = d["weights_used"]
    parts = {
        "macro_heat": {"value": d["macro_heat"], "weight": round(w["macro"], 3),
                       "contribution": round(w["macro"] * d["macro_heat"], 2)},
        "spatial_modifier": {"value": d["spatial_modifier"], "weight": round(w["spatial"], 3),
                             "contribution": (None if d["spatial_modifier"] is None
                                              else round(w["spatial"] * d["spatial_modifier"], 2))},
        "solar_exposure": {"value": d["solar_penalty"], "weight": round(w["solar"], 3),
                           "contribution": round(w["solar"] * d["solar_penalty"], 2)},
    }
    if is_public_profile(CFG):
        note = profile_contract()["scientific_boundary"]
    elif w.get("strength") in ("medium", "weak"):
        note = (f"Model strength is '{w.get('strength')}': its spatial-CV rank skill is modest, "
                f"so the spatial term is scaled by {w.get('strength_factor')} and the freed weight "
                f"goes to the macro and solar terms. This is deliberate, not a defect to hide.")
    else:
        note = f"Model strength is '{w.get('strength')}'."
    return {
        "components": parts,
        "rhes": d["rhes"],
        "confidence": d["confidence"],
        "note": note,
        "drivers": sorted(
            [k for k, v in parts.items() if v["contribution"] is not None],
            key=lambda k: -(parts[k]["contribution"] or 0))[:2],
        "reading": ("A higher RHES means a higher relative exposure in this scoring scheme "
                    "at this hour. It does not mean the street is unsafe, and a lower RHES "
                    "does not mean a street is safe."),
    }


# ---------------------------------------------------------------------- routing
class RouteReq(BaseModel):
    # The length bound is the point: `route` unpacks the pair straight into
    # `graph.nearest_node(*origin)`, so a 1-element or 5-element list arrived as
    # a bare `TypeError` (HTTP 500) rather than as a malformed request. Saying
    # "exactly two" here makes it a 422 with the location of the fault.
    origin: list[float] = Field(..., min_length=2, max_length=2,
                                description="[lon, lat] WGS84")
    dest: list[float] = Field(..., min_length=2, max_length=2,
                              description="[lon, lat] WGS84")
    departure_utc: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    lambda_heat: float = 1.0


class RouteOptionsReq(BaseModel):
    origin: list[float] = Field(..., min_length=2, max_length=2,
                                description="[lon, lat] WGS84")
    dest: list[float] = Field(..., min_length=2, max_length=2,
                              description="[lon, lat] WGS84")
    departure_utc: str | None = None
    departure: str | None = None
    mode: Literal["CURRENT", "FORECAST"] | None = None


class ParetoReq(RouteReq):
    lambdas: list[float] | None = None


def _route_payload(r: dict) -> dict:
    if not r.get("found"):
        return r
    return {k: v for k, v in r.items() if k != "edge_rhes"} | {
        "edge_rhes": [round(float(x), 1) for x in r["edge_rhes"]],
    }


def _run_temporal_route(graph, heat, src, dst, departure, *, lambda_heat):
    """Translate a missing request-local bucket into an honest 4xx."""
    try:
        return route(graph, heat, src, dst, departure,
                     lambda_heat=lambda_heat, cfg=CFG)
    except TemporalContextError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@app.post("/api/route")
def api_route(req: RouteReq):
    s = state()
    departure = _parse_route_departure(req.departure_utc)
    context, heat, environment = _route_temporal_context(departure)
    origin = tuple(req.origin)
    dest = tuple(req.dest)
    src, d_src, dst, d_dst = _snap_route_points(s["graph"], origin, dest)
    r = _run_temporal_route(
        s["graph"], heat, src, dst, departure,
        lambda_heat=_check_lambda(req.lambda_heat))
    if not r.get("found"):
        raise HTTPException(status_code=422, detail=r.get("message", "no route"))
    # Zero edges means both points resolved to the *same* graph node, and the
    # router reports it as a successful route because it is one: an empty path
    # from a node to itself. Every readiness question about that payload is
    # then undefined — mean RHES over no edges, max over no edges — and the
    # naive response was a 200 containing nulls where the route statistics go.
    # That reads as "the route was computed and its heat is unknown", which is
    # the opposite of what happened. Two clicks on the same spot is a common way
    # to get here, so it is answered in words.
    _refuse_same_node(r)
    payload = _temporal_route_payload(
        r, context=context, environment=environment, origin=origin, dest=dest,
        snap_origin=d_src, snap_dest=d_dst)
    payload = _attach_formal_route_geometry(s["graph"], payload)
    payload["environment_status"] = {
        "status": environment.get("status"),
        "source": environment.get("source"),
        "rhes_refresh": environment.get("rhes_refresh"),
    }
    return _ok(payload)


def _build_thermal_profile(result: dict, max_points: int = 36) -> list[dict]:
    """Build cumulative distance (km) vs RHES profile along traversed edges."""
    lengths = result.get("edge_length_m") or []
    scores = result.get("edge_rhes") or []
    if not lengths or len(lengths) != len(scores):
        return []
    raw_pts: list[tuple[float, float]] = []
    cum_m = 0.0
    first_r = float(scores[0]) if math.isfinite(float(scores[0])) else 0.0
    raw_pts.append((0.0, round(first_r, 1)))
    for lm, rv in zip(lengths, scores):
        cum_m += max(0.0, float(lm))
        r_clean = round(float(rv), 1) if math.isfinite(float(rv)) else first_r
        raw_pts.append((round(cum_m / 1000.0, 3), r_clean))
    if len(raw_pts) <= max_points:
        return [{"km": km, "rhes": rh} for km, rh in raw_pts]
    step = max(1, (len(raw_pts) - 1) // (max_points - 1))
    sampled = raw_pts[::step]
    if sampled[-1][0] != raw_pts[-1][0]:
        sampled.append(raw_pts[-1])
    return [{"km": km, "rhes": rh} for km, rh in sampled]


@app.post("/api/routes/options")
def api_route_options(req: RouteOptionsReq):
    """Compute fastest/balanced/low-heat with one temporal context."""
    s = state()
    departure_value = req.departure_utc or req.departure
    if req.mode == "FORECAST" and not departure_value:
        raise HTTPException(status_code=422, detail="FORECAST requires an explicit future departure_utc.")
    if not departure_value:
        departure_value = datetime.now(timezone.utc).isoformat()
    departure = _parse_route_departure(departure_value)
    if req.mode == "FORECAST" and departure <= pd.Timestamp.now(tz="UTC"):
        raise HTTPException(status_code=422, detail="FORECAST departure must be strictly in the future.")
    context, heat, environment = _route_temporal_context(
        departure, require_forecast=req.mode == "FORECAST")
    origin = tuple(req.origin)
    dest = tuple(req.dest)
    cache_key = None
    routes = None
    if _ROUTE_CACHE.enabled and (req.departure_utc or req.departure):
        cache_key = _ROUTE_CACHE.key(context.environment_snapshot_id, origin, dest)
        routes = _ROUTE_CACHE.get(cache_key)
    if routes is None:
        routes = _calculate_route_options(s, context, heat, environment, origin, dest, departure)
        if cache_key is not None:
            _ROUTE_CACHE.put(cache_key, _finite(routes))
    return _ok({
        "departure_utc": departure.isoformat(),
        **routes,
        "environment": environment,
        "temporal_context": context.metadata_dict(),
        "heat_basis": context.heat_basis,
        "environment_sources": context.metadata_dict().get("source_summary", []),
    })


def _calculate_route_options(s, context, heat, environment, origin, dest, departure):
    src, d_src, dst, d_dst = _snap_route_points(s["graph"], origin, dest)
    outputs = {}
    low_heat_edges = []
    for key, lam in (("fastest", 0.0), ("balanced", 1.0), ("low_heat", 5.0)):
        result = _run_temporal_route(
            s["graph"], heat, src, dst, departure, lambda_heat=lam)
        if not result.get("found"):
            raise HTTPException(status_code=422, detail=result.get("message", "no route"))
        _refuse_same_node(result)
        if key == "low_heat":
            low_heat_edges = result.get("edge_index") or []
        enriched = _attach_formal_route_geometry(
            s["graph"], _temporal_route_payload(
                result, context=context, environment=environment,
                origin=origin, dest=dest, snap_origin=d_src, snap_dest=d_dst))
        enriched["thermal_profile"] = _build_thermal_profile(result)
        outputs[key] = enriched
    shade_highlights = s["graph"].corridor_shade_highlights(
        low_heat_edges, top_k=4
    )
    return {**outputs, "shade_highlights": shade_highlights}


def _refuse_same_node(r: dict) -> None:
    """422 when both endpoints resolved to one node, in words.

    `route` reports this as `found: True` because it *is* a path — an empty one
    from a node to itself. Every statistic on it is then undefined: `mean_rhes`
    and `max_rhes` are means and maxima over an empty edge list. Handing that
    back as a 200 full of nulls says "the route was computed and its heat is
    unknown", which is the opposite of what happened. Two clicks on the same
    spot is an easy thing for a demo operator to do, so it gets a sentence.
    """
    if r.get("n_edges"):
        return
    raise HTTPException(status_code=422, detail=(
        f"起点与终点落到了路网上的同一个节点（node {r.get('origin_node')}），"
        f"两点之间没有可走的边，因此没有任何路径热暴露统计量可算。"
        f"两点相距 {r.get('distance_m', 0.0):.1f} m；请把其中一个点移开一些再试。"
        f"（吸附距离：起点 {r.get('snap_distance_origin_m', 0):.0f} m、"
        f"终点 {r.get('snap_distance_dest_m', 0):.0f} m。）"))


@app.post("/api/pareto")
def api_pareto(req: ParetoReq):
    s = state()
    # Use the same current/forecast/historical boundary as /api/route. The
    # request-local context below decides whether data supports this departure.
    departure = _parse_route_departure(req.departure_utc)
    lams = None if req.lambdas is None else [_check_lambda(x) for x in req.lambdas]
    context, heat, environment = _route_temporal_context(departure)
    try:
        rs = pareto_routes(s["graph"], heat, tuple(req.origin), tuple(req.dest),
                           departure, lambdas=lams, cfg=CFG)
    except TemporalContextError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if not rs:
        raise HTTPException(status_code=422, detail="no route between these points")
    _refuse_same_node(rs[0])
    return _ok({
        "departure_utc": req.departure_utc,
        "n_distinct": len(rs),
        "routes": [_route_payload(r) for r in rs],
        "environment_status": {
            "status": environment.get("status"),
            "source": environment.get("source"),
            "rhes_refresh": environment.get("rhes_refresh"),
        },
        "temporal_context": context.metadata_dict(),
        "heat_basis": context.heat_basis,
        "environment_sources": context.metadata_dict().get("source_summary", []),
        "reading": ("Each route is optimal for one lambda_heat. lambda=0 is the "
                    "shortest-time route. Where two lambdas return the same edge "
                    "sequence, the higher one is marked duplicate. A single route "
                    "here means the heat term found nothing worth a detour on this "
                    "pair — that is a real result, not a failure."),
    })


@app.get("/api/route/presets")
def route_presets():
    """Origin/destination pairs found by scanning, with their measured trade-off.

    Included so the demo does not depend on where the user happens to click:
    some pairs have a real heat/time trade-off and some do not, and the numbers
    for each are shipped rather than asserted.
    """
    f = P["artifacts_dir"] / "route_presets.json"
    if not f.exists():
        raise HTTPException(status_code=404,
                            detail="route_presets.json missing — run build_artifacts")
    d = json.loads(f.read_text(encoding="utf-8"))
    d.pop("all_candidates", None)
    return _ok(d)


# -------------------------------------------------------------------- scheduler
@app.get("/api/scenarios")
def scenarios():
    f = P["artifacts_dir"] / "demo_scenarios.json"
    sc_dir = ROOT / "demo" / "scenarios"
    out = []
    if sc_dir.exists():
        for f2 in sorted(sc_dir.glob("*.json")):
            out.append(load_scenario(f2))
    if not out and f.exists():
        out = json.loads(f.read_text(encoding="utf-8")).get("scenarios", [])
    return _ok({"scenarios": out, "n": len(out)})


class ScheduleTask(BaseModel):
    """One task in a caller-supplied list. LIVE MODE's "create a task".

    Every field is optional except the coordinates: a judge adding a stop to the
    demo should not have to supply a priority and a time window to get an
    answer, and the defaults below are the same ones the shipped scenarios use
    (`heatshield_v1/demo_tasks.py`). `window_end_utc` defaults to None rather
    than to a closing time, which means "no deadline" — inventing one would make
    the schedule late against a constraint nobody set.
    """
    task_id: str | None = None
    lon: float
    lat: float
    service_minutes: float = 15.0
    priority: float = 1.0
    window_start_utc: str | None = None
    window_end_utc: str | None = None


class DailyTask(BaseModel):
    """Batch4 task schema; kept separate from the legacy coordinate row."""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=100)
    title: str = Field(min_length=1, max_length=200)
    location: WorkLocation
    earliest_start: str
    latest_finish: str
    expected_duration_minutes: float = Field(gt=0, le=24 * 60)
    priority: float = Field(default=1.0, ge=0)
    workload: str | None = Field(default=None, max_length=200)
    constraints: dict = Field(default_factory=dict)
    provenance: dict = Field(default_factory=dict)


class DailyTaskPlan(BaseModel):
    """User-facing multi-task plan contract for Batch4 scheduling."""

    model_config = ConfigDict(extra="forbid")

    plan_id: str = Field(min_length=1, max_length=100)
    scenario_id: str | None = Field(default=None, min_length=1, max_length=100)
    date: date_type
    worker_type: str = Field(min_length=1, max_length=100)
    worker_count: int = Field(default=1, ge=1, le=4)
    shift_start: str
    shift_end: str
    start_location: WorkLocation
    end_location: WorkLocation | None = None
    break_constraints: dict = Field(default_factory=dict)
    tasks: list[DailyTask] = Field(min_length=1, max_length=100)
    source: Literal["REAL", "EXPERT_REVIEWED", "SCENARIO", "SIMULATED"] = "SCENARIO"
    provenance: dict = Field(default_factory=dict)


class ScheduleReq(BaseModel):
    # A typo in a field name used to be dropped in silence: pydantic's default
    # is to ignore unknown keys, so `{"task_list": [...]}` returned a perfectly
    # good schedule of the *scenario's* tasks and the caller had no way to know
    # their input never arrived. §十七's "empty task submission" is the same
    # failure from the other side. Forbidding extras turns both into a 422
    # naming the field.
    model_config = ConfigDict(extra="forbid")

    scenario_id: str | None = None
    method: str = "heatshield_balanced"
    lambda_heat: float | None = None
    include_rest: bool = False
    # Explicit opt-in. False preserves the legacy Solver contract.
    business_loop: bool = False
    regulation_profile: str | None = None
    station_profile: str | None = None
    daily_max_temperature_c: float | None = None
    temperature_source: str | None = None
    temperature_source_type: str | None = None
    temperature_source_timestamp: str | None = None
    weather_input_verified: bool = False
    temperature_source_verified: bool | None = None
    peak_temperature_window: dict | list[dict] | None = None
    peak_window_source: str | None = None
    sector: str | None = None
    work_mode: str | None = None
    outdoor: bool | None = None
    overtime: bool | None = None
    normal_shift_end: str | None = None
    competition_facing: bool = False
    # Supplying `tasks` replaces the scenario's task list. `None` (absent) means
    # "use the scenario", an empty list is refused below — the two are different
    # requests and collapsing them would make "I forgot to fill the list in"
    # look like "run the demo".
    tasks: list[ScheduleTask] | None = None
    # Batch4's plan-level contract.  If present, it is solved directly and the
    # legacy scenario fields remain untouched for old callers.
    plan: DailyTaskPlan | None = None
    compare_methods: bool = True


def _scenario_path(sid: str) -> Path:
    """Resolve a scenario id by *membership*, never by concatenation.

    The previous version built the path first and asked the filesystem whether
    it existed, which answers a different question: `../../artifacts/v1/run_all_summary`
    is not a scenario, but `ROOT/demo/scenarios/../../artifacts/v1/run_all_summary.json`
    is a real file, so it passed `.exists()` and was read. Listing the directory
    and requiring the id to be one of its stems cannot escape it.

    The directory is listed per request so dropping in a new scenario file does
    not need a restart, and the status stays 404 — an id that names no scenario
    is absent, not malformed.
    """
    valid = {p.stem for p in (ROOT / "demo" / "scenarios").glob("*.json")}
    if sid not in valid:
        raise HTTPException(status_code=404, detail=f"unknown scenario_id {sid}")
    return ROOT / "demo" / "scenarios" / f"{sid}.json"


def _business_loop_scenario_path(sid: str) -> Path:
    if sid == "business_loop_6task":
        path = ROOT / "demo" / "business_loop" / "business_loop_6task.json"
        if path.is_file():
            return path
    return _scenario_path(sid)


def _business_asset(kind: str, requested: str | None) -> Path:
    """Resolve a known mock or verified asset; never accept a user path."""
    value = requested or ("engineering_mock_v1" if kind == "regulation" else "mock_stations")
    try:
        path = regulation_path(value) if kind == "regulation" else station_snapshot_path(value)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return path


def _check_tasks(tasks: list[ScheduleTask]) -> list[dict]:
    """Caller-supplied tasks, validated at the boundary.

    §十七 names "empty task submission" and "infeasible time windows" as cases
    the API must answer clearly. Both are checked here rather than being passed
    down: an empty list reaching the solver produced a 200 describing a schedule
    of zero tasks, which looks like a working feature rather than an empty form,
    and a window with the end before the start is a typo the caller can fix
    faster than they can read a plan built around it.
    """
    if not tasks:
        raise HTTPException(status_code=422, detail=(
            "tasks 是一个空列表。空列表与不传 tasks 是两件事：不传表示"
            "「用场景自带的任务」，传空列表表示「我要提交一批任务，但一个都没填」。"
            "这里是后者，所以拒绝——请填入至少一个任务，或去掉 tasks 字段。"))
    out = []
    for i, t in enumerate(tasks):
        name = t.task_id or f"T{i + 1:02d}"
        ws, we = t.window_start_utc, t.window_end_utc
        if ws:
            _check_ts(ws)
        if we:
            _check_ts(we)
        if ws and we and pd.Timestamp(we) <= pd.Timestamp(ws):
            raise HTTPException(status_code=422, detail=(
                f"任务 {name} 的时间窗结束不晚于开始"
                f"（{ws} → {we}）。这个窗口在任何时刻都不可能满足，"
                f"求解器只会把它算成迟到；请修正窗口，或去掉 window_end_utc "
                f"表示「没有截止时间」。"))
        if t.service_minutes < 0:
            raise HTTPException(status_code=422, detail=(
                f"任务 {name} 的 service_minutes={t.service_minutes} 是负数。"))
        out.append({
            "task_id": name, "lon": float(t.lon), "lat": float(t.lat),
            "service_minutes": float(t.service_minutes),
            "priority": float(t.priority),
            "window_start_utc": ws, "window_end_utc": we,
            # Marked so nothing downstream can present a task the caller typed
            # as one of the shipped demo tasks.
            "source": "user_supplied",
        })
    return out


_DAILY_METHODS = (
    "nearest_neighbour",
    "tsp_distance",
    "heatshield_balanced",
    "heatshield_exposure",
)
_DAILY_LABELS = {
    "nearest_neighbour": "NEAREST_NEIGHBOR",
    "tsp_distance": "DISTANCE_OPTIMAL / OR_TOOLS",
    "heatshield_balanced": "HEAT_AWARE_BALANCED",
    "heatshield_exposure": "HEAT_FIRST",
}


class DailyPlanSelectionReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schedule_run_id: str = Field(min_length=1, max_length=100)
    scenario_id: str | None = Field(default=None, min_length=1, max_length=100)
    selected_strategy: Literal[
        "nearest_neighbour", "tsp_distance",
        "heatshield_balanced", "heatshield_exposure",
    ]


class DailyPlanTaskSetReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_ids: list[str] = Field(min_length=1, max_length=100)
    scenario_id: str | None = Field(default=None, min_length=1, max_length=100)
    task_content_changed: bool = False


class DailyPlanTaskStatusReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=100)
    execution_status: Literal["PENDING", "IN_PROGRESS", "COMPLETED"]
    scenario_id: str | None = Field(default=None, min_length=1, max_length=100)
    worker_id: int | None = Field(default=None, ge=1, le=4)
    note: str | None = Field(default=None, max_length=200)


def _daily_plan_today(now: datetime | None = None) -> str:
    zone = ZoneInfo("Asia/Shanghai")
    instant = now or datetime.now(zone)
    if instant.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return instant.astimezone(zone).date().isoformat()


def _supervisor_scenario_path(scenario_id: str) -> Path:
    """Resolve an explicit Supervisor/Worker demo scene by directory membership."""
    valid = {p.stem for p in _SUPERVISOR_SCENARIO_DIR.glob("*.json")}
    if scenario_id in valid:
        return _SUPERVISOR_SCENARIO_DIR / f"{scenario_id}.json"
    if _TODAY_DEMO_SCENARIO_RE.fullmatch(scenario_id or ""):
        path = _TODAY_DEMO_SCENARIO_DIR / f"{scenario_id}.json"
        if path.is_file():
            return path
    raise HTTPException(status_code=404, detail=f"unknown supervisor scenario_id {scenario_id}")


def _today_demo_scenario_id(now: datetime | None = None) -> str:
    today = _daily_plan_today(now)
    return f"today_demo_{today.replace('-', '')}"


_DEMO_WEATHER_REPLAY_DATE = "2026-07-20"


def _demo_weather_replay(scene: dict) -> dict | None:
    if (scene.get("provenance") or {}).get("weather_mode") != "HISTORICAL_REPLAY":
        return None
    return {
        "date": _DEMO_WEATHER_REPLAY_DATE,
        "departure_utc": local_start_utc(_DEMO_WEATHER_REPLAY_DATE, scene["shift_start"]).isoformat(),
    }


def _resolve_demo_preset(preset_id: str | None) -> tuple[str, str]:
    pid = str(preset_id or "midday_6").strip()
    if pid in _DEMO_PRESETS:
        return pid, _DEMO_PRESETS[pid]["source_scenario_id"]
    for k, meta in _DEMO_PRESETS.items():
        if meta["source_scenario_id"] == pid:
            return k, meta["source_scenario_id"]
    raise HTTPException(status_code=422, detail=f"unknown demo preset {preset_id!r}")


def _create_today_demo_scenario(now: datetime | None = None, *, replay: bool = False,
                                preset_id: str | None = None, force_switch: bool = False) -> dict:
    """Create today's isolated demo copy only after an explicit user action."""
    zone = ZoneInfo("Asia/Shanghai")
    instant = now or datetime.now(zone)
    today = _daily_plan_today(instant)
    scenario_id = _today_demo_scenario_id(instant)
    resolved_preset, source_id = _resolve_demo_preset(preset_id)
    path = _TODAY_DEMO_SCENARIO_DIR / f"{scenario_id}.json"
    if path.is_file():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise HTTPException(status_code=503, detail="today demo scenario is unreadable") from None
        if not _is_today_demo_scenario(existing, scenario_id, today):
            raise HTTPException(status_code=409, detail="today demo provenance does not match")
        existing_source = (existing.get("provenance") or {}).get("derived_from")
        if preset_id is None or (not force_switch and existing_source == source_id):
            if replay and not _demo_weather_replay(existing):
                raise HTTPException(status_code=409, detail={
                    "code": "DEMO_MODE_CONFLICT",
                    "message": "请先退出当前演示，再开始历史演示。",
                })
            if (existing.get("provenance") or {}).get("task_source") != "TODAY_DEMO":
                existing.setdefault("provenance", {})["task_source"] = "TODAY_DEMO"
                _write_today_demo_scenario(path, existing)
            return _load_supervisor_scenario(scenario_id)
        if existing_source == source_id and (not replay or _demo_weather_replay(existing)):
            return _load_supervisor_scenario(scenario_id)
        # Cleanly discard prior isolated demo plan state when switching preset
        plan_path = _DAILY_PLAN_STATE_PATH.with_name(
            f"{_DAILY_PLAN_STATE_PATH.stem}.{scenario_id}{_DAILY_PLAN_STATE_PATH.suffix}"
        )
        plan_path.unlink(missing_ok=True)
        for run_id, run in list(_DAILY_PLAN_RUNS.items()):
            if run.get("scenario_id") == scenario_id:
                _DAILY_PLAN_RUNS.pop(run_id, None)
        _SCHEDULE_JOBS.discard_finished_scenario(scenario_id)
        _DAILY_PLAN_OBSERVED_TASK_IDS_BY_SCENARIO.pop(scenario_id, None)

    source = _load_supervisor_scenario(source_id)
    base_title = str(source.get("scenario_name") or "下沙午间高温错峰道路巡检").split("（")[0].strip()
    shift_window = f"{source.get('shift_start', '13:00')}–{source.get('shift_end', '18:30')}"
    first_dur = int(round(float(((source.get("tasks") or [{}])[0]).get("expected_duration_minutes", 30))))
    payload = dict(source)
    payload["scenario_id"] = scenario_id
    payload["plan_id"] = f"{scenario_id}-daily-plan"
    payload["scenario_name"] = f"{today} {base_title}"
    payload["date"] = today
    payload["source"] = "SCENARIO"
    if isinstance(payload.get("start_location"), dict):
        payload["start_location"] = {
            **payload["start_location"],
            "name": "10号大街（班组集结点）",
        }
    provenance = dict(source.get("provenance") or {})
    provenance.update({
        "derived_from": source_id,
        "demo_preset": resolved_preset,
        "task_source": "TODAY_DEMO",
        "scenario_label": f"{base_title} · 场景任务",
        "real_work_order": False,
        "verified": False,
        "generated_for_local_date": today,
        "disclaimer": (
            f"场景任务，不是真实单位工单。真实公开具名道路位置按连通规则选取；"
            f"每项{first_dur}分钟、{shift_window}工作窗口和集结点为规划假设。"
            "未确认驿站开放时间，默认不自动安排设施休息；通行条件未经现场核实。"
        ),
    })
    payload["provenance"] = provenance
    if replay:
        provenance["weather_mode"] = "HISTORICAL_REPLAY"
    _write_today_demo_scenario(path, payload)
    return _load_supervisor_scenario(scenario_id)


def _is_today_demo_scenario(scene: dict, scenario_id: str, today: str) -> bool:
    """Require explicit generated-demo provenance; IDs/dates alone are insufficient."""
    provenance = scene.get("provenance") or {}
    return bool(
        scene.get("scenario_id") == scenario_id
        and scene.get("date") == today
        and provenance.get("derived_from") in {_TODAY_DEMO_SOURCE_ID, *_LEGACY_TODAY_DEMO_SOURCES}
        and provenance.get("generated_for_local_date") == today
        and provenance.get("real_work_order") is False
    )


def _write_today_demo_scenario(path: Path, payload: dict) -> None:
    _TODAY_DEMO_SCENARIO_DIR.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _persist_demo_activation(scene: dict) -> None:
    """Persist only an explicit user's same-day demo activation, never a key."""
    source = _TODAY_DEMO_SCENARIO_DIR / f"{scene['scenario_id']}.json"
    _write_today_demo_scenario(_TODAY_DEMO_SCENARIO_DIR / "active.json", {
        "schema": "heatshield.demo-activation.v1", "scenario_id": scene["scenario_id"],
        "date": scene["date"], "explicit_user_activation": True,
        "scenario_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
    })


def _restore_demo_activation(today: str) -> None:
    """Called under the activation lock; reject stale/tampered/incomplete state."""
    global _ACTIVE_TODAY_DEMO_ID
    if _ACTIVE_TODAY_DEMO_ID is not None:
        return
    receipt_path = _TODAY_DEMO_SCENARIO_DIR / "active.json"
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        expected_id = f"today_demo_{today.replace('-', '')}"
        if (receipt.get("schema") != "heatshield.demo-activation.v1"
                or receipt.get("explicit_user_activation") is not True
                or receipt.get("date") != today or receipt.get("scenario_id") != expected_id):
            return
        source = _TODAY_DEMO_SCENARIO_DIR / f"{expected_id}.json"
        data = source.read_bytes()
        if hashlib.sha256(data).hexdigest() != receipt.get("scenario_sha256"):
            return
        scene = json.loads(data)
        if _is_today_demo_scenario(scene, expected_id, today):
            _ACTIVE_TODAY_DEMO_ID = expected_id
    except (OSError, ValueError, TypeError, AttributeError):
        # Missing/corrupt state does not activate a demo or alter normal work.
        return


def _supervisor_scenario_product_payload(scene: dict) -> dict:
    scene_provenance = scene.get("provenance") or {}
    task_source = scene_provenance.get("task_source") or (
        "REAL" if scene.get("source") == "REAL" else "HISTORICAL_SCENARIO"
    )
    raw_tasks = []
    for task in scene["tasks"]:
        location = task["location"]
        provenance = task.get("provenance") or {}
        item_task_source = task_source if task_source == "TODAY_DEMO" else (
            provenance.get("task_source") or task_source)
        raw_tasks.append({
            "task_id": task["task_id"],
            "title": task["title"],
            "road_name": location.get("name"),
            "road_id": (task.get("constraints") or {}).get("road_id"),
            "location": location,
            "lon": location["longitude"],
            "lat": location["latitude"],
            "service_minutes": task["expected_duration_minutes"],
            "priority": task.get("priority", 1.0),
            "earliest": task["earliest_start"],
            "latest": task["latest_finish"],
            "note": provenance.get("source_note"),
            "source": "SCENARIO",
            "task_source": item_task_source,
            "provenance": {**provenance, "task_source": item_task_source},
            "constraints": task.get("constraints") or {},
            "workload": task.get("workload"),
        })
    start = scene["start_location"]
    replay = _demo_weather_replay(scene)
    return {
        "scenario_id": scene["scenario_id"],
        "scenario_name": scene["scenario_name"],
        "demo_preset": (scene.get("provenance") or {}).get("demo_preset") or next(
            (k for k, v in _DEMO_PRESETS.items() if v["source_scenario_id"] == (scene.get("provenance") or {}).get("derived_from")),
            None,
        ),
        "worker_count": int(scene.get("worker_count") or 1),
        "date": scene["date"],
        "timezone": scene["timezone"],
        "source": scene["source"],
        "task_source": task_source,
        "shift_start": scene["shift_start"],
        "shift_end": scene["shift_end"],
        "start_utc": replay["departure_utc"] if replay else f"{scene['date']}T{scene['shift_start']}:00+08:00",
        **({"replay": replay} if replay else {}),
        "depot_lonlat": [start["longitude"], start["latitude"]],
        "tasks": raw_tasks,
        "plan": {key: value for key, value in scene.items()
                 if key not in {"scenario_name", "timezone"}},
        "disclaimer": (scene.get("provenance") or {}).get("disclaimer"),
    }


def _load_supervisor_scenario(scenario_id: str) -> dict:
    path = _supervisor_scenario_path(scenario_id)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("scenario_id") != scenario_id:
            raise ValueError("scenario_id does not match its file")
        plan_fields = {
            "plan_id", "scenario_id", "date", "worker_type", "worker_count", "shift_start",
            "shift_end", "start_location", "end_location", "break_constraints",
            "tasks", "source", "provenance",
        }
        plan_data = {key: value for key, value in payload.items() if key in plan_fields}
        plan_data.setdefault("plan_id", f"{scenario_id}-daily-plan")
        plan_data.setdefault("worker_type", "现场作业人员")
        plan = DailyTaskPlan.model_validate(plan_data)
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail=f"supervisor scenario is invalid: {exc}") from None
    except Exception as exc:
        # Pydantic validation errors are surfaced as a controlled asset error;
        # malformed packaged scenes must not become a 500 traceback.
        raise HTTPException(status_code=503, detail=f"supervisor scenario is invalid: {exc}") from None
    normalized = plan.model_dump(mode="json")
    normalized["scenario_name"] = payload.get("scenario_name", scenario_id)
    normalized["timezone"] = payload.get("timezone", "Asia/Shanghai")
    return normalized


def _daily_plan_state_path(scenario_id: str | None = None) -> Path:
    if not scenario_id:
        return _DAILY_PLAN_STATE_PATH
    _supervisor_scenario_path(scenario_id)
    return _DAILY_PLAN_STATE_PATH.with_name(
        f"{_DAILY_PLAN_STATE_PATH.stem}.{scenario_id}{_DAILY_PLAN_STATE_PATH.suffix}"
    )


def _daily_plan_current_task_ids(scenario_id: str | None = None) -> list[str]:
    """Read the task identity from the selected immutable scenario source."""
    if scenario_id:
        tasks = _load_supervisor_scenario(scenario_id).get("tasks", [])
    else:
        # No work-order connector is configured in this candidate. An ordinary
        # entry therefore has no active tasks; demo tasks require an explicit
        # user action and carry their own scenario_id.
        tasks = []
    ids = [str(task.get("task_id") or task.get("id") or "") for task in tasks]
    if any(not task_id for task_id in ids) or len(ids) != len(set(ids)):
        raise HTTPException(status_code=503, detail="current task set is unavailable")
    return sorted(ids)


def _daily_plan_task_hash(tasks: list[dict]) -> str:
    normalized = json.dumps(tasks, ensure_ascii=False, sort_keys=True,
                            separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _daily_plan_current_task_hash(scenario_id: str | None = None) -> str:
    tasks = (_load_supervisor_scenario(scenario_id).get("tasks", [])
             if scenario_id else [])
    return _daily_plan_task_hash(tasks)


def _daily_plan_read_state(scenario_id: str | None = None) -> dict | None:
    path = _daily_plan_state_path(scenario_id)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise HTTPException(status_code=503, detail="daily plan state is unreadable") from None
    if not isinstance(payload, dict) or payload.get("status") not in {"CONFIRMED", "STALE"}:
        raise HTTPException(status_code=503, detail="daily plan state is invalid")
    return payload


def _daily_plan_write_state(payload: dict, scenario_id: str | None = None) -> None:
    """Atomically persist only the small product-state document."""
    path = _daily_plan_state_path(scenario_id or payload.get("scenario_id"))
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temp_path.write_text(
            json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def _daily_plan_public_state(payload: dict | None) -> dict:
    if payload is None:
        return {"status": "UNSCHEDULED", "plan": None, "stale_reason": None}
    if payload.get("status") == "STALE":
        # Do not expose an old sequence to clients that must fail closed.
        return {
            "status": "STALE", "plan": None,
            "stale_reason": payload.get("stale_reason") or "task_set_changed",
        }
    return {"status": "CONFIRMED", "plan": payload, "stale_reason": None}


def _daily_plan_mark_stale(payload: dict, reason: str,
                           scenario_id: str | None = None) -> dict:
    if payload.get("status") != "STALE":
        payload["status"] = "STALE"
        payload["stale_reason"] = reason
        _daily_plan_write_state(payload, scenario_id)
    return payload


def _remember_daily_plan_run(payload: dict) -> str:
    plan = payload.get("plan") or {}
    tasks = plan.get("tasks") or []
    task_ids = [str(task.get("task_id") or "") for task in tasks]
    variants = payload.get("schedule_variants") or {}
    if (
        len(task_ids) != len(set(task_ids))
        or any(not task_id for task_id in task_ids)
        or set(_DAILY_METHODS) != set(variants)
    ):
        raise HTTPException(status_code=409, detail="computed schedule snapshot is incomplete")
    with _DAILY_PLAN_LOCK:
        scenario_id = plan.get("scenario_id")
        observed = (_DAILY_PLAN_OBSERVED_TASK_IDS_BY_SCENARIO.get(scenario_id)
                    if scenario_id else _DAILY_PLAN_OBSERVED_TASK_IDS)
        if observed is not None and sorted(task_ids) != observed:
            raise HTTPException(status_code=409, detail="task set changed while the schedule was running")
    now = time.time()
    for key, value in list(_DAILY_PLAN_RUNS.items()):
        if now - value.get("created_at", 0) > _DAILY_PLAN_RUN_TTL_SECONDS:
            _DAILY_PLAN_RUNS.pop(key, None)
    run_id = uuid4().hex
    _DAILY_PLAN_RUNS[run_id] = {
        "created_at": now,
        "date": str(plan.get("date") or ""),
        "scenario_id": plan.get("scenario_id"),
        "worker_count": int(plan.get("worker_count") or 1),
        "task_ids": task_ids,
        "base_task_ids": _daily_plan_current_task_ids(plan.get("scenario_id")),
        "base_task_hash": _daily_plan_current_task_hash(plan.get("scenario_id")),
        "task_hash": _daily_plan_task_hash(tasks),
        "task_source": (plan.get("provenance") or {}).get("task_source") or plan.get("source"),
        "environment_snapshot_id": (payload.get("provenance") or {}).get(
            "environment_snapshot_id"),
        "forecast_input": (payload.get("provenance") or {}).get("forecast_input"),
        "start_location": plan.get("start_location"),
        "tasks": tasks,
        "variants": variants,
    }
    while len(_DAILY_PLAN_RUNS) > 12:
        oldest = min(_DAILY_PLAN_RUNS, key=lambda key: _DAILY_PLAN_RUNS[key]["created_at"])
        _DAILY_PLAN_RUNS.pop(oldest, None)
    return run_id


def _daily_local_clock(value: str | None) -> str:
    if not value:
        raise HTTPException(status_code=409, detail="selected schedule has no computed start time")
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError
        return stamp.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%H:%M")
    except (TypeError, ValueError):
        raise HTTPException(status_code=409, detail="selected schedule has an invalid start time") from None


def _daily_task_snapshot(run: dict, strategy: str) -> list[dict]:
    variant = run["variants"].get(strategy)
    if not isinstance(variant, dict) or variant.get("method") != strategy:
        raise HTTPException(status_code=409, detail="selected strategy is not in this schedule run")
    task_ids = run["task_ids"]
    if not set(run["base_task_ids"]).issubset(task_ids):
        raise HTTPException(status_code=409, detail="schedule task set does not match current tasks")
    sequence = [str(task_id) for task_id in variant.get("sequence", [])]
    completed = {str(task_id) for task_id in variant.get("completed", [])}
    if len(sequence) != len(task_ids) or set(sequence) != set(task_ids) or completed != set(task_ids):
        raise HTTPException(status_code=409, detail="selected schedule does not cover the current task set")
    plan_tasks = {str(task["task_id"]): task for task in run["tasks"]}
    timeline = {
        str(event.get("task_id")): event
        for event in variant.get("timeline", [])
        if event.get("task_id") is not None
        and event.get("status") == "done"
        and not event.get("kind")
        and str(event.get("task_id")) in plan_tasks
    }
    if set(timeline) != set(task_ids):
        raise HTTPException(status_code=409, detail="selected schedule has no complete task timeline")

    ordered = []
    for index, task_id in enumerate(sequence, start=1):
        task = plan_tasks[task_id]
        event = timeline[task_id]
        location = task.get("location") or {}
        lon, lat = location.get("longitude"), location.get("latitude")
        duration = event.get("service_minutes")
        if (
            lon is None or lat is None
            or not math.isfinite(float(lon)) or not math.isfinite(float(lat))
            or duration is None or not math.isfinite(float(duration))
        ):
            raise HTTPException(status_code=409, detail=f"task {task_id} lacks real schedule data")
        if float(event.get("lateness_minutes") or 0) > 0:
            raise HTTPException(status_code=409, detail=f"task {task_id} exceeds its planned window; adjust the task input and recompute")
        start_utc = event.get("service_start_utc") or event.get("arrival_utc")
        if task.get("latest_finish") and run.get("date") and event.get("departure_utc"):
            deadline = local_start_utc(str(run["date"]), task["latest_finish"])
            if pd.Timestamp(event["departure_utc"]) > deadline:
                raise HTTPException(status_code=409, detail=f"task {task_id} exceeds its planned finish window")
        row = {
            "task_id": task_id,
            "order": index,
            "title": str(task.get("title") or task_id),
            "planned_start": _daily_local_clock(start_utc),
            "planned_start_utc": start_utc,
            "duration_minutes": float(duration),
            "location_name": str(location.get("name") or "地点待确认"),
            "lat": float(lat),
            "lon": float(lon),
        }
        if event.get("departure_utc"):
            row["planned_finish"] = _daily_local_clock(event["departure_utc"])
            row["planned_finish_utc"] = event["departure_utc"]
        for source, target in (("travel_minutes", "travel_minutes"), ("distance_m", "distance_m"),
                               ("waiting_minutes", "waiting_minutes"),
                               ("rhes_at_arrival", "rhes_at_arrival"),
                               ("travel_exposure", "travel_exposure"),
                               ("service_exposure", "service_exposure")):
            value = event.get(source)
            if value is not None and math.isfinite(float(value)):
                row[target] = float(value)
        if event.get("worker_id") is not None:
            row["worker_id"] = int(event["worker_id"])
            row["worker_label"] = str(event.get("worker_label") or f"{int(event['worker_id'])}号队员")
        ordered.append(row)
    return ordered


def _clock_minutes(value: str, field_name: str) -> int:
    """Parse a local HH:MM field without letting pandas silently normalize it."""
    try:
        parts = str(value).split(":")
        if len(parts) != 2:
            raise ValueError
        hour, minute = int(parts[0]), int(parts[1])
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=422,
            detail=f"{field_name} must be a local HH:MM value, got {value!r}",
        ) from None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise HTTPException(
            status_code=422,
            detail=f"{field_name} must be a local HH:MM value, got {value!r}",
        )
    return hour * 60 + minute


def _daily_plan_inputs(plan: DailyTaskPlan) -> tuple[dict, list[dict], tuple[float, float], pd.Timestamp]:
    """Validate and normalize a DailyTaskPlan into the existing Solver shape."""
    shift_start = _clock_minutes(plan.shift_start, "shift_start")
    shift_end = _clock_minutes(plan.shift_end, "shift_end")
    if shift_end <= shift_start:
        raise HTTPException(
            status_code=422,
            detail="shift_end must be later than shift_start on the plan date",
        )
    weather_date = plan.date.isoformat()
    active_demo = False
    if plan.source == "SCENARIO" and _TODAY_DEMO_SCENARIO_RE.fullmatch(plan.scenario_id or ""):
        active = _today_tasks_payload()
        active_demo = active.get("scenario_id") == plan.scenario_id and active["date"] == weather_date
        if active_demo:
            weather_date = (active.get("replay") or {}).get("date", weather_date)
    start_utc = local_start_utc(weather_date, plan.shift_start)
    tasks: list[dict] = []
    seen: set[str] = set()
    for task in plan.tasks:
        if task.task_id in seen:
            raise HTTPException(status_code=422,
                                detail=f"duplicate task_id: {task.task_id}")
        seen.add(task.task_id)
        earliest = _clock_minutes(task.earliest_start,
                                  f"tasks[{task.task_id}].earliest_start")
        latest = _clock_minutes(task.latest_finish,
                                f"tasks[{task.task_id}].latest_finish")
        if latest <= earliest:
            raise HTTPException(
                status_code=422,
                detail=f"task {task.task_id} has an infeasible time window",
            )
        if earliest < shift_start or latest > shift_end:
            raise HTTPException(
                status_code=422,
                detail=(f"task {task.task_id} window must fit inside the plan "
                        f"shift {plan.shift_start}-{plan.shift_end}"),
            )
        if task.expected_duration_minutes > (shift_end - shift_start):
            raise HTTPException(
                status_code=422,
                detail=f"task {task.task_id} duration exceeds the plan shift",
            )
        location = task.location.model_dump(mode="json")
        tasks.append({
            "task_id": task.task_id,
            "title": task.title,
            "lon": float(location["longitude"]),
            "lat": float(location["latitude"]),
            "service_minutes": float(task.expected_duration_minutes),
            "priority": float(task.priority),
            "earliest": task.earliest_start,
            "latest": task.latest_finish,
            "latest_is_finish": True,
            **({"road_id": str(task.constraints["road_id"])}
               if task.constraints.get("road_id") else {}),
            "workload": task.workload,
            "constraints": dict(task.constraints),
            "provenance": dict(task.provenance),
            "source": plan.source,
        })
    start = plan.start_location.model_dump(mode="json")
    depot = (float(start["longitude"]), float(start["latitude"]))
    normalized = plan.model_dump(mode="json")
    if active_demo:
        normalized["provenance"]["task_source"] = "TODAY_DEMO"
    normalized["start_utc"] = start_utc.isoformat()
    normalized["timezone"] = "Asia/Shanghai"
    normalized["scenario_status"] = plan.source
    normalized["synthetic_work_order"] = plan.source in {"SCENARIO", "SIMULATED"}
    return normalized, tasks, depot, start_utc


def _daily_end_leg(solver, result: dict, tasks: list[dict], depot,
                   end_location: WorkLocation | None) -> dict:
    """Price the optional plan end location without counting it as work."""
    if end_location is None:
        return {"status": "NOT_REQUESTED", "leg": None}
    end = end_location.model_dump(mode="json")
    end_node, end_snap = solver.graph.nearest_node(
        float(end["longitude"]), float(end["latitude"])
    )
    by_id = {str(t["task_id"]): t for t in tasks}
    last_id = next(reversed(result.get("completed", [])), None)
    if last_id is None:
        from_node = solver._depot_node(depot)[0]
    else:
        from_node = by_id.get(str(last_id), {}).get("node")
        if from_node is None:
            from_node = solver._depot_node(depot)[0]
    lam = float(result.get("lambda_heat") or 0.0)
    leg = solver._leg(from_node, int(end_node), result.get("end_utc"), lam)
    if not leg.get("found"):
        return {
            "status": "UNREACHABLE",
            "snap_distance_m": float(end_snap),
            "node": int(end_node),
            "leg": None,
        }
    return {
        "status": "COMPUTED",
        "snap_distance_m": float(end_snap),
        "node": int(end_node),
        "leg": {
            "distance_km": float(leg.get("distance_km", 0.0)),
            "travel_minutes": float(leg.get("travel_minutes", 0.0)),
            "exposure_rhes_minutes": float(leg.get("exposure_rhes_minutes", 0.0)),
            "arrival_utc": leg.get("arrival_utc"),
            "edge_ids": leg.get("edge_ids", []),
            "edge_index": leg.get("edge_index", []),
            "from_node": int(from_node),
            "to_node": int(end_node),
        },
    }


def _daily_result_row(result: dict, method: str, baseline: dict | None = None) -> dict:
    end_leg = result.get("end_leg") or {}
    leg = end_leg.get("leg") or {}
    distance_km = float(result.get("total_distance_km", 0.0)) + float(
        leg.get("distance_km", 0.0))
    travel_minutes = float(result.get("total_travel_minutes", 0.0)) + float(
        leg.get("travel_minutes", 0.0))
    travel_exposure = float(result.get("travel_exposure", 0.0)) + float(
        leg.get("exposure_rhes_minutes", 0.0))
    waiting_exposure = float(result.get("waiting_exposure", 0.0))
    total_exposure = travel_exposure + float(result.get("service_exposure", 0.0)) + waiting_exposure
    row = {
        "method": method,
        "algorithm": _DAILY_LABELS[method],
        "completed": int(result.get("n_completed", 0)),
        "uncompleted": list(result.get("uncompleted", [])),
        "distance_km": round(distance_km, 3),
        "travel_minutes": round(travel_minutes, 2),
        "service_minutes": round(float(result.get("total_service_minutes", 0.0)), 2),
        "waiting_minutes": round(float(result.get("total_waiting_minutes", 0.0)), 2),
        "waiting_exposure": round(waiting_exposure, 2),
        "elapsed_minutes": round(float(result.get("total_elapsed_minutes", 0.0))
                                 + float(leg.get("travel_minutes", 0.0)), 2),
        "on_time_completed": int(result.get("on_time_completed", 0)),
        "window_violations": int(result.get("window_violations", 0)),
        "time_accounting": result.get("time_accounting", "legacy-arrival-v1"),
        "total_lateness_minutes": round(float(result.get("total_lateness_minutes", 0.0)), 2),
        "travel_exposure": round(travel_exposure, 2),
        "task_exposure": round(float(result.get("service_exposure", 0.0)), 2),
        "total_exposure": round(total_exposure, 2),
        "mean_rhes": result.get("average_rhes"),
        "peak_rhes": result.get("max_segment_rhes"),
        "objective": round(float(result.get("objective", 0.0)), 3),
        "rest_periods": len(result.get("rest_stops", [])),
        "n_workers": int(result.get("n_workers", 1)),
        "makespan_minutes": round(float(result.get("makespan_minutes", result.get("total_elapsed_minutes", 0.0))), 2),
        "max_worker_exposure": round(float(result.get("max_worker_exposure", total_exposure)), 2),
        "min_worker_exposure": round(float(result.get("min_worker_exposure", total_exposure)), 2),
        "exposure_imbalance_pct": round(float(result.get("exposure_imbalance_pct", 0.0)), 2),
        "order_engine": result.get("order_engine"),
        "lambda_heat": result.get("lambda_heat"),
        "timed_out": bool(result.get("timed_out", False)),
        "optimality": result.get("optimality"),
    }
    if baseline:
        b_exp = float(baseline["total_exposure"])
        b_time = float(baseline["travel_minutes"])
        b_dist = float(baseline["distance_km"])
        row["exposure_reduction_pct"] = round(
            (1.0 - row["total_exposure"] / b_exp) * 100.0, 3) if b_exp else None
        row["time_change_pct"] = round(
            (row["travel_minutes"] / b_time - 1.0) * 100.0, 3) if b_time else None
        row["distance_change_pct"] = round(
            (row["distance_km"] / b_dist - 1.0) * 100.0, 3) if b_dist else None
    return row


def _daily_cache_namespace(plan: dict, environment: dict,
                           include_rest: bool) -> tuple:
    """Build the version scope for request-local route reuse.

    Exact departure time and lambda are part of Solver's leg key. This scope
    carries the remaining inputs that can change a route result: the graph /
    routing implementation, the dated RHES replay and the request constraints.
    """
    snapshot = (
        (environment.get("temporal_context") or {}).get("environment_snapshot_id")
        or environment.get("snapshot_version")
        or environment.get("observation_time_utc")
        or environment.get("requested_time_utc")
        or plan.get("date")
    )
    return (
        "schedule-v2-routing-v1",
        str(plan.get("date")),
        str(environment.get("source") or "UNKNOWN"),
        str(environment.get("status") or "UNKNOWN"),
        str(snapshot),
        "include_rest=" + str(bool(include_rest)),
        "workers=" + str(int(plan.get("worker_count") or 1)),
    )


def _daily_overall_budget_seconds(n_tasks: int) -> float:
    """Return the schedule_v2 request budget, independent of browser timeout."""
    spec = (CFG.get("scheduler") or {}).get(
        "schedule_v2_overall_budget_seconds") or {}
    budget = float(spec.get("default", 120.0))
    for n, seconds in sorted((spec.get("by_task_count") or {}).items(),
                             key=lambda item: int(item[0])):
        if n_tasks >= int(n):
            budget = float(seconds)
    return budget


def _daily_partial_response(plan: dict, tasks: list[dict], environment: dict,
                            temporal_context,
                            raw: dict[str, dict], completed_methods: list[str],
                            method_timings: dict[str, float],
                            cache_stats: dict, reason_code: str,
                            elapsed: float, budget: float) -> JSONResponse:
    """Return an honest incomplete schedule instead of a completed-looking one."""
    comparison = [_daily_result_row(raw[name], name)
                  for name in completed_methods if name in raw]
    return _ok({
        "api_contract": "schedule_v2",
        "status": "PARTIAL",
        "reason_code": reason_code,
        "message": "Schedule comparison stopped before all methods completed.",
        "plan": plan,
        "comparison": comparison,
        "completed_methods": list(completed_methods),
        "required_methods": list(_DAILY_METHODS),
        "metrics": {
            "task_completion": {"completed": 0, "total": len(tasks), "rate": 0.0},
        },
        "provenance": {
            "task_source": (plan.get("provenance") or {}).get("task_source") or plan["source"],
            "scenario_status": plan["scenario_status"],
            "real_work_order": plan["source"] == "REAL",
            "rhes_profile": environment.get("heat_basis", "HISTORICAL_REPLAY"),
            "rhes_source": environment.get("source"),
            "environment_status": environment.get("status"),
            "environment_observation_time": environment.get("observation_time_utc"),
            "environment_snapshot_id": (
                (environment.get("temporal_context") or {}).get("environment_snapshot_id")
                or environment.get("snapshot_version")
                or environment.get("observation_time_utc")
            ),
            "temporal_class": temporal_context.mode,
            "forecast_input": temporal_context.metadata_dict().get("forecast_input"),
            "time_dependent_cost": True,
            "algorithm_outputs_are_computed": True,
        },
        "performance": {
            "status": "PARTIAL",
            "reason_code": reason_code,
            "elapsed_seconds": round(elapsed, 3),
            "overall_budget_seconds": budget,
            "completed_methods": list(completed_methods),
            "method_seconds": method_timings,
            "route_cache": cache_stats,
        },
        "scientific_boundary": DISCLAIMER,
    })


_EDGE_WGS84_CACHE: dict[int, list[list[float]]] = {}


def _edge_wgs84_coords(graph, edge_idx: int) -> list[list[float]]:
    hit = _EDGE_WGS84_CACHE.get(edge_idx)
    if hit is not None:
        return hit
    from pyproj import Transformer
    tr = getattr(graph, "_tr_to_4326", None)
    if tr is None:
        tr = Transformer.from_crs(32651, 4326, always_xy=True)
        graph._tr_to_4326 = tr
    geom = graph.edges[edge_idx].geometry
    pts = []
    for x, y in geom.coords:
        lon, lat = tr.transform(x, y)
        pts.append([round(float(lon), 6), round(float(lat), 6)])
    _EDGE_WGS84_CACHE[edge_idx] = pts
    return pts


def _enrich_legs_with_coords(legs: list[dict]) -> list[dict]:
    graph = _STATE.get("graph")
    if graph is None or not legs:
        return legs
    out = []
    for leg in legs:
        eidxs = leg.get("edge_index") or []
        coords: list[list[float]] = []
        for ei in eidxs:
            if 0 <= int(ei) < len(graph.edges):
                seg = _edge_wgs84_coords(graph, int(ei))
                if not seg:
                    continue
                if coords and seg[0] != coords[-1] and seg[-1] == coords[-1]:
                    seg = list(reversed(seg))
                for pt in seg:
                    if not coords or coords[-1] != pt:
                        coords.append(pt)
        if len(coords) > 28:
            step = max(1, (len(coords) - 1) // 24)
            sampled = coords[::step]
            if sampled[-1] != coords[-1]:
                sampled.append(coords[-1])
            coords = sampled
        out.append({**leg, "coords": coords})
    return out


def _daily_public_result(result: dict, row: dict) -> dict:
    """Keep the full selected timeline while giving the UI stable summary keys."""
    worker_plans = []
    for wp in result.get("worker_plans") or []:
        worker_plans.append({
            **wp,
            "legs": _enrich_legs_with_coords(wp.get("legs") or []),
        })
    return {
        "method": row["method"],
        "algorithm": row["algorithm"],
        "sequence": result.get("sequence", []),
        "completed": result.get("completed", []),
        "uncompleted": result.get("uncompleted", []),
        "timeline": result.get("timeline", []),
        "legs": _enrich_legs_with_coords(result.get("legs", [])),
        "end_leg": result.get("end_leg"),
        "rest_stops": result.get("rest_stops", []),
        "n_workers": int(result.get("n_workers", 1)),
        "worker_plans": worker_plans,
        "metrics": row,
        "objective_components": result.get("objective_components"),
        "optimality": result.get("optimality"),
        "optimality_note": result.get("optimality_note"),
        "timed_out": result.get("timed_out", False),
        "solve_seconds": result.get("solve_seconds"),
        "depot_snap_m": result.get("depot_snap_m"),
    }


def _solve_daily_plan(req: ScheduleReq, *, progress=None, cancelled=None) -> dict:
    """Run the Batch4 plan contract over the existing live scheduler."""
    plan, tasks, depot, start_utc = _daily_plan_inputs(req.plan)
    s = state()
    # Bind the unchanged Solver algorithm to the data mode matching the plan
    # timestamp: current/future schedules need live/forecast RHES, while only
    # dates inside packaged coverage use the frozen historical profile.
    temporal_context, heat, environment = _route_temporal_context(start_utc)
    include_rest = bool(req.include_rest or (plan.get("break_constraints") or {}).get(
        "include_rest", False))
    deadline = solve_budget_seconds(len(tasks))
    overall_budget = _daily_overall_budget_seconds(len(tasks))
    solve_started = time.perf_counter()
    overall_deadline = solve_started + overall_budget
    raw: dict[str, dict] = {}
    completed_methods: list[str] = []
    method_timings: dict[str, float] = {}
    partial_reason: str | None = None
    solver = (s["solver"] if temporal_context.mode == "HISTORICAL" else Solver(
        cfg=s["solver"].cfg, graph=s["graph"], heat=heat))
    solver.begin_request_cache(_daily_cache_namespace(plan, environment, include_rest),
                               cancelled=cancelled)
    try:
        for method in _DAILY_METHODS:
            if cancelled is not None and cancelled():
                partial_reason = "USER_CANCELLED"
                break
            remaining = overall_deadline - time.perf_counter()
            if remaining <= 0:
                partial_reason = "TIME_BUDGET_EXCEEDED"
                break
            method_started = time.perf_counter()
            if progress is not None:
                progress(method, completed_methods)
            result = solver.solve(
                tasks, depot, start_utc, method=method,
                lambda_heat=req.lambda_heat if method.startswith("heatshield_")
                and req.lambda_heat is not None else None,
                include_rest=include_rest,
                deadline_seconds=min(deadline, remaining),
                n_workers=int(plan.get("worker_count") or 1),
            )
            result["end_leg"] = _daily_end_leg(
                solver, result, tasks, depot, req.plan.end_location)
            raw[method] = result
            method_timings[method] = round(time.perf_counter() - method_started, 3)
            if result.get("timed_out"):
                partial_reason = "TIME_BUDGET_EXCEEDED"
                break
            completed_methods.append(method)
            if progress is not None:
                progress(method, completed_methods)
            if time.perf_counter() >= overall_deadline:
                partial_reason = "TIME_BUDGET_EXCEEDED"
                break
    finally:
        cache_stats = solver.end_request_cache()

    elapsed = time.perf_counter() - solve_started
    if partial_reason or len(completed_methods) != len(_DAILY_METHODS):
        return _daily_partial_response(
            plan, tasks, environment, temporal_context, raw, completed_methods, method_timings,
            cache_stats, partial_reason or "TIME_BUDGET_EXCEEDED", elapsed,
            overall_budget)

    first_rows = [_daily_result_row(raw[m], m) for m in _DAILY_METHODS]
    distance_rows = [r for r in first_rows if r["method"] in {
        "nearest_neighbour", "tsp_distance"}]
    baseline = min(distance_rows, key=lambda r: (r["distance_km"], r["travel_minutes"]))
    rows = [_daily_result_row(raw[m], m, baseline) for m in _DAILY_METHODS]
    heat_rows = [r for r in rows if r["method"].startswith("heatshield_")]
    selected_row = min(heat_rows, key=lambda r: (
        len(tasks) - r["completed"], r["window_violations"], r["total_lateness_minutes"],
        float(r["total_exposure"]), float(r["objective"]), r["travel_minutes"]))
    selected = raw[selected_row["method"]]
    selected_metrics = selected_row
    obj_cfg = CFG["scheduler"]["objectives"]
    selected_metrics["objective_components"] = {
        "travel_cost": round(float(obj_cfg["alpha_travel"]) * selected_row["travel_minutes"], 3),
        "waiting_cost": round(float(obj_cfg["alpha_travel"]) * selected_row["waiting_minutes"], 3),
        "heat_exposure_cost": round(float(obj_cfg["beta_exposure"]) * selected_row["total_exposure"], 3),
        "lateness_penalty": round(float(obj_cfg["gamma_lateness"]) * selected_row["total_lateness_minutes"], 3),
        "uncompleted_priority_penalty": round(
            float(obj_cfg["delta_uncompleted"]) * len(selected_row["uncompleted"]), 3),
    }
    selected["objective_components"] = selected_metrics["objective_components"]

    break_constraints = plan.get("break_constraints") or {}
    if include_rest and selected.get("rest_stops"):
        rest_plan = {
            "status": "SIMULATED_EXPERIMENT",
            "rest_required": False,
            "rest_recommended": True,
            "mandatory_claim_allowed": False,
            "events": selected.get("rest_stops", []),
            "reason": "Cooling stops are simulated scheduler candidates, not verified facilities.",
            "constraints": break_constraints,
        }
    else:
        rest_plan = {
            "status": "POLICY_NOT_VERIFIED",
            "rest_required": False,
            "rest_recommended": False,
            "mandatory_claim_allowed": False,
            "events": [],
            "reason": "No verified regulation profile was supplied; no mandatory rest is claimed.",
            "constraints": break_constraints,
        }
    regulation = {
        "status": "POLICY_NOT_VERIFIED",
        "authority_status": "NOT_SUPPLIED",
        "hard_constraints_applied": False,
        "source": None,
        "reason": "DailyTaskPlan scheduling does not invent legal or occupational rules.",
    }
    comparison = rows
    return _ok({
        "api_contract": "schedule_v2",
        "status": "COMPUTED",
        "plan": plan,
        "task_order": selected.get("sequence", []),
        "baseline_schedule": _daily_public_result(raw[baseline["method"]], baseline),
        "heatshield_schedule": _daily_public_result(selected, selected_row),
        "comparison": comparison,
        # These are the same four live Solver results already computed above.
        # Daily Plan selection stores one of them; it never re-solves or reorders.
        "schedule_variants": {
            method: _daily_public_result(raw[method], row)
            for method, row in zip(_DAILY_METHODS, rows)
        },
        "selected_case": {
            "label": "SELECTED DEMONSTRATION CASE",
            "method": selected_row["method"],
            "algorithm": selected_row["algorithm"],
            "selection_rule": "fewest uncompleted tasks, then window violations and lateness; then lowest computed RHES exposure, objective and travel time among heat-aware methods",
        },
        "ablation": {
            "distance_only": next(r for r in rows if r["method"] == baseline["method"]),
            "heat_aware_balanced": next(r for r in rows if r["method"] == "heatshield_balanced"),
            "heat_first": next(r for r in rows if r["method"] == "heatshield_exposure"),
            "reading": "Heat contribution is reported as a model comparison; it is not a causal safety or productivity claim.",
        },
        "metrics": {
            "task_completion": {
                "completed": selected_row["completed"],
                "total": len(tasks),
                "rate": round(selected_row["completed"] / len(tasks), 4) if tasks else 0.0,
            },
            "total_distance_km": selected_row["distance_km"],
            "total_travel_time_minutes": selected_row["travel_minutes"],
            "service_time_minutes": selected_row["service_minutes"],
            "waiting_time_minutes": selected_row["waiting_minutes"],
            "elapsed_time_minutes": selected_row["elapsed_minutes"],
            "cumulative_rhes_exposure": selected_row["total_exposure"],
            "mean_rhes": selected_row["mean_rhes"],
            "peak_rhes": selected_row["peak_rhes"],
            "rule_violations": selected_row["window_violations"],
            "rest_periods": selected_row["rest_periods"],
            "objective_components": selected_metrics["objective_components"],
        },
        "timeline": selected.get("timeline", []),
        "rest_plan": rest_plan,
        "regulation": regulation,
        "provenance": {
            "task_source": (plan.get("provenance") or {}).get("task_source") or plan["source"],
            "scenario_status": plan["scenario_status"],
            "real_work_order": plan["source"] == "REAL",
            "rhes_profile": environment.get("heat_basis", temporal_context.heat_basis),
            "rhes_source": environment.get("source"),
            "environment_status": environment.get("status"),
            "environment_observation_time": environment.get("observation_time_utc"),
            "environment_snapshot_id": temporal_context.environment_snapshot_id,
            "forecast_input": temporal_context.metadata_dict().get("forecast_input"),
            "environment_temporal_class": temporal_context.mode,
            "environment_valid_time": {
                "from": temporal_context.valid_from,
                "to": temporal_context.valid_to,
            },
            "environment_sources": environment.get("environment_sources", []),
            "time_dependent_cost": True,
            "time_accounting": "wait-service-integral-v2",
            "window_semantics": "earliest service start; soft latest service finish; late plans cannot be confirmed",
            "algorithm_outputs_are_computed": True,
        },
        "performance": {
            "status": "COMPLETED",
            "elapsed_seconds": round(elapsed, 3),
            "overall_budget_seconds": overall_budget,
            "completed_methods": list(completed_methods),
            "method_seconds": method_timings,
            "route_cache": cache_stats,
        },
        "human_verification_required": bool(
            plan["source"] in {"REAL", "EXPERT_REVIEWED"}
            and not plan.get("provenance", {}).get("verified", False)
        ),
        "scientific_boundary": DISCLAIMER,
    })


@app.get("/api/daily-plan")
def get_daily_plan(scenario_id: str | None = Query(default=None)):
    """Read today's confirmed arrangement, failing closed on date/task drift."""
    with _DAILY_PLAN_LOCK:
        payload = _daily_plan_read_state(scenario_id)
        if payload is None:
            return _ok(_daily_plan_public_state(None))
        if payload.get("scenario_id") != scenario_id:
            payload = _daily_plan_mark_stale(payload, "scenario_changed", scenario_id)
        elif payload.get("date") != _daily_plan_today():
            payload = _daily_plan_mark_stale(payload, "date_changed", scenario_id)
        elif sorted(payload.get("base_task_ids") or []) != _daily_plan_current_task_ids(scenario_id):
            payload = _daily_plan_mark_stale(payload, "task_set_changed", scenario_id)
        elif (payload.get("base_task_hash")
              and payload["base_task_hash"] != _daily_plan_current_task_hash(scenario_id)):
            payload = _daily_plan_mark_stale(payload, "task_set_changed", scenario_id)
        return _ok(_daily_plan_public_state(payload))


@app.post("/api/daily-plan/select")
def select_daily_plan(req: DailyPlanSelectionReq):
    """Confirm one strategy from a recent, complete /api/schedule response."""
    with _DAILY_PLAN_LOCK:
        run = _DAILY_PLAN_RUNS.get(req.schedule_run_id)
        if run is None or time.time() - run.get("created_at", 0) > _DAILY_PLAN_RUN_TTL_SECONDS:
            _DAILY_PLAN_RUNS.pop(req.schedule_run_id, None)
            raise HTTPException(status_code=409, detail="schedule result expired; generate it again")
        scenario_id = run.get("scenario_id")
        if req.scenario_id != scenario_id:
            raise HTTPException(status_code=409, detail="scenario changed; generate its arrangement again")
        today = _daily_plan_today()
        if run.get("date") != today:
            raise HTTPException(status_code=409, detail="schedule date changed; generate today's arrangement again")
        if sorted(run.get("base_task_ids") or []) != _daily_plan_current_task_ids(scenario_id):
            raise HTTPException(status_code=409, detail="current task set changed; generate today's arrangement again")
        if run.get("base_task_hash") != _daily_plan_current_task_hash(scenario_id):
            raise HTTPException(status_code=409, detail="current task data changed; generate today's arrangement again")
        observed = (_DAILY_PLAN_OBSERVED_TASK_IDS_BY_SCENARIO.get(scenario_id)
                    if scenario_id else _DAILY_PLAN_OBSERVED_TASK_IDS)
        if observed is not None and sorted(run.get("task_ids") or []) != observed:
            raise HTTPException(status_code=409, detail="Supervisor task set changed; generate today's arrangement again")
        tasks = _daily_task_snapshot(run, req.selected_strategy)
        prior = _daily_plan_read_state(scenario_id)
        prior_status_by_id: dict[str, dict] = {}
        if prior and prior.get("date") == today and prior.get("scenario_id") == scenario_id:
            for pt in (prior.get("tasks") or []):
                if pt.get("execution_status") in {"IN_PROGRESS", "COMPLETED"}:
                    prior_status_by_id[str(pt.get("task_id"))] = pt
        for t in tasks:
            tid = str(t["task_id"])
            old = prior_status_by_id.get(tid)
            if old:
                t["execution_status"] = old.get("execution_status", "PENDING")
                if old.get("completed_at"):
                    t["completed_at"] = old["completed_at"]
                if old.get("completed_order") is not None:
                    t["completed_order"] = old["completed_order"]
            else:
                t["execution_status"] = "PENDING"
        completed_cnt = sum(1 for t in tasks if t.get("execution_status") == "COMPLETED")
        in_prog_cnt = sum(1 for t in tasks if t.get("execution_status") == "IN_PROGRESS")
        selected_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        variant = run["variants"].get(req.selected_strategy) or {}
        payload = {
            "date": today,
            "scenario_id": scenario_id,
            "status": "CONFIRMED",
            "selected_strategy": req.selected_strategy,
            "worker_count": int(variant.get("n_workers") or run.get("worker_count") or 1),
            "start_location": run.get("start_location"),
            "legs": variant.get("legs") or [],
            "worker_plans": [
                {
                    "worker_id": wp.get("worker_id"),
                    "worker_label": wp.get("worker_label"),
                    "sequence": wp.get("sequence", []),
                    "distance_km": wp.get("distance_km"),
                    "elapsed_minutes": wp.get("elapsed_minutes"),
                    "total_exposure": wp.get("total_exposure"),
                    "legs": wp.get("legs") or [],
                }
                for wp in (variant.get("worker_plans") or [])
            ],
            "rest_stops": variant.get("rest_stops") or [],
            "execution_summary": {
                "completed_count": completed_cnt,
                "in_progress_count": in_prog_cnt,
                "total_count": len(tasks),
            },
            "generated_at": datetime.fromtimestamp(run["created_at"], timezone.utc).isoformat(timespec="seconds"),
            "selected_at": selected_at,
            "tasks": tasks,
            # Internal validation snapshots; never contain credentials or algorithms.
            "task_ids": list(run["task_ids"]),
            "base_task_ids": list(run["base_task_ids"]),
            "task_hash": run["task_hash"],
            "base_task_hash": run["base_task_hash"],
            "environment_snapshot_id": run.get("environment_snapshot_id"),
            "forecast_input": run.get("forecast_input"),
            "schedule_run_id": req.schedule_run_id,
            "task_source": run.get("task_source") or "SCENARIO",
        }
        _daily_plan_write_state(payload, scenario_id)
        _publish_realtime_event(
            "PLAN_CONFIRMED",
            scenario_id=scenario_id,
            selected_strategy=req.selected_strategy,
            worker_count=payload["worker_count"],
            task_count=len(tasks),
        )
        return _ok({"status": "CONFIRMED", "plan": payload, "stale_reason": None})


@app.post("/api/daily-plan/task-status")
def update_daily_plan_task_status(req: DailyPlanTaskStatusReq):
    """Update field execution status (PENDING / IN_PROGRESS / COMPLETED) of a confirmed task."""
    with _DAILY_PLAN_LOCK:
        scenario_id = req.scenario_id
        payload = _daily_plan_read_state(scenario_id)
        if payload is None or payload.get("status") != "CONFIRMED":
            raise HTTPException(status_code=409, detail="today's plan is not confirmed")
        if payload.get("date") != _daily_plan_today():
            payload = _daily_plan_mark_stale(payload, "date_changed", scenario_id)
            raise HTTPException(status_code=409, detail="daily plan date changed")
        tasks = payload.get("tasks") or []
        target = next((t for t in tasks if str(t.get("task_id")) == req.task_id), None)
        if target is None:
            raise HTTPException(status_code=404, detail=f"task {req.task_id} not in confirmed plan")
        now_sh = datetime.now(ZoneInfo("Asia/Shanghai"))
        target["execution_status"] = req.execution_status
        target["updated_at_utc"] = now_sh.astimezone(timezone.utc).isoformat(timespec="seconds")
        if req.note is not None:
            target["execution_note"] = req.note
        if req.execution_status == "COMPLETED":
            target["completed_at"] = now_sh.strftime("%H:%M")
            max_ord = max(
                (int(t.get("completed_order") or 0) for t in tasks if str(t.get("task_id")) != req.task_id and t.get("execution_status") == "COMPLETED"),
                default=0,
            )
            if not target.get("completed_order"):
                target["completed_order"] = max_ord + 1
            if req.worker_id is not None:
                target["completed_worker_id"] = int(req.worker_id)
        elif req.execution_status == "IN_PROGRESS":
            target["started_at"] = now_sh.strftime("%H:%M")
            target.pop("completed_at", None)
            target.pop("completed_order", None)
        else:
            target.pop("started_at", None)
            target.pop("completed_at", None)
            target.pop("completed_order", None)

        completed_cnt = sum(1 for t in tasks if t.get("execution_status") == "COMPLETED")
        in_prog_cnt = sum(1 for t in tasks if t.get("execution_status") == "IN_PROGRESS")
        payload["execution_summary"] = {
            "completed_count": completed_cnt,
            "in_progress_count": in_prog_cnt,
            "total_count": len(tasks),
        }
        _daily_plan_write_state(payload, scenario_id)
        _publish_realtime_event(
            "TASK_STATUS_UPDATED",
            scenario_id=scenario_id,
            task_id=req.task_id,
            task_title=target.get("title"),
            execution_status=req.execution_status,
            completed_count=completed_cnt,
            total_count=len(tasks),
        )
        return _ok(_daily_plan_public_state(payload))


@app.post("/api/daily-plan/invalidate")
def invalidate_daily_plan(req: DailyPlanTaskSetReq):
    """Record a Supervisor task-set change and make any prior order unusable."""
    if len(req.task_ids) != len(set(req.task_ids)):
        raise HTTPException(status_code=422, detail="task_ids must be unique")
    with _DAILY_PLAN_LOCK:
        global _DAILY_PLAN_OBSERVED_TASK_IDS
        scenario_id = req.scenario_id
        _daily_plan_state_path(scenario_id)
        if scenario_id:
            _DAILY_PLAN_OBSERVED_TASK_IDS_BY_SCENARIO[scenario_id] = sorted(req.task_ids)
        else:
            _DAILY_PLAN_OBSERVED_TASK_IDS = sorted(req.task_ids)
        for run_id, run in list(_DAILY_PLAN_RUNS.items()):
            if run.get("scenario_id") != scenario_id:
                continue
            observed = (_DAILY_PLAN_OBSERVED_TASK_IDS_BY_SCENARIO.get(scenario_id)
                        if scenario_id else _DAILY_PLAN_OBSERVED_TASK_IDS)
            if req.task_content_changed or sorted(run.get("task_ids") or []) != observed:
                _DAILY_PLAN_RUNS.pop(run_id, None)
        payload = _daily_plan_read_state(scenario_id)
        if payload is None:
            return _ok(_daily_plan_public_state(None))
        was_stale = payload.get("status") == "STALE"
        if payload.get("date") != _daily_plan_today():
            payload = _daily_plan_mark_stale(payload, "date_changed", scenario_id)
        elif sorted(payload.get("base_task_ids") or []) != _daily_plan_current_task_ids(scenario_id):
            payload = _daily_plan_mark_stale(payload, "task_set_changed", scenario_id)
        elif sorted(req.task_ids) != sorted(payload.get("task_ids") or []):
            payload = _daily_plan_mark_stale(payload, "task_set_changed", scenario_id)
        elif req.task_content_changed:
            payload = _daily_plan_mark_stale(payload, "task_content_changed", scenario_id)
        # A repeated sync may still see an old stale plan after recomputation.
        if not was_stale and payload.get("status") == "STALE":
            for run_id, run in list(_DAILY_PLAN_RUNS.items()):
                if run.get("scenario_id") == scenario_id:
                    _DAILY_PLAN_RUNS.pop(run_id, None)
            _publish_realtime_event("PLAN_INVALIDATED", scenario_id=scenario_id)
        return _ok(_daily_plan_public_state(payload))


@app.post("/api/schedule/jobs", status_code=202)
def api_schedule_job(req: ScheduleReq,
                     request_id: str | None = Header(default=None, alias="X-Request-ID",
                         min_length=16, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")):
    if req.plan is None or req.scenario_id is not None or req.tasks is not None:
        raise HTTPException(422, detail="background scheduling requires a DailyTaskPlan only")
    # Validate before accepting CPU work. Deep copy protects the in-flight input.
    _daily_plan_inputs(req.plan)
    request = req.model_copy(deep=True)

    def compute(progress, cancelled):
        response = _solve_daily_plan(request, progress=progress, cancelled=cancelled)
        payload = json.loads(response.body)
        if payload.get("status") == "COMPUTED" and not cancelled():
            payload["schedule_run_id"] = _remember_daily_plan_run(payload)
        return payload

    return _SCHEDULE_JOBS.start(request_id or uuid4().hex, request.model_dump(mode="json"), compute)


@app.get("/api/schedule/jobs/{job_id}")
def api_schedule_job_status(job_id: str):
    return _SCHEDULE_JOBS.get(job_id)


@app.post("/api/schedule/jobs/{job_id}/cancel")
def api_schedule_job_cancel(job_id: str):
    return _SCHEDULE_JOBS.cancel(job_id)


@app.post("/api/schedule")
def api_schedule(req: ScheduleReq):
    if req.plan is not None:
        if req.scenario_id is not None or req.tasks is not None:
            raise HTTPException(
                status_code=422,
                detail="plan is mutually exclusive with scenario_id and legacy tasks",
            )
        if not _SCHEDULE_V2_LOCK.acquire(blocking=False):
            raise HTTPException(
                status_code=409,
                detail={
                    "status": "REJECTED",
                    "code": "SCHEDULE_BUSY",
                    "message": "Another schedule_v2 computation is already running.",
                },
            )
        try:
            response = _solve_daily_plan(req)
            if isinstance(response, JSONResponse) and response.status_code == 200:
                payload = json.loads(response.body)
                if payload.get("status") == "COMPUTED":
                    payload["schedule_run_id"] = _remember_daily_plan_run(payload)
                    return _ok(payload)
            return response
        finally:
            _SCHEDULE_V2_LOCK.release()
    if req.scenario_id is None:
        raise HTTPException(
            status_code=422,
            detail="provide scenario_id for the legacy API or plan for schedule_v2",
        )
    s = state()
    scenario_path = (
        _business_loop_scenario_path(req.scenario_id)
        if req.business_loop else _scenario_path(req.scenario_id)
    )
    sc = load_scenario(scenario_path)
    environment = _historical_scenario_environment(sc)
    tasks = _check_tasks(req.tasks) if req.tasks is not None else sc["tasks"]
    t0 = time.time()
    method = _check_method(req.method)
    lambda_heat = _check_lambda(req.lambda_heat)
    if req.business_loop:
        regulation_path = _business_asset("regulation", req.regulation_profile)
        station_path = _business_asset("station", req.station_profile)
        profile = load_regulation_profile(regulation_path)
        repository = load_station_snapshot(station_path)
        business_cfg = CFG.get("business_loop") or {}
        weather_verified = (
            req.temperature_source_verified
            if req.temperature_source_verified is not None
            else req.weather_input_verified
        )
        res = run_business_loop(
            s["solver"],
            tasks,
            tuple(sc["depot_lonlat"]),
            sc["start_utc"],
            profile=profile,
            station_repository=repository,
            method=method,
            lambda_heat=lambda_heat,
            deadline_seconds=solve_budget_seconds(len(tasks)),
            max_station_snap_distance_m=float(
                business_cfg.get("max_station_snap_distance_m", 60.0)
            ),
            station_top_k=int(business_cfg.get("station_top_k", 3)),
            regulation_context={
                "daily_max_temperature_c": req.daily_max_temperature_c,
                "temperature_source": req.temperature_source,
                "temperature_source_type": req.temperature_source_type,
                "temperature_source_timestamp": req.temperature_source_timestamp,
                "weather_input_verified": bool(weather_verified),
                "peak_temperature_window": req.peak_temperature_window,
                "peak_window_source": req.peak_window_source,
                "sector": req.sector,
                "work_mode": req.work_mode,
                "outdoor": req.outdoor,
                "overtime": req.overtime,
                "normal_shift_end": req.normal_shift_end,
            },
            competition_facing=req.competition_facing,
        )
    else:
        res = s["solver"].solve(
            tasks,
            tuple(sc["depot_lonlat"]),
            sc["start_utc"],
            method=method,
            lambda_heat=lambda_heat,
            include_rest=req.include_rest,
            deadline_seconds=solve_budget_seconds(len(tasks)),
        )
    res["scenario_id"] = req.scenario_id
    res["scenario_note"] = sc.get("disclaimer")
    res["elapsed_seconds"] = round(time.time() - t0, 2)
    # Which task list was actually solved. Without it, a response to a
    # caller-supplied list is indistinguishable from a response about the
    # scenario, and the two have different task names in them.
    res["task_source"] = "user_supplied" if req.tasks is not None else "scenario"
    res["n_tasks"] = len(tasks)
    res["environment_status"] = {
        "status": environment.get("status"),
        "source": environment.get("source"),
        "rhes_refresh": environment.get("rhes_refresh"),
    }
    return _ok(res)


@app.get("/api/stations")
def api_stations(snapshot_id: str = "stations_hangzhou_2025_07"):
    """Expose the full station snapshot with incompleteness visible."""
    try:
        repository = load_station_snapshot(snapshot_id)
        metadata = load_station_metadata(snapshot_id)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    payload = repository.to_dict()
    payload["snapshot_provenance"] = metadata
    payload["selection_policy"] = {
        "real_coordinate_status_allowed": ["VERIFIED", "PROBABLE"],
        "competition_facing_allowed": ["VERIFIED"],
        "unresolved_is_not_open": True,
    }
    return _ok(payload)


class CompareReq(BaseModel):
    scenario_id: str


@app.post("/api/schedule/compare")
def api_compare(req: CompareReq):
    from heatshield_v1.scheduler import compare

    s = state()
    sc = load_scenario(_scenario_path(req.scenario_id))
    environment = _historical_scenario_environment(sc)
    df = compare(sc, s["solver"],
                 deadline_seconds=solve_budget_seconds(len(sc["tasks"])))
    # `baseline` names the row every percentage is relative to. That the row is
    # *called* `tsp_distance` is not evidence that OR-Tools produced it, so the
    # engine travels with it: a reader can tell a real baseline from a fallback
    # without having to know which failures are possible.
    #
    # Which row it *is* comes from the comparison, not from this endpoint: the
    # baseline is the shortest distance-only tour, and on some instances that is
    # nearest-neighbour rather than the OR-Tools row. Naming it here as a
    # constant would have re-hardcoded the assumption `compare` just dropped.
    baseline_name = (str(df.baseline_method.iloc[0])
                     if "baseline_method" in df.columns and not df.empty else None)
    base = df[df.method == baseline_name] if baseline_name else df.iloc[0:0]
    return _ok({
        "scenario_id": req.scenario_id,
        "methods": json.loads(df.to_json(orient="records")),
        "baseline": baseline_name,
        "baseline_engine": (str(base.iloc[0].order_engine) if not base.empty else None),
        "reading": ("Percentages are computed from this run, not fixed. "
                    "Negative exposure_reduction_pct means the heat-aware schedule "
                    "did not reduce modelled exposure on this instance."),
        "environment_status": {
            "status": environment.get("status"),
            "source": environment.get("source"),
            "rhes_refresh": environment.get("rhes_refresh"),
        },
    })


# ------------------------------------------------------------------------ model
@lru_cache(maxsize=1)
def _model_payload() -> str:
    mm = P["models_dir"] / "model_metadata.json"
    if not mm.exists():
        return json.dumps({"error": "model_metadata.json not found — run train_models"})
    meta = json.loads(mm.read_text(encoding="utf-8"))
    for name in ("model_cv_results", "feature_importance", "model_target_comparison"):
        f = P["artifacts_dir"] / f"{name}.csv"
        if f.exists():
            df = pd.read_csv(f)
            meta[name] = json.loads(df.to_json(orient="records"))
    out = {"model_metadata": meta, "disclaimer": DISCLAIMER}
    from heatshield_v1.common import _json_default
    return json.dumps(out, ensure_ascii=False, default=_json_default)


@app.get("/api/model")
def model():
    return JSONResponse(json.loads(_model_payload()))


@app.get("/api/graph")
def graph_stats():
    f = P["artifacts_dir"] / "graph_stats.json"
    if not f.exists():
        return _ok(state()["graph"].stats())
    return _ok(json.loads(f.read_text(encoding="utf-8")))


@app.get("/api/build")
def build_summary():
    f = P["artifacts_dir"] / "v1_build_summary.json"
    if not f.exists():
        raise HTTPException(status_code=404, detail="run build_artifacts first")
    return _ok(json.loads(f.read_text(encoding="utf-8")))


# -------------------------------------------------------------------- geometry
@lru_cache(maxsize=1)
def _formal_map_geometry() -> bytes:
    """Render the running graph when the optional prebuilt display file is absent."""
    from pyproj import Transformer
    from shapely.geometry import mapping
    from shapely.ops import transform
    graph = state()["graph"]
    converter = Transformer.from_crs(graph.roads.crs, "EPSG:4326", always_xy=True)
    features = [{"type": "Feature", "id": edge_id,
                 "geometry": mapping(transform(converter.transform, geometry)),
                 "properties": {"road_id": road_id, "edge_id": edge_id}}
                for edge_id, road_id, geometry in graph.piece_geometries()
                if geometry is not None and not geometry.is_empty]
    return json.dumps({"type": "FeatureCollection", "features": features},
                      ensure_ascii=False, separators=(",", ":")).encode("utf-8")


@app.get("/api/geometry/roads")
def geometry_roads():
    """Slimmed geometry for the map: one feature per graph edge, WGS84.

    Each feature carries `road_id` (the key heat values are stored under) and
    `edge_id` (the unique feature id, and the key a route's geometry returns as).
    """
    f = P["artifacts_dir"] / "roads_web.geojson"
    if not f.exists():
        return Response(_formal_map_geometry(), media_type="application/geo+json",
                        headers={"Cache-Control": "private, max-age=3600",
                                 "X-Geometry-Source": "active-routing-graph"})
    return FileResponse(f, media_type="application/geo+json",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/geometry/roads.geojson")
def geometry_roads_alias():
    return geometry_roads()


@app.get("/api/citywide/status")
def citywide_status():
    """Compact provenance for the read-only citywide experimental map store."""
    if is_public_profile(CFG):
        from heatshield_v1.public_city import status
        return _ok(status())
    evidence = ROOT / "docs" / "stage12_7" / "evidence" / "stage1276"
    try:
        build = json.loads((evidence / "city_store_build.json").read_text(encoding="utf-8"))
        integrity = json.loads((evidence / "feature_integrity.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=503,
                            detail=f"citywide experimental index unavailable: {type(exc).__name__}") from None
    return _ok({
        "status": "EXPERIMENTAL_CITYWIDE_GEOMETRY_AND_FEATURES",
        "source_release": "Overture 2026-08-19.0",
        "source_roads": int(build.get("roads", 0)),
        "analysis_segments": int(build.get("analysis_segments", 0)),
        "blocks": int(build.get("blocks", 0)),
        "complete_required_inputs": int(integrity.get("complete_inputs", 0)),
        "missing_required_inputs": int(build.get("analysis_segments", 0)) - int(integrity.get("complete_inputs", 0)),
        "validated_citywide_rhes": int(integrity.get("new_validated_rhes", 0)),
        "active_formal_roadgraph_changed": False,
        "feature_completeness_is_not_model_validation": True,
        "read_only_index": True,
    })


@app.get("/api/citywide/roads")
def citywide_roads(
    bbox: str = Query(..., description="WGS84 west,south,east,north"),
    zoom: float = Query(12, ge=0, le=22),
    limit: int = Query(1500, ge=1, le=3000),
    cursor: int = Query(0, ge=0),
):
    """Read the versioned Overture viewport index; does not alter formal routing."""
    try:
        if is_public_profile(CFG):
            from heatshield_v1.public_city import roads
            return roads(bbox, zoom, limit, cursor)
        from scripts.stage1276_api import roads as city_roads_viewport
        return city_roads_viewport(bbox, zoom, limit, cursor)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503,
                            detail=f"citywide road viewport unavailable: {type(exc).__name__}") from None


@app.get("/api/citywide/features")
def citywide_features(
    bbox: str = Query(..., description="WGS84 west,south,east,north"),
    limit: int = Query(1500, ge=1, le=3000),
    cursor: int = Query(0, ge=0),
):
    """Expose real input-coverage states without rendering transfer as a score."""
    try:
        if is_public_profile(CFG):
            from heatshield_v1.public_city import features
            return _ok(features(bbox, limit, cursor))
        from scripts.stage1276_api import features as city_features_viewport
        payload = city_features_viewport(bbox, limit, cursor)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503,
                            detail=f"citywide feature viewport unavailable: {type(exc).__name__}") from None
    counts = {
        "UNSCORED_COMPLETE_INPUTS": 0,
        "MISSING_INPUT": 0,
    }
    for feature in payload.get("features", []):
        properties = feature.setdefault("properties", {})
        complete = int(properties.get("complete_inputs") or 0) >= 47
        # Complete static inputs are not an RHES prediction. Transfer status is
        # reserved for a dynamically computed score on a bounded viewport.
        properties["status"] = "UNSCORED_COMPLETE_INPUTS" if complete else "MISSING_INPUT"
        properties["rhes"] = None
        properties["model_validated"] = False
        counts[properties["status"]] += 1
    payload.setdefault("meta", {}).update({
        "status_counts": counts,
        "scored_rhes_count": 0,
        "validated_rhes_count": 0,
        "complete_inputs_are_not_a_prediction": True,
        "source_release": "Overture 2026-08-19.0",
    })
    return _ok(payload)


@app.get("/api/citywide/rhes")
def citywide_rhes(
    bbox: str = Query(..., description="WGS84 west,south,east,north"),
    zoom: float = Query(..., ge=0, le=22),
    temporal_mode: str = Query("CURRENT"),
    valid_time: str | None = Query(None, description="Required exact UTC hour for FORECAST"),
    limit: int = Query(300, ge=1, le=300),
    cursor: int = Query(0, ge=0),
    status: str | None = Query(None),
    refresh: bool = Query(False),
):
    """Compute bounded, explicit EXPERIMENTAL_TRANSFER scores on a real viewport."""
    if is_public_profile(CFG):
        from heatshield_v1.public_city import features, bounds
        parsed = bounds(bbox)
        if zoom < 14 or parsed[2] - parsed[0] > .04 or parsed[3] - parsed[1] > .04:
            raise HTTPException(422, "Zoom to a bounded street-level viewport.")
        payload = features(bbox, limit, cursor)
        payload["meta"].update({"temporal_mode": temporal_mode,
            "requested_valid_time": valid_time, "computed_valid_time": None,
            "status": "PUBLIC_BASELINE_NO_CITYWIDE_LST", "scored_rhes_count": 0})
        response = _ok(payload)
        response.headers["Cache-Control"] = "no-store"
        return response
    from scripts.stage1276_api import bounds
    try:
        from scripts.stage128_citywide_rhes import CitywideRhesError, CitywideRhesService
    except Exception as exc:
        raise HTTPException(status_code=503,
                            detail=f"CITYWIDE_RHES_MODULE_UNAVAILABLE:{type(exc).__name__}") from None
    try:
        allowed_statuses = {"VALIDATED", "EXPERIMENTAL_TRANSFER",
                            "MISSING_INPUT", "CALCULATION_FAILED"}
        if status is not None and status not in allowed_statuses:
            raise HTTPException(
                status_code=422,
                detail="status must be VALIDATED, EXPERIMENTAL_TRANSFER, MISSING_INPUT, or CALCULATION_FAILED.",
            )
        parsed_bbox = bounds(bbox)
        if zoom < 14 or parsed_bbox[2] - parsed_bbox[0] > 0.04 or parsed_bbox[3] - parsed_bbox[1] > 0.04:
            raise HTTPException(status_code=422,
                                detail="Zoom to a bounded street-level viewport before requesting dynamic city RHES.")
        context, _environment = _citywide_temporal_context(
            temporal_mode, valid_time, refresh=refresh)
        service = state().get("citywide_rhes_service")
        if service is None:
            service = CitywideRhesService(state()["engine"])
            state()["citywide_rhes_service"] = service
        payload = service.score_viewport(parsed_bbox, context, zoom=zoom,
                                         limit=limit, cursor=cursor,
                                         status_filter=status)
        response = _ok(payload)
        # CURRENT has a stable URL while its underlying weather snapshot changes.
        # Prevent browser/proxy caches from serving colors computed for an older
        # snapshot; the response body still exposes the exact snapshot identity.
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Environment-Snapshot-Id"] = str(
            payload.get("meta", {}).get("environment_snapshot_id") or "")
        return response
    except HTTPException:
        raise
    except CitywideRhesError as exc:
        raise HTTPException(status_code=503,
                            detail=f"CITYWIDE_RHES_UNAVAILABLE:{exc}") from None
    except Exception as exc:
        raise HTTPException(status_code=503,
                            detail=f"CITYWIDE_RHES_UNAVAILABLE:{type(exc).__name__}") from None


@app.get("/api/citywide/boundary")
def citywide_boundary():
    try:
        if is_public_profile(CFG):
            from heatshield_v1.public_city import municipal_outline
            return _ok(municipal_outline())
        from scripts.stage1276_api import municipal_outline
        return _ok(municipal_outline())
    except Exception as exc:
        raise HTTPException(status_code=503,
                            detail=f"citywide boundary unavailable: {type(exc).__name__}") from None


# ------------------------------------------------------------------ v1.1 demo
# DEMO MODE serves payloads computed ahead of time by the same algorithms a live
# request runs. Every one has a `/live` sibling that recomputes it now and diffs
# the two, so the claim "this is a cache, not a recording" is checkable in the
# room rather than taken on trust.
@app.get("/api/demo")
def demo_manifest():
    from app.backend.demo_api import manifest
    return _ok(manifest())


@app.get("/api/demo/routes/{case_id}")
def demo_route(case_id: str):
    from app.backend.demo_api import route_case
    return _ok(route_case(case_id))


@app.get("/api/demo/routes/{case_id}/live")
def demo_route_live(case_id: str):
    from app.backend.demo_api import live_route_case
    s = state()
    v = CFG["v1_1"]["route_search"]["display"]
    return _ok(live_route_case(case_id, s["graph"], s["heat"],
                               {k: float(x) for k, x in v.items()}))


@app.get("/api/demo/final-corridor")
def final_demo_corridor():
    """Expose the frozen Batch3 final demo corridor and station provenance."""
    path = ROOT / "demo" / "final_route_corridor.json"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="final route corridor is not packaged")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        repository = load_station_snapshot("stage10_batch3_real_corridor_stations")
        payload["station_candidates"] = repository.to_dict().get("stations", [])
    except (OSError, json.JSONDecodeError, FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    return _ok(payload)


@app.get("/api/demo/tasks/{n}")
def demo_tasks(n: int):
    from app.backend.demo_api import task_set
    return _ok(task_set(n))


@app.get("/api/demo/scenarios/{scenario_id}")
def demo_supervisor_scenario(scenario_id: str):
    """Load a dated Supervisor/Worker scene without mutating the default task set."""
    scene = _load_supervisor_scenario(scenario_id)
    return _ok(_supervisor_scenario_product_payload(scene))


@app.get("/api/today/tasks")
def today_tasks():
    """Return only explicitly activated today's demo tasks; no work-order feed exists."""
    return _ok(_today_tasks_payload())


def _today_tasks_payload(now: datetime | None = None) -> dict:
    now = now or datetime.now(ZoneInfo("Asia/Shanghai"))
    today = _daily_plan_today(now)
    scenario_id = _today_demo_scenario_id(now)
    # Keep the active-state check and isolated file read atomic with respect to
    # explicit exit, which removes only this generated scenario copy.
    with _ACTIVE_TODAY_DEMO_LOCK:
        _restore_demo_activation(today)
        path = _TODAY_DEMO_SCENARIO_DIR / f"{scenario_id}.json"
        if _ACTIVE_TODAY_DEMO_ID == scenario_id and path.is_file():
            scene = _load_supervisor_scenario(scenario_id)
            if not _is_today_demo_scenario(scene, scenario_id, today):
                raise HTTPException(status_code=503, detail="today demo provenance does not match")
            return _supervisor_scenario_product_payload(scene)
    default_dep_utc = local_start_utc(_DEMO_WEATHER_REPLAY_DATE, "13:00").isoformat()
    return {
        "scenario_id": None,
        "scenario_name": "今日任务",
        "date": today,
        "timezone": "Asia/Shanghai",
        "source": "NO_ACTIVE_TASKS",
        "task_source": "NO_ACTIVE_TASKS",
        "shift_start": "13:00",
        "shift_end": "18:30",
        "start_utc": default_dep_utc,
        "replay": {
            "date": _DEMO_WEATHER_REPLAY_DATE,
            "departure_utc": default_dep_utc,
        },
        "depot_lonlat": [120.34923256115952, 30.299104617512036],
        "tasks": [],
        "plan": None,
        "task_source_connected": False,
        "disclaimer": "当前暂无待排班任务，请在任务清单中点选或搜索道路创建巡检任务。",
    }


class TodayTaskItemInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str | None = Field(default=None, max_length=100)
    title: str = Field(min_length=1, max_length=200)
    road_name: str | None = Field(default=None, max_length=200)
    longitude: float = Field(ge=-180, le=180)
    latitude: float = Field(ge=-90, le=90)
    road_id: str | None = Field(default=None, max_length=120)
    duration_minutes: float = Field(default=30.0, gt=0, le=240)
    earliest_start: str = "13:00"
    latest_finish: str = "18:30"
    workload: str | None = Field(default="城市道路高温环境巡检", max_length=200)


class TodayTaskItemsReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tasks: list[TodayTaskItemInput] = Field(min_length=1, max_length=50)
    shift_start: str | None = None
    shift_end: str | None = None
    worker_count: int | None = Field(default=None, ge=1, le=4)
    replace: bool = False


@app.post("/api/today/tasks/items")
def add_today_task_items(req: TodayTaskItemsReq):
    """Create or append patrol tasks from scratch for today's shift."""
    global _ACTIVE_TODAY_DEMO_ID
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    today = _daily_plan_today(now)
    scenario_id = _today_demo_scenario_id(now)
    path = _TODAY_DEMO_SCENARIO_DIR / f"{scenario_id}.json"

    with _demo_transition():
        with _DAILY_PLAN_LOCK:
            with _ACTIVE_TODAY_DEMO_LOCK:
                _restore_demo_activation(today)
                existing = None
                if _ACTIVE_TODAY_DEMO_ID == scenario_id and path.is_file() and not req.replace:
                    try:
                        cand = json.loads(path.read_text(encoding="utf-8"))
                        if _is_today_demo_scenario(cand, scenario_id, today):
                            existing = cand
                    except (OSError, json.JSONDecodeError):
                        existing = None

                if existing is None:
                    source = _load_supervisor_scenario(_TODAY_DEMO_SOURCE_ID)
                    existing = dict(source)
                    existing["scenario_id"] = scenario_id
                    existing["plan_id"] = f"{scenario_id}-daily-plan"
                    existing["scenario_name"] = f"{today} 下沙道路高温巡检计划"
                    existing["date"] = today
                    existing["source"] = "SCENARIO"
                    existing["worker_count"] = int(req.worker_count or 1)
                    existing["shift_start"] = req.shift_start or "13:00"
                    existing["shift_end"] = req.shift_end or "18:30"
                    if isinstance(existing.get("start_location"), dict):
                        existing["start_location"] = {
                            **existing["start_location"],
                            "name": "10号大街（班组集结点）",
                        }
                    existing["tasks"] = []
                    provenance = dict(source.get("provenance") or {})
                    provenance.update({
                        "derived_from": _TODAY_DEMO_SOURCE_ID,
                        "demo_preset": "custom",
                        "task_source": "TODAY_DEMO",
                        "scenario_label": "下沙道路高温巡检计划",
                        "real_work_order": False,
                        "verified": False,
                        "generated_for_local_date": today,
                        "weather_mode": "HISTORICAL_REPLAY",
                    })
                    existing["provenance"] = provenance
                else:
                    if req.shift_start:
                        existing["shift_start"] = req.shift_start
                    if req.shift_end:
                        existing["shift_end"] = req.shift_end
                    if req.worker_count:
                        existing["worker_count"] = int(req.worker_count)

                shift_s = existing.get("shift_start") or "13:00"
                shift_e = existing.get("shift_end") or "18:30"
                cur_tasks = list(existing.get("tasks") or [])
                used_ids = {str(t.get("task_id")) for t in cur_tasks}
                used_names = {str((t.get("location") or {}).get("name") or "").strip() for t in cur_tasks}

                for item in req.tasks:
                    r_name = (item.road_name or "").strip()
                    r_id = (item.road_id or "").strip() or None
                    lon_val = float(item.longitude)
                    lat_val = float(item.latitude)
                    if not r_name or not r_id:
                        try:
                            info = state()["graph"].nearest_road_info(lon_val, lat_val)
                            if not r_name:
                                r_name = str(info.get("label") or item.title).strip()
                            if not r_id:
                                r_id = info.get("road_id")
                        except Exception:
                            if not r_name:
                                r_name = item.title.strip()
                    if not req.replace and r_name and r_name in used_names and len(req.tasks) > 1:
                        continue
                    tid = (item.task_id or "").strip()
                    if not tid or tid in used_ids:
                        idx = 1
                        while f"T{idx:02d}" in used_ids:
                            idx += 1
                        tid = f"T{idx:02d}"
                    used_ids.add(tid)
                    if r_name:
                        used_names.add(r_name)
                    cur_tasks.append({
                        "task_id": tid,
                        "title": item.title.strip(),
                        "location": {
                            "name": r_name or item.title.strip(),
                            "longitude": lon_val,
                            "latitude": lat_val,
                        },
                        "earliest_start": shift_s,
                        "latest_finish": shift_e,
                        "expected_duration_minutes": float(item.duration_minutes),
                        "priority": 1.0,
                        "workload": item.workload or "城市道路高温环境巡检",
                        "constraints": {"road_id": r_id} if r_id else {},
                        "provenance": {
                            "source": "SCENARIO",
                            "task_source": "TODAY_DEMO",
                            "real_work_order": False,
                        },
                    })

                if req.shift_end or req.shift_start:
                    for t in cur_tasks:
                        t["earliest_start"] = shift_s
                        t["latest_finish"] = shift_e

                existing["tasks"] = cur_tasks
                _write_today_demo_scenario(path, existing)
                _persist_demo_activation(existing)
                _ACTIVE_TODAY_DEMO_ID = scenario_id

                plan_path = _DAILY_PLAN_STATE_PATH.with_name(
                    f"{_DAILY_PLAN_STATE_PATH.stem}.{scenario_id}{_DAILY_PLAN_STATE_PATH.suffix}"
                )
                if req.replace:
                    plan_path.unlink(missing_ok=True)
                elif plan_path.is_file():
                    try:
                        p_state = json.loads(plan_path.read_text(encoding="utf-8"))
                        if isinstance(p_state, dict) and p_state.get("status") == "CONFIRMED":
                            _daily_plan_mark_stale(p_state, "task_set_changed", scenario_id)
                    except Exception:
                        pass
                for run_id, run in list(_DAILY_PLAN_RUNS.items()):
                    if run.get("scenario_id") == scenario_id:
                        _DAILY_PLAN_RUNS.pop(run_id, None)
                _SCHEDULE_JOBS.discard_finished_scenario(scenario_id)
                _DAILY_PLAN_OBSERVED_TASK_IDS_BY_SCENARIO[scenario_id] = sorted(
                    str(t["task_id"]) for t in cur_tasks
                )
                scene = _load_supervisor_scenario(scenario_id)

    out = _supervisor_scenario_product_payload(scene)
    _publish_realtime_event(
        "DEMO_CHANGED",
        active=True,
        scenario_id=out["scenario_id"],
        task_count=len(out.get("tasks") or []),
    )
    return _ok(out)


@app.delete("/api/today/tasks/items/{task_key}")
def delete_today_task_item(task_key: str):
    """Remove a single patrol task by task_id or road name; clear scenario if empty."""
    global _ACTIVE_TODAY_DEMO_ID
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    today = _daily_plan_today(now)
    scenario_id = _today_demo_scenario_id(now)
    path = _TODAY_DEMO_SCENARIO_DIR / f"{scenario_id}.json"

    should_exit = False
    with _demo_transition():
        with _DAILY_PLAN_LOCK:
            with _ACTIVE_TODAY_DEMO_LOCK:
                _restore_demo_activation(today)
                if _ACTIVE_TODAY_DEMO_ID != scenario_id or not path.is_file():
                    return _ok(_today_tasks_payload(now))
                try:
                    existing = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    return _ok(_today_tasks_payload(now))
                cur_tasks = list(existing.get("tasks") or [])
                remaining = [
                    t for t in cur_tasks
                    if str(t.get("task_id")) != task_key
                    and str((t.get("location") or {}).get("name") or "") != task_key
                ]
                if not remaining:
                    should_exit = True
                else:
                    existing["tasks"] = remaining
                    _write_today_demo_scenario(path, existing)
                    _persist_demo_activation(existing)
                    plan_path = _DAILY_PLAN_STATE_PATH.with_name(
                        f"{_DAILY_PLAN_STATE_PATH.stem}.{scenario_id}{_DAILY_PLAN_STATE_PATH.suffix}"
                    )
                    if plan_path.is_file():
                        try:
                            p_state = json.loads(plan_path.read_text(encoding="utf-8"))
                            if isinstance(p_state, dict) and p_state.get("status") == "CONFIRMED":
                                _daily_plan_mark_stale(p_state, "task_set_changed", scenario_id)
                        except Exception:
                            pass
                    for run_id, run in list(_DAILY_PLAN_RUNS.items()):
                        if run.get("scenario_id") == scenario_id:
                            _DAILY_PLAN_RUNS.pop(run_id, None)
                    _SCHEDULE_JOBS.discard_finished_scenario(scenario_id)
                    _DAILY_PLAN_OBSERVED_TASK_IDS_BY_SCENARIO[scenario_id] = sorted(
                        str(t["task_id"]) for t in remaining
                    )
                    scene = _load_supervisor_scenario(scenario_id)

    if should_exit:
        return exit_today_demo_tasks()
    out = _supervisor_scenario_product_payload(scene)
    _publish_realtime_event(
        "DEMO_CHANGED",
        active=True,
        scenario_id=out["scenario_id"],
        task_count=len(out.get("tasks") or []),
    )
    return _ok(out)


@app.post("/api/today/tasks/clear")
def clear_today_tasks():
    """Clear all today's patrol tasks back to 0."""
    return exit_today_demo_tasks()


@contextmanager
def _demo_transition():
    # Keep start and exit explicit. A timed-out browser request must not wait
    # for an active solver and then silently change demo state.
    if not _SCHEDULE_V2_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail={
            "code": "SCHEDULE_BUSY",
            "message": "调度正在计算，请结束计算后重试。",
        })
    try:
        yield
    finally:
        _SCHEDULE_V2_LOCK.release()


@app.get("/api/demo/presets")
def api_demo_presets():
    """List curated multi-condition demo scenario presets and current active preset."""
    active = _today_tasks_payload()
    is_active = active.get("task_source") == "TODAY_DEMO"
    return _ok({
        "presets": list(_DEMO_PRESETS.values()),
        "active": is_active,
        "active_preset": active.get("demo_preset") if is_active else None,
        "scenario_id": active.get("scenario_id") if is_active else None,
    })


@app.post("/api/today/demo-tasks")
def load_today_demo_tasks(
    weather: Literal["live", "replay"] = "live",
    preset: str = Query("midday_6", description="Curated demo scenario preset ID"),
):
    """Explicitly create or switch today's isolated, non-work-order demo copy."""
    global _ACTIVE_TODAY_DEMO_ID
    with _demo_transition():
        with _DAILY_PLAN_LOCK:
            scene = _create_today_demo_scenario(
                replay=weather == "replay",
                preset_id=preset,
                force_switch=True,
            )
            with _ACTIVE_TODAY_DEMO_LOCK:
                _persist_demo_activation(scene)
                _ACTIVE_TODAY_DEMO_ID = scene["scenario_id"]
    out = _supervisor_scenario_product_payload(scene)
    _publish_realtime_event(
        "DEMO_CHANGED",
        active=True,
        scenario_id=out["scenario_id"],
        demo_preset=out.get("demo_preset"),
        task_count=len(out.get("tasks") or []),
    )
    return _ok(out)


@app.post("/api/today/demo-tasks/exit")
def exit_today_demo_tasks():
    """Unload only today's explicitly activated demo and its isolated plan state."""
    global _ACTIVE_TODAY_DEMO_ID
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    today = _daily_plan_today(now)
    scenario_id = _today_demo_scenario_id(now)
    scenario_path = _TODAY_DEMO_SCENARIO_DIR / f"{scenario_id}.json"
    plan_path = _DAILY_PLAN_STATE_PATH.with_name(
        f"{_DAILY_PLAN_STATE_PATH.stem}.{scenario_id}{_DAILY_PLAN_STATE_PATH.suffix}"
    )
    exited = False

    # The scheduler, plan writer, and demo activation use this same lock order.
    # An exit cannot race with a schedule confirmation or a second activation.
    with _demo_transition():
        with _DAILY_PLAN_LOCK:
            with _ACTIVE_TODAY_DEMO_LOCK:
                _restore_demo_activation(today)
                if _ACTIVE_TODAY_DEMO_ID == scenario_id:
                    if scenario_path.is_file():
                        try:
                            scene = json.loads(scenario_path.read_text(encoding="utf-8"))
                        except (OSError, json.JSONDecodeError):
                            raise HTTPException(status_code=503, detail="today demo scenario is unreadable") from None
                        if not _is_today_demo_scenario(scene, scenario_id, today):
                            raise HTTPException(status_code=409, detail="today demo provenance does not match")

                    if plan_path.is_file():
                        try:
                            plan_state = json.loads(plan_path.read_text(encoding="utf-8"))
                        except (OSError, json.JSONDecodeError):
                            raise HTTPException(status_code=503, detail="today demo plan state is unreadable") from None
                        if (not isinstance(plan_state, dict)
                                or plan_state.get("scenario_id") != scenario_id
                                or plan_state.get("status") not in {"CONFIRMED", "STALE"}):
                            raise HTTPException(status_code=409, detail="today demo plan provenance does not match")
                        # A generated TODAY_DEMO has a dedicated scenario path;
                        # never clear the ordinary Daily Plan file or a state
                        # whose task-source marker identifies another owner.
                        if plan_state.get("task_source") not in {None, "TODAY_DEMO"}:
                            raise HTTPException(status_code=409, detail="today demo plan source does not match")
                        if scenario_path.is_file():
                            _daily_plan_mark_stale(plan_state, "task_set_changed", scenario_id)
                        # The plan belongs to the isolated TODAY_DEMO scenario;
                        # remove only its per-scenario state, never the default
                        # real-task Daily Plan file.
                        plan_path.unlink(missing_ok=True)

                    for run_id, run in list(_DAILY_PLAN_RUNS.items()):
                        if run.get("scenario_id") == scenario_id:
                            _DAILY_PLAN_RUNS.pop(run_id, None)
                    _SCHEDULE_JOBS.discard_finished_scenario(scenario_id)
                    _DAILY_PLAN_OBSERVED_TASK_IDS_BY_SCENARIO.pop(scenario_id, None)
                    # Revoke activation first so a crash cannot revive an
                    # explicitly exited demo on a later process start.
                    (_TODAY_DEMO_SCENARIO_DIR / "active.json").unlink(missing_ok=True)
                    scenario_path.unlink(missing_ok=True)
                    _ACTIVE_TODAY_DEMO_ID = None
                    exited = True

    payload = _today_tasks_payload(now)
    payload["demo_exit"] = {
        "status": "CLEARED" if exited else "ALREADY_NORMAL",
        "daily_plan_status": "UNSCHEDULED",
    }
    if exited:
        _publish_realtime_event("DEMO_CHANGED", active=False, scenario_id=None)
    return _ok(payload)


@app.get("/api/demo/tasks/{n}/live")
def demo_tasks_live(n: int):
    from app.backend.demo_api import live_task_set
    s = state()
    # The stored task payloads are frozen at their own historical departure.
    # Refresh that bucket before recomputing so a preceding API call (for
    # example, current environment or a different replay hour) cannot change
    # the live comparison merely by changing process state.
    from app.backend.demo_api import task_set
    cached = task_set(n)
    _refresh_environment(_check_ts(cached["start_utc"]), "historical")
    # Validated here as well as in `solve`. This endpoint reads its method list
    # from the config rather than from a request parameter, so it bypassed
    # `_check_method` - and the config named two methods that do not exist.
    # `solve` now raises on those, but a config typo should surface as a 400
    # naming the valid set, not as a 500 traceback from inside the solver.
    methods = [_check_method(str(m)) for m in CFG["v1_1"]["schedule_methods"]]
    return _ok(live_task_set(n, s["solver"], methods))


@app.get("/api/overview/series")
def overview_series(day: str = Query("2026-07-20",
                                     description="UTC date, YYYY-MM-DD")):
    """Per-bucket KPI series for one day, for the Overview animation.

    The animation would otherwise refetch the full 18 622-road heatmap for every
    frame. This computes the four headline numbers server-side, so a frame costs
    four floats instead of a megabyte.

    Scoped to a day rather than the whole record: there are 648 buckets spanning
    27 days, and sweeping them all costs ~20 s, which is not a frame budget. One
    day is 24 buckets and about a second. `_kpi_at` memoises each bucket, so
    replaying the animation is free after the first pass.
    """
    s = state()
    ts = [t for t in s["engine"].timestamps() if t.startswith(day)]
    if not ts:
        raise HTTPException(status_code=404, detail=f"no buckets on {day}")
    out = [_kpi_at(t) for t in ts]
    return _ok({"day": day, "n": len(out),
                "high_exposure_threshold": HIGH_EXPOSURE_RHES,
                "reading": (f"high_exposure_roads counts roads with RHES >= "
                            f"{HIGH_EXPOSURE_RHES:g}, a display threshold, not a "
                            "safety limit."),
                "series": out})


@lru_cache(maxsize=64)
def _kpi_at(ts: str) -> dict:
    df = state()["engine"].road_heat(ts)
    r = df.rhes.to_numpy(dtype=float)
    return {
        "ts": ts,
        "macro_heat": round(float(df.macro_heat_score.mean()), 2),
        "mean_rhes": round(float(np.nanmean(r)), 2),
        "high_exposure_roads": int((r >= HIGH_EXPOSURE_RHES).sum()),
        "mean_confidence": round(float(np.nanmean(
            df.confidence.to_numpy(dtype=float))), 4),
    }


# Basemap requests use their own bounded I/O pool and persistent HTTP cache.
def _valid_raster_tile(content: bytes, content_type: str) -> bool:
    """Reject HTML/empty/truncated HTTP-200 bodies so the next public source can run."""
    media_type = str(content_type or "").split(";", 1)[0].strip().lower()
    if not isinstance(content, bytes) or len(content) < 32:
        return False
    if media_type == "image/png":
        if (len(content) < 45 or content[:8] != b"\x89PNG\r\n\x1a\n"
                or content[12:16] != b"IHDR" or b"IDAT" not in content
                or b"IEND" not in content[-16:]):
            return False
        width = int.from_bytes(content[16:20], "big")
        height = int.from_bytes(content[20:24], "big")
        return width > 0 and height > 0
    if media_type in {"image/jpeg", "image/jpg"}:
        return content.startswith(b"\xff\xd8") and content.rstrip().endswith(b"\xff\xd9")
    if media_type == "image/webp":
        return content[:4] == b"RIFF" and content[8:12] == b"WEBP"
    return False


from heatshield_v1.basemap import BasemapTiles
_BASEMAP = BasemapTiles(_RUNTIME_DATA_DIR / "map_cache", _valid_raster_tile)


@app.get("/tile/{z}/{x}/{y}")
async def public_tile(z: int, x: int, y: int, request: Request):
    return await _BASEMAP.serve(z, x, y, request.headers.get("referer", ""),
                               request.headers.get("if-none-match", ""))


@lru_cache(maxsize=8)
def _road_distribution_snapshot(day: str = "2026-07-20", peak_ts: str = "2026-07-20T05:00:00Z") -> dict:
    s = state()
    eng = s["engine"]
    df = eng.road_heat(peak_ts)
    merged = df[["road_id", "rhes", "macro_heat_score", "solar_exposure_penalty"]].merge(
        eng.roads[["road_id", "length_m", "tree_cover_ratio_20m", "road_class"]],
        on="road_id", how="left",
    )
    rhes_arr = pd.to_numeric(merged["rhes"], errors="coerce").to_numpy(dtype=float)
    tree_arr = pd.to_numeric(merged["tree_cover_ratio_20m"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
    len_km = pd.to_numeric(merged["length_m"], errors="coerce").fillna(0.0).to_numpy(dtype=float) / 1000.0
    valid = np.isfinite(rhes_arr)
    edges_bin = [0.0, 40.0, 48.0, 56.0, 64.0, 72.0, 78.0, 84.0, 100.1]
    labels_bin = ["<40 清凉", "40–48", "48–56", "56–64", "64–72", "72–78", "78–84", "≥84 强曝晒"]
    histogram = []
    for lo, hi, lbl in zip(edges_bin[:-1], edges_bin[1:], labels_bin):
        mask = valid & (rhes_arr >= lo) & (rhes_arr < hi)
        histogram.append({
            "label": lbl,
            "min_rhes": lo,
            "max_rhes": round(min(hi, 100.0), 1),
            "road_count": int(mask.sum()),
            "length_km": round(float(len_km[mask].sum()), 2),
        })

    def _cohort(name: str, mask: np.ndarray) -> dict:
        vals = rhes_arr[valid & mask]
        if vals.size == 0:
            return {"label": name, "count": 0, "mean_rhes": None, "median_rhes": None, "p90_rhes": None}
        return {
            "label": name,
            "count": int(vals.size),
            "length_km": round(float(len_km[valid & mask].sum()), 1),
            "mean_rhes": round(float(np.mean(vals)), 1),
            "median_rhes": round(float(np.median(vals)), 1),
            "p90_rhes": round(float(np.percentile(vals, 90)), 1),
        }

    cohorts = [
        _cohort("高树冠林荫路（树冠 ≥ 35%）", tree_arr >= 0.35),
        _cohort("中等绿化道路（树冠 10%–35%）", (tree_arr >= 0.10) & (tree_arr < 0.35)),
        _cohort("开阔少遮阴道路（树冠 < 10%）", tree_arr < 0.10),
    ]
    ts_list = [t for t in eng.timestamps() if t.startswith(day)]
    hourly = []
    for raw_t in ts_list:
        kpi = _kpi_at(raw_t)
        t_utc = pd.Timestamp(raw_t)
        t_utc = t_utc.tz_localize("UTC") if t_utc.tzinfo is None else t_utc.tz_convert("UTC")
        snap = _refresh_environment(t_utc, "historical")
        hourly.append({
            "ts": raw_t,
            "local_hour": t_utc.tz_convert("Asia/Shanghai").strftime("%H:%M"),
            "mean_rhes": kpi["mean_rhes"],
            "high_exposure_roads": kpi["high_exposure_roads"],
            "temperature_c": snap.get("temperature_c"),
            "solar_wm2": snap.get("solar_radiation_wm2"),
        })
    return {
        "day": day,
        "peak_timestamp_utc": peak_ts,
        "total_roads": int(valid.sum()),
        "total_length_km": round(float(len_km[valid].sum()), 1),
        "mean_rhes": round(float(np.mean(rhes_arr[valid])), 1) if valid.any() else None,
        "p10_rhes": round(float(np.percentile(rhes_arr[valid], 10)), 1) if valid.any() else None,
        "p90_rhes": round(float(np.percentile(rhes_arr[valid], 90)), 1) if valid.any() else None,
        "histogram": histogram,
        "morphology_cohorts": cohorts,
        "hourly_series": hourly,
    }


@app.get("/api/analytics/road-distribution")
def api_road_distribution(day: str = Query("2026-07-20")):
    """Return 18,622-road RHES distribution, canopy cohorts, and 24h thermal curve."""
    return _ok(_road_distribution_snapshot(day, f"{day}T05:00:00Z"))


def _rag_engine():
    eng = _STATE.get("rag")
    if eng is None:
        from heatshield_v1.rag_engine import SpatialHybridRagEngine
        eng = SpatialHybridRagEngine()
        _STATE["rag"] = eng
    return eng


class RagQueryReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(default="", max_length=400)
    collections: list[Literal["policy", "station", "road_profile", "dispatch_case"]] | None = None
    temperature_c: float | None = Field(default=32.3, ge=-30, le=60)
    active_road_names: list[str] | None = None
    lon: float | None = Field(default=None, ge=-180, le=180)
    lat: float | None = Field(default=None, ge=-90, le=90)
    radius_m: float = Field(default=3500.0, ge=100.0, le=25000.0)
    top_k: int = Field(default=5, ge=1, le=12)


class RagScheduleBriefReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    road_names: list[str] = Field(default_factory=list, max_length=50)
    worker_count: int = Field(default=1, ge=1, le=4)
    temperature_c: float = Field(default=32.3, ge=-30, le=60)
    selected_strategy: str = Field(default="heatshield_balanced", max_length=60)
    exposure_reduction_pct: float | None = None


@app.get("/api/rag/stats")
def api_rag_stats():
    """Return Spatio-Temporal Hybrid RAG database statistics and sample queries."""
    return _ok(_rag_engine().stats())


@app.post("/api/rag/query")
def api_rag_query(req: RagQueryReq):
    """Run 3-way hybrid retrieval (FTS5 BM25 + Spatial Filter + Dense 64d Cosine -> RRF)."""
    return _ok(
        _rag_engine().query(
            req.query,
            collections=req.collections,
            temperature_c=req.temperature_c,
            active_road_names=req.active_road_names,
            lon=req.lon,
            lat=req.lat,
            radius_m=req.radius_m,
            top_k=req.top_k,
        )
    )


@app.post("/api/rag/schedule-brief")
def api_rag_schedule_brief(req: RagScheduleBriefReq):
    """Generate a citation-grounded RAG compliance & microclimate brief for a schedule."""
    return _ok(
        _rag_engine().schedule_brief(
            road_names=req.road_names,
            worker_count=req.worker_count,
            temperature_c=req.temperature_c,
            selected_strategy=req.selected_strategy,
            exposure_reduction_pct=req.exposure_reduction_pct,
        )
    )


_FIELD_ALERTS_LOCK = threading.Lock()
_FIELD_ALERTS: list[dict] = []


class FieldDistressReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worker_id: int = Field(default=1, ge=1, le=4)
    worker_label: str = Field(default="1号队员", max_length=60)
    task_id: str | None = Field(default=None, max_length=100)
    task_title: str | None = Field(default=None, max_length=200)
    road_name: str | None = Field(default=None, max_length=200)
    lon: float | None = Field(default=None, ge=-180, le=180)
    lat: float | None = Field(default=None, ge=-90, le=90)
    symptom: str = Field(default="头晕乏力（高温不适）", max_length=120)
    scenario_id: str | None = Field(default=None, max_length=100)


class FieldDistressResolveReq(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["REASSIGN", "DISMISS"] = "REASSIGN"
    note: str | None = Field(default=None, max_length=200)


@app.get("/api/field/distress")
def api_list_field_distress():
    """Return active (OPEN) field heat-distress alerts for the Supervisor dashboard."""
    with _FIELD_ALERTS_LOCK:
        open_alerts = [dict(a) for a in _FIELD_ALERTS if a.get("status") == "OPEN"]
    return _ok({"alerts": open_alerts, "open_count": len(open_alerts)})


@app.post("/api/field/distress")
def api_create_field_distress(req: FieldDistressReq):
    """Receive a field worker's heat-discomfort / relief request and locate nearest cooling station."""
    now_sh = datetime.now(ZoneInfo("Asia/Shanghai"))
    q_text = f"{req.road_name or req.task_title or '4号大街'} 城管爱心驿站 空调 饮水 藿香正气水"
    nearest_station = None
    try:
        rag_res = _rag_engine().query(
            q_text,
            collections=["station"],
            lon=req.lon,
            lat=req.lat,
            radius_m=5000.0,
            top_k=8,
        )
        candidates = list(rag_res.get("chunks") or [])
        if candidates:
            # Always prioritize true geographic proximity when coordinates are provided,
            # so road-name tokens in the query cannot override a closer reference station.
            if req.lon is not None and req.lat is not None:
                candidates.sort(
                    key=lambda c: (
                        float(c["distance_m"]) if c.get("distance_m") is not None else float("inf"),
                        -float(c.get("rrf_score") or 0.0),
                    )
                )
            st = candidates[0]
            nearest_station = {
                "chunk_id": st.get("chunk_id"),
                "title": st.get("title"),
                "road_name": st.get("road_name"),
                "content": st.get("content"),
                "lon": st.get("lon"),
                "lat": st.get("lat"),
                "distance_m": st.get("distance_m"),
                "station_role": "EXAMPLE_REFERENCE_POINT_CONFIRM_BY_SUPERVISOR",
                "hours_verified": False,
            }
    except Exception:
        nearest_station = None

    alert = {
        "alert_id": f"SOS-{uuid4().hex[:8].upper()}",
        "status": "OPEN",
        "worker_id": int(req.worker_id),
        "worker_label": req.worker_label or f"{req.worker_id}号队员",
        "task_id": req.task_id,
        "task_title": req.task_title or req.road_name or "当前巡检点",
        "road_name": req.road_name or req.task_title or "",
        "lon": req.lon,
        "lat": req.lat,
        "symptom": (req.symptom or "").strip() or "高温不适",
        "scenario_id": req.scenario_id,
        "created_at_local": now_sh.strftime("%H:%M"),
        "created_at_utc": now_sh.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "nearest_station": nearest_station,
    }
    with _FIELD_ALERTS_LOCK:
        _FIELD_ALERTS.insert(0, alert)
        if len(_FIELD_ALERTS) > 20:
            del _FIELD_ALERTS[20:]

    _publish_realtime_event(
        "FIELD_DISTRESS",
        alert_id=alert["alert_id"],
        worker_id=alert["worker_id"],
        worker_label=alert["worker_label"],
        task_id=alert["task_id"],
        task_title=alert["task_title"],
        symptom=alert["symptom"],
        nearest_station=nearest_station,
    )
    return _ok({"alert": alert, "nearest_station": nearest_station})


@app.post("/api/field/distress/{alert_id}/resolve")
def api_resolve_field_distress(alert_id: str, req: FieldDistressResolveReq):
    """Resolve a field heat-distress alert (e.g. after Supervisor triggers rolling reassignment)."""
    now_sh = datetime.now(ZoneInfo("Asia/Shanghai"))
    target = None
    already_resolved = False
    with _FIELD_ALERTS_LOCK:
        for item in _FIELD_ALERTS:
            if item.get("alert_id") == alert_id:
                if item.get("status") == "RESOLVED":
                    already_resolved = True
                    target = dict(item)
                    break
                item["status"] = "RESOLVED"
                item["resolve_action"] = req.action
                item["resolve_note"] = req.note or (
                    "主管已启动剩余任务滚动重排并安排替班" if req.action == "REASSIGN" else "主管已电话确认并处理"
                )
                item["resolved_at_local"] = now_sh.strftime("%H:%M")
                target = dict(item)
                break
    if target is None:
        raise HTTPException(status_code=404, detail=f"alert {alert_id} not found")

    if not already_resolved:
        _publish_realtime_event(
            "FIELD_DISTRESS_RESOLVED",
            alert_id=target["alert_id"],
            worker_id=target["worker_id"],
            worker_label=target["worker_label"],
            action=req.action,
            note=target["resolve_note"],
        )
    return _ok({"alert": target, "already_resolved": already_resolved})


@app.on_event("shutdown")
def _close_basemap():
    global _SERVER_SHUTTING_DOWN
    _SERVER_SHUTTING_DOWN = True
    _BASEMAP.close()


# -------------------------------------------------------------------- frontend
FE = ROOT / "app" / "frontend"
if (FE / "index.html").exists():
    app.mount("/", StaticFiles(directory=str(FE), html=True), name="frontend")
