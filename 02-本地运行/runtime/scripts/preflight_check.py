#!/usr/bin/env python
"""HeatShield Hangzhou v1.2 — startup preflight.

Run this before `run_demo.sh`, or let `run_demo.sh` run it for you:

    python scripts/preflight_check.py

It answers one question: **can this extracted copy actually serve the demo?**
Every check below reads the real files and, where it can, runs the real code —
nothing here is a `os.path.exists` in a trench coat. The two that matter most:

  * `Models` does not stop at "the .joblib files are present". It loads both
    bundles and runs a real prediction over the real feature table, then compares
    the result against the shipped `modifier_predictions.parquet`. A model file
    that cannot be unpickled, or one whose features no longer line up with the
    table, fails here rather than in front of an audience.
  * `Road graph` builds the actual graph, so a truncated or re-projected
    `roads_segments.geojson` fails here.

Exit code 0 = ready. Non-zero = not ready, and every failing line names the file
and what to do about it.

This script never writes to the project except for the shadow-cache directory
that the engine itself owns.
"""

from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Minimum interpreter. 3.10 is where `X | Y` in annotations and the
# `sys.stdlib_module_names` use below are safe; the project is developed on 3.12.
MIN_PY = (3, 10)

# Every third-party top-level module the runtime import closure reaches. Kept as
# literals rather than derived, because the point is to catch a *missing*
# dependency and an import closure cannot be computed when the import fails.
BASE_REQUIRED_IMPORTS = [
    ("numpy", "numpy"),
    ("pandas", "pandas"),
    ("pyarrow", "pyarrow"),
    ("scipy", "scipy"),
    ("yaml", "PyYAML"),
    ("shapely", "shapely"),
    ("geopandas", "geopandas"),
    ("pyproj", "pyproj"),
    ("pyogrio", "pyogrio"),
    ("pvlib", "pvlib"),
    ("fastapi", "fastapi"),
    ("uvicorn", "uvicorn"),
    ("ortools", "ortools"),
    ("qrcode", "qrcode"),
]

LEARNED_PROFILE_IMPORTS = [
    ("sklearn", "scikit-learn"),
    ("joblib", "joblib"),
    ("rasterio", "rasterio"),
    ("lightgbm", "lightgbm"),
]


def _required_imports() -> list[tuple[str, str]]:
    import os
    if os.environ.get("HEATSHIELD_PROFILE") == "public_baseline_v1":
        return list(BASE_REQUIRED_IMPORTS)
    try:
        import yaml
        cfg = yaml.safe_load((ROOT / "heatshield_v1/config.yaml").read_text(encoding="utf-8")) or {}
        if cfg.get("release_profile") == "public_baseline_v1":
            return list(BASE_REQUIRED_IMPORTS)
    except Exception:
        pass
    return list(BASE_REQUIRED_IMPORTS) + list(LEARNED_PROFILE_IMPORTS)

# Files the API serves or the engine reads. Relative to the package root.
FRONTEND_FILES = [
    "app/frontend/index.html",
    "app/frontend/app.js",
    "app/frontend/style.css",
    "app/frontend/vendor/maplibre-gl.js",
    "app/frontend/vendor/maplibre-gl.css",
]
BACKEND_FILES = ["app/backend/main.py", "app/backend/demo_api.py"]


class Report:
    """Collects one line per section; prints the block once at the end."""

    def __init__(self) -> None:
        self.rows: list[tuple[str, bool, str]] = []   # label, ok, detail
        self.fixes: list[str] = []

    def add(self, label: str, ok: bool, detail: str = "", fix: str = "") -> bool:
        self.rows.append((label, bool(ok), detail))
        if not ok and fix:
            self.fixes.append(f"[{label}] {fix}")
        return bool(ok)

    def print_block(self) -> None:
        print("HEATSHIELD PREFLIGHT")
        width = max(len(r[0]) for r in self.rows)
        for label, ok, detail in self.rows:
            line = f"  {label:<{width}} : {'PASS' if ok else 'FAIL'}"
            if detail:
                line += f"  {detail}"
            print(line.rstrip())
        if all(r[1] for r in self.rows):
            print("READY TO START")
            return
        print()
        print("NOT READY — fix these and re-run:")
        for f in self.fixes:
            print(f"  * {f}")


def _install_hint() -> str:
    return ("install the runtime dependencies into a project-local venv:\n"
            "        python -m venv .venv\n"
            "        .venv/bin/python -m pip install -r requirements-runtime.txt\n"
            "      (Windows: .venv\\Scripts\\python -m pip install -r requirements-runtime.txt)\n"
            "      Then re-run: .venv/bin/python scripts/preflight_check.py")


# --------------------------------------------------------------------- checks
def check_python(rep: Report) -> bool:
    v = sys.version_info
    ok = (v.major, v.minor) >= MIN_PY
    detail = f"Python {v.major}.{v.minor}.{v.micro}"
    try:
        import platform
        detail += f"  {platform.machine()}"
    except Exception:
        pass
    if not ok:
        rep.add("Python", False, detail,
                f"Python {MIN_PY[0]}.{MIN_PY[1]}+ is required; this is "
                f"{v.major}.{v.minor}. Install a newer interpreter and create the "
                f"venv with it.")
        return False
    # Imports are checked here rather than in their own row: a missing dependency
    # is the single most likely reason a freshly extracted copy fails, and it
    # should abort before anything tries to read data.
    missing: list[str] = []
    unimportable: list[tuple[str, str]] = []
    for mod, dist in _required_imports():
        try:
            __import__(mod)
        except ImportError:
            missing.append(dist)
        except OSError as exc:
            # The wheel is installed — pip said "Successfully installed" — but a
            # shared library it links at import time is absent from the OS, and
            # pip cannot install shared libraries. Reported apart from a missing
            # distribution because the fix is a *system* package: on a bare
            # Ubuntu 24.04 ECS (2026-09-19) lightgbm raised
            # `OSError: libgomp.so.1` and the pip hint sent the reader to a
            # command that cannot help.
            unimportable.append(
                (dist, str(exc).splitlines()[0] if str(exc) else "OSError"))
    if missing or unimportable:
        shown = detail
        if missing:
            shown += f"  missing: {', '.join(missing)}"
        for dist, err in unimportable:
            shown += f"  unimportable: {dist} ({err})"

        fix = ""
        if missing:
            fix = f"missing dependencies: {', '.join(missing)}\n      " + _install_hint()
        if unimportable:
            names = ", ".join(d for d, _ in unimportable)
            if fix:
                fix += "\n      "
            fix += (f"installed but unimportable: {names} — a shared library is "
                    f"missing from the OS, and pip cannot install shared "
                    f"libraries. lightgbm's wheel links libgomp.so.1:\n"
                    f"        Ubuntu/Debian  →  apt-get install -y libgomp1\n"
                    f"        RHEL/openEuler/HCE  →  dnf install -y libgomp\n"
                    f"      deployment/huawei_cloud/ecs_setup.sh installs this "
                    f"automatically; the runtime Dockerfile does too.")
        rep.add("Python", False, shown, fix)
        return False
    rep.add("Python", True, detail)
    return True


def check_config(rep: Report) -> dict | None:
    cfg_path = ROOT / "heatshield_v1" / "config.yaml"
    if not cfg_path.is_file():
        rep.add("Config", False, "heatshield_v1/config.yaml missing",
                "heatshield_v1/config.yaml is part of the package; restore it "
                "from the delivery ZIP.")
        return None
    try:
        from heatshield_v1.common import CFG, paths
    except Exception as e:
        rep.add("Config", False, f"{type(e).__name__}: {e}",
                "config.yaml does not load. If you edited it, check the YAML "
                "indentation; `paths:` must stay a top-level key.")
        return None
    need = ["roads_geojson", "buildings_parquet", "weather_table", "static_features",
            "models_dir", "artifacts_dir"]
    absent_keys = [k for k in need if k not in CFG.get("paths", {})]
    if absent_keys:
        rep.add("Config", False, f"paths missing: {absent_keys}",
                f"config.yaml `paths:` must define {absent_keys}.")
        return None
    try:
        p = paths()
        api = CFG["api"]
        int(api["port"]), str(api["host"])
    except Exception as e:
        rep.add("Config", False, f"{type(e).__name__}: {e}",
                "config.yaml is missing a required block (`paths:`, `api.host`, "
                "`api.port`).")
        return None
    rep.add("Config", True, f"ok  ({len(CFG)} top-level blocks)")
    return p


def check_models(rep: Report, p: dict) -> bool:
    """Presence, loadability, feature completeness, AND a real prediction."""
    from heatshield_v1.common import CFG
    from heatshield_v1.release_profile import (is_public_profile, validate_public_manifest,
                                              validate_public_data)
    if is_public_profile(CFG):
        try:
            validate_public_manifest(ROOT)
            validate_public_data(ROOT)
            rep.add("Models", True, "public_baseline_v1: no learned LST model; no building-height shadow")
            return True
        except Exception as exc:
            rep.add("Models", False, str(exc), "Regenerate the isolated public release context.")
            return False
    md = p["models_dir"]
    files = ["day_thermal_modifier.joblib", "night_thermal_modifier.joblib",
             "feature_columns.json", "model_metadata.json"]
    absent = [f for f in files if not (md / f).is_file()]
    if absent:
        rep.add("Models", False, f"missing under {md.name}/: {absent}",
                f"models/{absent[0]} is missing. The models are the one thing that "
                "cannot be regenerated at runtime without the original ECOSTRESS "
                "data — re-extract the delivery ZIP, or re-run training on the "
                "Reproducibility package.")
        return False

    preds_path = p["artifacts_dir"] / "modifier_predictions.parquet"
    table_path = p["artifacts_dir"] / "modeling_table.parquet"
    if not preds_path.is_file() or not table_path.is_file():
        rep.add("Models", False, "modeling_table / modifier_predictions missing",
                "artifacts/v1/modeling_table.parquet and "
                "modifier_predictions.parquet are required. They are shipped in "
                "the package; re-extract it.")
        return False

    try:
        import numpy as np
        import pandas as pd
        from heatshield_v1.model_service import ThermalModifierService
        import joblib
    except Exception as e:
        rep.add("Models", False, f"{type(e).__name__}: {e}",
                "the model stack failed to import. " + _install_hint())
        return False

    try:
        svc = ThermalModifierService(md)
        if not svc.available:
            raise RuntimeError("no branch loaded")
        table = pd.read_parquet(table_path)
        shipped = pd.read_parquet(preds_path)
        checked = []
        for branch, col in (("day", "day_spatial_thermal_modifier"),
                            ("night", "night_spatial_thermal_modifier")):
            if branch not in svc.bundles:
                raise RuntimeError(f"branch '{branch}' did not load")
            b = svc.bundles[branch]
            missing_cols = [c for c in b["feature_columns"]
                            if c not in table.columns]
            if missing_cols:
                raise RuntimeError(
                    f"{branch}: modeling_table.parquet is missing "
                    f"{len(missing_cols)} feature column(s), first: "
                    f"{missing_cols[0]}")
            fresh = svc.predict(table, branch)
            if col not in shipped.columns:
                raise RuntimeError(f"{branch}: shipped predictions lack column {col}")
            ref = shipped[col].to_numpy(dtype=float)
            delta = float(np.nanmax(np.abs(ref - fresh)))
            # 1e-6, not 1e-9: the shipped file is float64 written by pyarrow and
            # the array above is float64 computed here, so they agree exactly on
            # this machine (measured max |delta| 2.2e-16) - but joblib/sklearn
            # point releases can legitimately reassociate a sum. A tolerance that
            # tight would red-flag a version bump that changed nothing anyone can
            # observe. Anything above 1e-6 is a real mismatch.
            if not (delta <= 1e-6):
                raise RuntimeError(f"{branch}: recomputed predictions differ from "
                                   f"the shipped ones by {delta:.3e}")
            checked.append(f"{branch} n={len(fresh)} max|d|={delta:.1e}")
        # A bundle is only usable if the loader's own contract is loaded too.
        import sklearn  # noqa: F401  (import error would already have raised)
        rep.add("Models", True, "2 branches loaded; inference reproduces the "
                                "shipped predictions  (" + "; ".join(checked) + ")")
        return True
    except Exception as e:
        rep.add("Models", False, f"{type(e).__name__}: {e}",
                "the model bundle did not load or did not reproduce its shipped "
                "predictions. This usually means models/ and artifacts/v1/ came "
                "from different builds. Re-extract the delivery ZIP (both are "
                "inside it), or re-run training on the Reproducibility package.")
        return False


def check_road_data(rep: Report, p: dict) -> bool:
    """Files present, road_id unique, the columns the engine names all exist."""
    try:
        import pandas as pd
    except Exception as e:
        rep.add("Road data", False, f"{type(e).__name__}: {e}", _install_hint())
        return False

    from heatshield_v1.common import CFG
    from heatshield_v1.release_profile import is_public_profile
    needed = {"roads_geojson": p["roads_geojson"], "static_features": p["static_features"]}
    if not is_public_profile(CFG):
        needed["buildings_parquet"] = p["buildings_parquet"]
    absent = [f"{k} ({v})" for k, v in needed.items() if not v.is_file()]
    if absent:
        rep.add("Road data", False, "missing: " + ", ".join(absent),
                f"{absent[0]} is missing. These are the v0 pipeline outputs the "
                "runtime reads; they ship inside the delivery ZIP. Re-extract it.")
        return False

    try:
        s = pd.read_parquet(p["static_features"])
        n = len(s)
        dup = int(s["road_id"].duplicated().sum()) if "road_id" in s.columns else n
        if "road_id" not in s.columns:
            raise RuntimeError("hdu_road_static_features.parquet has no road_id column")
        if dup:
            raise RuntimeError(f"{dup} duplicate road_id values")
        # The columns the heat engine and the road-detail contract read by name.
        want = ["road_id", "road_name", "road_class", "length_m",
                "tree_cover_ratio_20m", "tree_cover_ratio_50m",
                "building_coverage_ratio_50m",
                "grid_lon", "grid_lat"]
        if not is_public_profile(CFG):
            want.append("mean_building_height_50m")
        missing = [c for c in want if c not in s.columns]
        if missing:
            raise RuntimeError(f"static features missing columns: {missing}")
        rep.add("Road data", True,
                f"{n} roads, road_id unique, {len(want)} named columns present")
        return True
    except Exception as e:
        rep.add("Road data", False, f"{type(e).__name__}: {e}",
                "hdu_road_static_features.parquet could not be read or is "
                "inconsistent. Re-extract the delivery ZIP.")
        return False


def check_weather(rep: Report, p: dict) -> bool:
    try:
        import pandas as pd
        w = pd.read_parquet(p["weather_table"])
        if "timestamp" not in w.columns:
            raise RuntimeError("weather table has no timestamp column")
        ts = pd.to_datetime(w["timestamp"])
        n = int(ts.nunique())
        if n < 24:
            raise RuntimeError(f"only {n} distinct hours — the timeline is truncated")
        # The demo departure must be inside the record, or every demo payload
        # replays a timestamp the engine cannot price.
        demo = pd.Timestamp("2026-07-20T06:00:00")
        if not (ts.min() <= demo <= ts.max()):
            raise RuntimeError(f"demo departure {demo} outside "
                               f"{ts.min()} .. {ts.max()}")
        rep.add("Weather data", True,
                f"{n} hours, {ts.min():%Y-%m-%d} .. {ts.max():%Y-%m-%d} UTC, "
                f"{len(w)} rows")
        return True
    except Exception as e:
        rep.add("Weather data", False, f"{type(e).__name__}: {e}",
                "weather_hourly.parquet is missing, truncated or does not cover "
                "the demo departure time. Re-extract the delivery ZIP, or rebuild "
                "it with the Reproducibility package.")
        return False


def check_environment_contract(rep: Report) -> bool:
    """Verify the provider -> normalized snapshot -> RHES input seam."""
    try:
        from heatshield_v1.environment import EnvironmentService
        from heatshield_v1.weather_provider import get_provider

        provider = get_provider()
        hours = provider.hours()
        if not hours:
            raise RuntimeError("environment provider exposes no hours")
        snapshot = EnvironmentService(provider).current(hours[0])
        required = ("temperature_c", "humidity_pct", "wind_speed_ms",
                    "weather_condition", "observation_time_utc", "rhes_input")
        missing = [key for key in required if key not in snapshot]
        if missing:
            raise RuntimeError(f"normalized environment missing {missing}")
        if snapshot["status"] not in {"LIVE", "CACHED", "FALLBACK"}:
            raise RuntimeError(f"unknown environment status {snapshot['status']}")
        if snapshot["status"] == "LIVE" and not snapshot.get("live"):
            raise RuntimeError("provider marked LIVE without live=true")
        # Describe the source actually returned by this run. The old message
        # hard-coded AMap even when this environment selected a cached Open-
        # Meteo nowcast, which made a green preflight look like a live AMap
        # observation. Field provenance is safer to report than infer.
        source = str(snapshot.get("source") or "unknown")
        field_status = snapshot.get("rhes_input_field_status") or {}
        fields = ", ".join(
            f"{name}={value}" for name, value in sorted(field_status.items())
        ) or "not reported"
        source_note = f"source={source}; RHES field provenance: {fields}"
        rep.add("Environment contract", True,
                f"{source_note}; status={snapshot['status']}; "
                f"observed {snapshot['observation_time_utc']}")
        return True
    except Exception as e:
        rep.add("Environment contract", False, f"{type(e).__name__}: {e}",
                "the provider/normalized snapshot contract failed. Check "
                "heatshield_v1/weather_provider.py and environment.py.")
        return False


def check_graph(rep: Report, p: dict) -> bool:
    try:
        from heatshield_v1.routing import RoadGraph
        g = RoadGraph()
        st = g.stats()
        n = int(st.get("n_edges", 0))
        if n < 1000:
            raise RuntimeError(f"graph has only {n} edges")
        if int(st.get("n_pieces_without_source", 0)):
            raise RuntimeError(f"{st['n_pieces_without_source']} edges have no "
                               "source road_id")
        rep.add("Road graph", True,
                f"{n} edges / {st.get('n_raw_segments')} segments, "
                f"{st.get('total_length_km', 0):.1f} km")
        return True
    except Exception as e:
        rep.add("Road graph", False, f"{type(e).__name__}: {e}",
                "roads_segments.geojson did not build a usable graph. "
                "Re-extract the delivery ZIP.")
        return False


def check_demo(rep: Report, demo_dirs: tuple[Path, Path]) -> bool:
    from heatshield_v1.common import CFG
    from heatshield_v1.release_profile import is_public_profile
    if is_public_profile(CFG):
        paths_to_check = [
            ROOT / "demo/supervisor_scenarios/xiasha_sanitation_midday_v1.json",
            ROOT / "demo/supervisor_scenarios/xiasha_sanitation_evening_v1.json",
        ]
        try:
            for path in paths_to_check:
                scene = json.loads(path.read_text(encoding="utf-8"))
                if len(scene.get("tasks") or []) != 6:
                    raise ValueError(f"{path.name}: public scene must have six tasks")
            rep.add("Demo scenarios", True, "midday & evening six-task Xiasha scenes verified; old thermal demo caches excluded")
            return True
        except Exception as exc:
            rep.add("Demo scenarios", False, str(exc), "Regenerate the isolated public context.")
            return False
    rdir, tdir = demo_dirs
    problems: list[str] = []
    n_cases = n_sets = 0
    for case in sorted(rdir.glob("case_*.json")):
        try:
            c = json.loads(case.read_text(encoding="utf-8"))
        except Exception as e:
            problems.append(f"{case.name}: {type(e).__name__}")
            continue
        for key in ("origin", "dest", "departure_utc", "routes", "headline"):
            if key not in c:
                problems.append(f"{case.name}: no `{key}`")
        if len(c.get("origin") or []) != 2 or len(c.get("dest") or []) != 2:
            problems.append(f"{case.name}: origin/dest are not [lon, lat]")
        n_cases += 1
    for tasks in sorted(tdir.glob("tasks_*.json")):
        try:
            t = json.loads(tasks.read_text(encoding="utf-8"))
        except Exception as e:
            problems.append(f"{tasks.name}: {type(e).__name__}")
            continue
        if not t.get("tasks"):
            problems.append(f"{tasks.name}: empty task list")
        elif int(t.get("n_tasks", -1)) != len(t["tasks"]):
            problems.append(f"{tasks.name}: n_tasks says {t.get('n_tasks')} but "
                            f"{len(t['tasks'])} tasks are present")
        n_sets += 1

    if not n_cases or not n_sets:
        rep.add("Demo scenarios", False,
                f"found {n_cases} route case(s) and {n_sets} task set(s)",
                f"demo/routes/ and demo/tasks/ are empty. They ship inside the "
                f"delivery ZIP — re-extract it, or regenerate them with "
                f"`scripts/v1_1/find_demo_routes.py` on the Reproducibility package.")
        return False
    if problems:
        rep.add("Demo scenarios", False, "; ".join(problems[:3]),
                f"a demo payload is malformed: {problems[0]}. Re-extract the ZIP.")
        return False
    rep.add("Demo scenarios", True,
            f"{n_cases} route cases, {n_sets} task sets "
            f"({sorted(int(t.stem.split('_')[1]) for t in tdir.glob('tasks_*.json'))} tasks)")
    return True


def check_frontend(rep: Report) -> bool:
    absent = [f for f in FRONTEND_FILES + BACKEND_FILES if not (ROOT / f).is_file()]
    if absent:
        rep.add("Frontend", False, f"missing: {absent[:3]}",
                f"{absent[0]} is missing — the page will not load. Re-extract the "
                "delivery ZIP.")
        return False
    # The page boots with an inline size constant and a MapLibre global; if the
    # vendored library is a placeholder the map never draws. Cheap structural
    # check: MapLibre's bundle is ~800 kB and defines `maplibregl`.
    js = ROOT / "app/frontend/vendor/maplibre-gl.js"
    size = js.stat().st_size
    if size < 100_000:
        rep.add("Frontend", False, f"maplibre-gl.js is only {size} B",
                "app/frontend/vendor/maplibre-gl.js looks like a placeholder. "
                "Re-extract the delivery ZIP — the map library is vendored, and "
                "the demo must not need a CDN.")
        return False
    rep.add("Frontend", True, f"{len(FRONTEND_FILES)} static files, "
                              f"MapLibre {size // 1024} kB vendored")
    return True


def check_api_can_serve(rep: Report, p: dict) -> bool:
    """Do the reads the API does at boot actually succeed?

    This is the check that earns the "API" claim: it calls the same functions
    `/api/health` and `/api/times` call, rather than trusting that they would
    work because the files are present.
    """
    try:
        from heatshield_v1.heat_engine import HeatEngine
        from heatshield_v1.routing import HeatLookup, RoadGraph
        eng = HeatEngine()
        ts = eng.timestamps()
        if not ts:
            raise RuntimeError("HeatEngine exposes no timestamps")
        g = RoadGraph()
        heat = HeatLookup(eng)
        from heatshield_v1.release_profile import is_public_profile
        sample = "2026-07-20T04:00:00" if is_public_profile(eng.cfg) else ts[0]
        df = eng.road_heat(sample)
        if len(df) != len(eng.roads):
            raise RuntimeError(f"heat field has {len(df)} rows for "
                               f"{len(eng.roads)} roads")
        if bool(df.rhes.isna().all()):
            raise RuntimeError("every RHES value is NaN")
        _ = heat, g  # built, so a broken graph/heat lookup fails here
        rep.add("API", True,
                f"engine lists {len(ts)} historical buckets; checked sample {sample}: "
                f"{len(df)} roads, mean RHES {float(df.rhes.mean()):.1f}")
        return True
    except Exception as e:
        rep.add("API", False, f"{type(e).__name__}: {e}",
                "the API's own boot path failed. Run "
                "`.venv/bin/python -m uvicorn app.backend.main:app` and read the "
                "traceback; `boot_error` in /api/health carries the same message.")
        return False


def main() -> int:
    rep = Report()
    if not check_python(rep):
        rep.print_block()
        return 1
    p = check_config(rep)
    if p is None:
        rep.print_block()
        return 1
    check_models(rep, p)
    check_road_data(rep, p)
    check_weather(rep, p)
    check_environment_contract(rep)
    check_graph(rep, p)
    check_demo(rep, (ROOT / "demo" / "routes", ROOT / "demo" / "tasks"))
    check_frontend(rep)
    check_api_can_serve(rep, p)
    rep.print_block()
    return 0 if all(r[1] for r in rep.rows) else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\npreflight interrupted", file=sys.stderr)
        raise SystemExit(130)
    except Exception:
        # An unhandled error here is itself a preflight failure and must read as
        # one rather than as a bare traceback with no verdict.
        print("HEATSHIELD PREFLIGHT")
        print("  (unexpected error while checking)")
        traceback.print_exc()
        print("NOT READY")
        raise SystemExit(1)
