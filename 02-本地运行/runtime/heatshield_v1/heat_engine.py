"""Relative Heat Exposure Score (RHES) engine.

RHES is a RELATIVE, unitless 0-100 decision-support proxy built from open
meteorological, remote-sensing and urban-form data. It is NOT WBGT, NOT a
medical or occupational safety threshold, NOT ground truth, and it does not
license the claim that one street is "safe" and another is not.

    RHES_raw = macro_w * MacroHeat
             + spatial_w * SpatialModifier
             + solar_w * SolarExposurePenalty

    SolarExposurePenalty = solar_component * (1 - effective_shade)
    effective_shade       = 1 - (1-building_shadow) * (1-tree_shade)

    MacroHeat  = 100 * (0.40*rank(T) + 0.20*rank(RH) + 0.30*rank(solar)
                        + 0.10*(1-rank(wind)))

Every term is a *rank* against the observed distribution, never an absolute
physical threshold: the score orders road-hours against each other.

The ML spatial term is scaled by MODEL_STRENGTH. A weak model gets a small
weight rather than being hidden — see models/model_metadata.json.
"""

from __future__ import annotations

import functools

import numpy as np
import pandas as pd

from .common import (CFG, combine_shade, ensure_dirs, finite_or_none, paths,
                     robust_percentile_rank, write_json)
from .solar import solar_position
from .weather_provider import get_provider
from .release_profile import (STATIC_COLUMNS, PublicBaselineInputError,
                              baseline_model_metadata, is_public_profile,
                              profile_contract)

CONFIDENCE_WEIGHTS = {
    "scene_evidence": 0.30,   # how many ECOSTRESS scenes back this road's modifier
    "model_performance": 0.30,  # spatial-CV rank skill of the shipped model
    "lst_error": 0.20,        # ECOSTRESS retrieval error of the backing scenes
    "feature_completeness": 0.20,  # how complete this road's feature row is
}

# RHES presets that v1 shipped under a name this project cannot support.
# `heat_safety_first` survived into `/api/meta.rhes_presets` and the v1 reports
# while README §0 listed `heat_safety` among the concepts there is no data for.
# A disclaimer next to a name does not undo the name, so v1.1 renamed the key
# (`heat_avoidance_first` in config.yaml) and keeps the old spelling resolving
# here: renaming an identifier must not turn a saved request or a published v1
# report into a 400. The weights are identical - this is an alias, not a preset.
RENAMED_PRESETS = {"heat_safety_first": "heat_avoidance_first"}


class HeatEngine:
    """Vectorised RHES over road segments and time."""

    def __init__(self, cfg: dict | None = None, load_shadows: bool = True):
        self.cfg = cfg or CFG
        p = paths()
        self.paths = p
        self._load_weather()
        self._load_roads()
        self._load_modifier()
        self._shadow_engine = None
        self._load_shadows = load_shadows
        self._default_preset = self.cfg["rhes"]["preset"]
        self._last_environment_snapshot = None

    # ------------------------------------------------------------------ loading
    def _load_weather(self):
        # The provider is the single normalized environmental source for both
        # the product environment API and the RHES engine.  The packaged
        # provider is intentionally historical/cached; a future live adapter
        # can replace it without changing the RHES math contract.
        self.weather_provider = get_provider()
        w = self.weather_provider.dataframe()
        # The provider contract is UTC-aware; the frozen vectorized engine
        # stores its internal hour index as naive UTC for compatibility with
        # the existing parquet-derived joins.
        w["timestamp"] = pd.to_datetime(w["timestamp"])
        if w["timestamp"].dt.tz is not None:
            w["timestamp"] = w["timestamp"].dt.tz_convert("UTC").dt.tz_localize(None)
        w["glon"] = w.grid_lon.astype(float).round(4)
        w["glat"] = w.grid_lat.astype(float).round(4)
        w = w.sort_values("timestamp")
        self.weather = w
        self.weather_ts = np.sort(w.timestamp.unique())
        self._ts_index = {pd.Timestamp(t): i for i, t in enumerate(self.weather_ts)}
        # Empirical distribution of every macro variable over all (hour, cell)
        # rows. Rank-based components need no distributional assumption.
        self._sorted = {
            "air_temperature_c": np.sort(w.air_temperature_c.dropna().to_numpy()),
            "relative_humidity_pct": np.sort(w.relative_humidity_pct.dropna().to_numpy()),
            "solar_radiation_wm2": np.sort(w.solar_radiation_wm2.dropna().to_numpy()),
            "wind_speed_ms": np.sort(w.wind_speed_ms.dropna().to_numpy()),
        }
        self._grid = w.set_index(["timestamp", "glon", "glat"])

    def apply_environment_snapshot(self, timestamp, snapshot: dict) -> str | None:
        """Apply one normalized environment snapshot to the in-memory RHES hour.

        The packaged weather table remains immutable on disk. A live or
        fallback snapshot only replaces the requested 15-minute-compatible
        hour in this engine instance, across the existing weather grid. Rank
        distributions remain the frozen ERA5 reference, so a live value is
        comparable without pretending the city model has acquired street-level
        resolution.
        """
        values = (snapshot or {}).get("rhes_input") or {}
        if (snapshot or {}).get("status") == "ERROR" or not values:
            self._last_environment_snapshot = snapshot
            return None
        ts = pd.Timestamp(timestamp)
        if ts.tzinfo is not None:
            ts = ts.tz_convert("UTC").tz_localize(None)
        bucket_min = int((CFG.get("shade") or {}).get("cache_bucket_minutes", 15))
        if bucket_min > 0:
            step = bucket_min * 60 * 1_000_000_000
            ts = pd.Timestamp(ts.value - ts.value % step)
        if ts not in self._ts_index:
            ts = pd.Timestamp(self.weather_ts[
                np.argmin(np.abs(self.weather_ts - np.datetime64(ts)))
            ])
        # Historical replay already exists in the engine as a per-grid ERA5
        # field. The EnvironmentService snapshot is an aggregate display
        # summary, so writing its city mean into every grid cell would silently
        # flatten the spatial weather inputs and make cached demo recomputations
        # drift. Keep the refresh contract/status, but only overwrite fields
        # when a live observation/cache supplies direct values.
        source = str((snapshot or {}).get("source") or "")
        status = str((snapshot or {}).get("status") or "")
        if source == getattr(self.weather_provider, "name", None) and status in {"CACHED", "FALLBACK"}:
            self._last_environment_snapshot = snapshot
            return ts.isoformat()
        mask = self.weather["timestamp"] == ts
        mapping = {
            "temperature_c": "air_temperature_c",
            "humidity_pct": "relative_humidity_pct",
            "wind_speed_ms": "wind_speed_ms",
            "solar_radiation_wm2": "solar_radiation_wm2",
        }
        for source, target in mapping.items():
            if source in values:
                self.weather.loc[mask, target] = pd.to_numeric(
                    values[source], errors="coerce")
        self._last_environment_snapshot = snapshot
        return ts.isoformat()

    def _load_roads(self):
        s = pd.read_parquet(self.paths["static_features"],
            columns=list(STATIC_COLUMNS) if is_public_profile(self.cfg) else None)
        s["glon"] = pd.to_numeric(s["grid_lon"], errors="coerce").astype(float).round(4)
        s["glat"] = pd.to_numeric(s["grid_lat"], errors="coerce").astype(float).round(4)
        cols = ["road_id", "road_name", "road_class", "road_subtype", "length_m",
                "glon", "glat", "tree_cover_ratio_20m", "tree_cover_ratio_50m",
                "building_coverage_ratio_50m", "mean_building_height_50m",
                "builtup_ratio_50m", "centroid_lon", "centroid_lat"]
        cols = [c for c in cols if c in s.columns]
        self.roads = s[cols].copy()

    def _load_modifier(self):
        if is_public_profile(self.cfg):
            self.modifier = _public_morphology_modifier(self.roads)
            self.model_meta = baseline_model_metadata()
            self.feature_columns = []
            return
        mp = self.paths["artifacts_dir"] / "modifier_predictions.parquet"
        targets = pd.read_parquet(self.paths["artifacts_dir"] / "modeling_table.parquet")
        keep = ["road_id"]
        for b in ("day", "night"):
            for c in (f"{b}_spatial_thermal_modifier", f"{b}_target_anomaly_c",
                      f"{b}_scene_count", f"{b}_mean_lst_err_k", f"{b}_target_iqr_c"):
                if c in targets.columns:
                    keep.append(c)
        self.modifier = targets[keep].copy()
        if mp.exists():
            preds = pd.read_parquet(mp)
            new = [c for c in preds.columns if c not in self.modifier.columns]
            self.modifier = self.modifier.merge(preds[["road_id"] + new], on="road_id", how="left")
        self.model_meta = {}
        mm = self.paths["models_dir"] / "model_metadata.json"
        if mm.exists():
            import json
            self.model_meta = json.load(open(mm, encoding="utf-8"))
        self.feature_columns = (self.model_meta.get("feature_columns")
                                or self._fallback_feature_columns())

    def _fallback_feature_columns(self):
        from .dataset import (BOOL_FEATURES, BUILDING_FEATURES, LANDCOVER_FEATURES,
                              ROAD_FEATURES)
        return [c for c in (LANDCOVER_FEATURES + BUILDING_FEATURES + ROAD_FEATURES
                            + BOOL_FEATURES)]

    # ------------------------------------------------------------------- helpers
    def _rank(self, var: str, value: float) -> float:
        arr = self._sorted.get(var)
        if arr is None or arr.size == 0 or value is None or not np.isfinite(value):
            return float("nan")
        return float(np.searchsorted(arr, value, side="right") / arr.size)

    def _strength_factor(self, branch: str) -> tuple[str, float]:
        if is_public_profile(self.cfg):
            return "PUBLIC_MORPHOLOGY_PRIOR", (0.95 if branch == "day" else 0.70)
        b = (self.model_meta.get("branches") or {}).get(branch, {})
        return b.get("model_strength", "unknown"), float(b.get("strength_factor", 0.29))

    def effective_weights(self, branch: str, preset: str | None = None) -> dict:
        """Preset weights with the ML term scaled by MODEL_STRENGTH.

        The weight freed by a weak model is redistributed to the macro and solar
        terms in their preset ratio, so the three weights still sum to 1 and the
        decomposition stays readable.
        """
        preset = preset or self._default_preset
        preset = RENAMED_PRESETS.get(preset, preset)
        base = self.cfg["rhes"]["presets"][preset]
        strength, factor = self._strength_factor(branch)
        w_spatial = base["spatial_weight"] * factor
        rest = 1.0 - w_spatial

        # At night there is no short-wave exposure to attenuate, and `road_heat`
        # forces `solar_exposure_penalty` to exactly 0. Leaving the preset's solar
        # weight in place there would not be a harmless no-op: it compresses RHES
        # into [0, 100*(1-w_solar)] and makes `weights_used` advertise a solar
        # contribution that cannot exist. The spare weight goes to macro, the only
        # remaining term with real variation after dark.
        solar_share = 0.0 if branch == "night" else base["solar_weight"]
        macro_solar = base["macro_weight"] + solar_share
        if macro_solar <= 0:
            return {"macro": rest, "spatial": w_spatial, "solar": 0.0,
                    "preset": preset, "strength": strength, "strength_factor": factor}
        result = {
            "macro": rest * base["macro_weight"] / macro_solar,
            "spatial": w_spatial,
            "solar": rest * solar_share / macro_solar,
            "preset": preset, "strength": strength, "strength_factor": factor,
        }
        if is_public_profile(self.cfg):
            result.update(profile_contract())
        return result

    # ------------------------------------------------------------------- shadows
    @property
    def shadow_engine(self):
        if is_public_profile(self.cfg):
            return None
        if self._shadow_engine is None and self._load_shadows:
            from .shadow import ShadowEngine
            self._shadow_engine = ShadowEngine(self.cfg)
        return self._shadow_engine

    # ------------------------------------------------------------------ macro
    def macro_components(self, timestamp) -> dict:
        """Macro heat score for one UTC timestamp, per weather grid cell."""
        ts = pd.Timestamp(timestamp)
        if ts.tzinfo is not None:
            ts = ts.tz_convert("UTC").tz_localize(None)
        if ts not in self._ts_index:
            # Snap to the nearest available hour inside the weather window.
            nearest = self.weather_ts[np.argmin(np.abs(self.weather_ts - np.datetime64(ts)))]
            ts = pd.Timestamp(nearest)
        sub = self.weather[self.weather.timestamp == ts]
        mw = self.cfg["rhes"]["macro_components"]
        out = []
        for _, r in sub.iterrows():
            t_c = self._rank("air_temperature_c", r.air_temperature_c)
            h_c = self._rank("relative_humidity_pct", r.relative_humidity_pct)
            s_c = self._rank("solar_radiation_wm2", r.solar_radiation_wm2)
            w_c = self._rank("wind_speed_ms", r.wind_speed_ms)
            wind_cooling = 1.0 - w_c if np.isfinite(w_c) else np.nan
            comps = {"temperature_component": t_c, "humidity_component": h_c,
                     "solar_component": s_c, "wind_cooling_component": wind_cooling}
            avail = {k: np.isfinite(v) for k, v in comps.items()}
            weights = {"temperature_component": mw["temperature"],
                       "humidity_component": mw["humidity"],
                       "solar_component": mw["solar"],
                       "wind_cooling_component": mw["wind_cooling"]}
            tot = sum(weights[k] for k, ok in avail.items() if ok)
            score = (sum(weights[k] * comps[k] for k, ok in avail.items() if ok) / tot * 100.0
                     if tot > 0 else np.nan)
            out.append({
                "timestamp": ts, "grid_lon": r.glon, "grid_lat": r.glat,
                **comps, "macro_heat_score": score,
                "macro_air_temperature_c": finite_or_none(r.air_temperature_c),
                "macro_relative_humidity_pct": finite_or_none(r.relative_humidity_pct),
                "macro_wind_speed_ms": finite_or_none(r.wind_speed_ms),
                "macro_solar_radiation_wm2": finite_or_none(r.solar_radiation_wm2),
            })
        return pd.DataFrame(out)

    # -------------------------------------------------------------------- RHES
    def road_heat(self, timestamp, road_ids=None, preset: str | None = None,
                  include_shadow: bool = True) -> pd.DataFrame:
        """RHES for every road at one UTC timestamp.

        `timestamp` is floored to the configured bucket (15 min) first. The
        whole system already declares that resolution — `shade.cache_bucket_minutes`
        is 15 and `cache.heat_field_buckets` is 96/day — and every cache above
        this call is keyed on it, but this function alone computed at the exact
        instant: `solar_position` takes the seconds as given, so RHES moved
        continuously while the shadow stepped every 15 minutes.

        That mismatch was not harmless. Two timestamps in one bucket gave fields
        differing by up to 0.22 RHES on 10 154 of 18 622 roads, and the caches
        keyed by bucket returned whichever of the two was asked for **first**.
        Reproduced end to end: `/api/schedule/compare` served 24 703.5 or
        24 703.4 RHES·min for `scenario_a_6tasks` depending on what the server
        had been asked before, and a freshly started server returned the other
        one. Snapping here makes the engine's real resolution equal the one it
        advertises, which is what makes the caches above it correct rather than
        merely fast.
        """
        ts = pd.Timestamp(timestamp)
        if ts.tzinfo is not None:
            ts = ts.tz_convert("UTC").tz_localize(None)
        bucket_min = int((CFG.get("shade") or {}).get("cache_bucket_minutes", 15))
        if bucket_min > 0:
            step = bucket_min * 60 * 1_000_000_000
            ts = pd.Timestamp(ts.value - ts.value % step)

        macro = self.macro_components(ts)
        pos = solar_position([ts]).iloc[0]
        is_day = bool(pos.solar_elevation > 0.0)
        branch = "day" if is_day else "night"
        w = self.effective_weights(branch, preset)

        df = self.roads.merge(self.modifier, on="road_id", how="left")
        df = df.merge(macro[["grid_lon", "grid_lat", "macro_heat_score",
                             "temperature_component", "humidity_component",
                             "solar_component", "wind_cooling_component",
                             "macro_air_temperature_c", "macro_relative_humidity_pct",
                             "macro_wind_speed_ms", "macro_solar_radiation_wm2"]],
                      left_on=["glon", "glat"], right_on=["grid_lon", "grid_lat"], how="left")
        if is_public_profile(self.cfg):
            required_weather = ["macro_air_temperature_c", "macro_relative_humidity_pct",
                                "macro_wind_speed_ms", "macro_solar_radiation_wm2",
                                "macro_heat_score", "solar_component"]
            available = np.isfinite(df[required_weather].to_numpy(dtype=float)).all(axis=1)
            if not available.all():
                # Do not pass NaN to legacy route/schedule fallbacks, which
                # interpret absent edge heat as zero exposure.
                raise PublicBaselineInputError(
                    "PUBLIC_BASELINE_MISSING_WEATHER_INPUT:" + str(int((~available).sum())))

        # Spatial modifier -> 0-100 by robust rank across all roads (1st..99th).
        raw_mod = df.get(f"{branch}_spatial_thermal_modifier")
        if raw_mod is None:
            raw_mod = pd.Series(np.nan, index=df.index)
        df["spatial_modifier_raw_c"] = raw_mod
        df["spatial_modifier"] = robust_percentile_rank(raw_mod.to_numpy(dtype=float))

        # Shade
        if include_shadow and self.shadow_engine is not None:
            bs = self.shadow_engine.building_shadow_fraction(ts, road_ids=df.road_id)
            df["building_shadow_fraction"] = bs.to_numpy()
        else:
            df["building_shadow_fraction"] = np.nan
        from .shadow import tree_shade_potential
        static_tree = df[["road_id", "tree_cover_ratio_20m"]].copy()
        if is_public_profile(self.cfg) and "tree_cover_ratio_50m" in df.columns:
            # Blend immediate road-edge canopy (20 m) with corridor canopy (50 m)
            # and narrow-corridor footprint enclosure from public WorldCover/Overture data.
            t20 = df["tree_cover_ratio_20m"].fillna(0.0).clip(0.0, 1.0)
            t50 = df["tree_cover_ratio_50m"].fillna(0.0).clip(0.0, 1.0)
            static_tree["tree_cover_ratio_20m"] = (0.72 * t20 + 0.28 * t50).clip(0.0, 1.0)
        df["tree_shade_potential"] = tree_shade_potential(
            static_tree, solar_elevation_deg=float(pos.solar_elevation)).to_numpy()
        if is_public_profile(self.cfg) and is_day and "building_coverage_ratio_50m" in df.columns:
            enclosure = _public_corridor_enclosure(df, float(pos.solar_elevation))
            df["effective_shade"] = np.clip(
                1.0 - (1.0 - enclosure) * (1.0 - df["tree_shade_potential"].fillna(0.0).to_numpy()),
                0.0, 1.0,
            )
        else:
            df["effective_shade"] = [
                combine_shade(b, t) for b, t in
                zip(df.building_shadow_fraction, df.tree_shade_potential)
            ]
        # At night there is no short-wave exposure to attenuate.
        solar_component = df["solar_component"].fillna(0.0).to_numpy()
        if not is_day:
            solar_component = np.zeros_like(solar_component)
        df["solar_exposure_penalty"] = 100.0 * solar_component * (1.0 - df.effective_shade.to_numpy())

        # Weighted combination. Components that are unavailable are dropped and
        # the rest renormalised (recorded in `weights_used`).
        parts = {
            "macro": (df.macro_heat_score.to_numpy(dtype=float), w["macro"]),
            "spatial": (df.spatial_modifier.to_numpy(dtype=float), w["spatial"]),
            "solar": (df.solar_exposure_penalty.to_numpy(dtype=float), w["solar"]),
        }
        num = np.zeros(len(df)); den = np.zeros(len(df))
        for _, (vals, wt) in parts.items():
            ok = np.isfinite(vals) & (wt > 0)
            num[ok] += wt * vals[ok]
            den[ok] += wt
        with np.errstate(invalid="ignore", divide="ignore"):
            rhes = np.where(den > 0, num / np.maximum(den, 1e-12), np.nan)
        df["rhes"] = np.clip(rhes, 0.0, 100.0)

        df["confidence"] = self._confidence(df, branch)
        if is_public_profile(self.cfg):
            df["confidence_status"] = "NOT_VALIDATED"
            df["thermal_profile"] = self.cfg["release_profile"]
            df["learning_modifier_status"] = "UNAVAILABLE"
            df["building_shadow_status"] = "UNAVAILABLE"
        df["timestamp_utc"] = ts
        df["branch"] = branch
        df["solar_azimuth"] = float(pos.solar_azimuth)
        df["solar_elevation"] = float(pos.solar_elevation)
        df["weights_used"] = [w] * len(df)
        return df

    def _confidence(self, df: pd.DataFrame, branch: str) -> np.ndarray:
        """0-1 evidence score. Shown as opacity in the map: low-confidence roads
        are drawn fainter rather than hidden.

        Two notes that matter for reading this score, both measured on the
        shipped data rather than assumed:

        * `scene_ev` is scaled by the scene count actually observed, not by a
          fixed constant. It used to divide by a hard-coded 8, and the observed
          coverage here does not reach 8 in either branch — day spans 4-6
          scenes, night 4-9 — so the term was pinned into [0.50, 0.75] by day
          and [0.50, 1.00] by night, where the top of the range is a clip rather
          than a measurement. Against a declared weight of 0.30 that is a
          contribution 0.075 wide by day. The declared weight was not the
          effective one; this version spans the full [0, 1].
        * `scene_count` and `mean_lst_err_k` are positively correlated, and
          strongly so by day (Spearman +0.865 day, +0.459 night, measured on
          `road_heat` at solar noon and at midnight): roads covered by more
          ECOSTRESS scenes are also the roads whose retrievals are noisier. The
          two LST axes are therefore not independent, and they pull the score in
          opposite directions. More scenes does **not** imply higher confidence
          here, and this score does not claim it does.
        """
        if is_public_profile(self.cfg):
            return np.zeros(len(df))
        n = df.get(f"{branch}_scene_count")
        if n is not None:
            v = n.to_numpy(dtype=float)
            top = float(np.nanmax(v)) if np.isfinite(v).any() else 0.0
            # Relative coverage: 1.0 = best-covered road in this batch.
            scene_ev = np.clip(v / top, 0, 1) if top > 0 else np.zeros(len(df))
            scene_ev = np.where(np.isfinite(scene_ev), scene_ev, 0.0)
        else:
            scene_ev = np.zeros(len(df))

        sp = float((self.model_meta.get("branches", {}).get(branch, {})
                    .get("metrics_spatial_cv", {}) or {}).get("spearman", np.nan))
        model_ev = float(np.clip((sp if np.isfinite(sp) else 0.0) / 0.35, 0, 1))

        err = df.get(f"{branch}_mean_lst_err_k")
        if err is not None and err.notna().any():
            e = err.to_numpy(dtype=float)
            lo, hi = np.nanmin(e), float(np.nanpercentile(e, 90))
            lst_ev = np.clip(1.0 - (e - lo) / max(hi - lo, 1e-9), 0, 1)
            lst_ev = np.where(np.isfinite(lst_ev), lst_ev, 0.3)
        else:
            lst_ev = np.full(len(df), 0.3)

        cols = [c for c in self.feature_columns if c in df.columns]
        if cols:
            complete = df[cols].notna().mean(axis=1).to_numpy(dtype=float)
        else:
            complete = np.ones(len(df))

        conf = (CONFIDENCE_WEIGHTS["scene_evidence"] * scene_ev
                + CONFIDENCE_WEIGHTS["model_performance"] * model_ev
                + CONFIDENCE_WEIGHTS["lst_error"] * lst_ev
                + CONFIDENCE_WEIGHTS["feature_completeness"] * complete)
        return np.clip(conf, 0.0, 1.0)

    # ----------------------------------------------------------------- public API
    def get_road_heat(self, road_id: str, timestamp, preset: str | None = None) -> dict:
        """Single-road response. Shape is the documented `GET /api/roads/{id}` contract."""
        df = self.road_heat(timestamp, road_ids=[road_id], preset=preset)
        row = df[df.road_id == road_id]
        if row.empty:
            return {"error": "unknown road_id", "road_id": road_id}
        r = row.iloc[0]
        w = r.weights_used
        _branch_meta = (self.model_meta.get("branches", {}) or {}).get(r.branch, {})
        return {
            "road_id": r.road_id,
            "road_name": _clean_name(r.get("road_name")),
            "road_class": r.get("road_class"),
            "timestamp": pd.Timestamp(timestamp).isoformat(),
            "timestamp_utc": r.timestamp_utc.isoformat(),
            "branch": r.branch,
            "rhes": round(float(r.rhes), 1),
            "confidence": round(float(r.confidence), 3),
            "macro_heat": round(float(r.macro_heat_score), 1),
            "spatial_modifier": None if not np.isfinite(r.spatial_modifier) else round(float(r.spatial_modifier), 1),
            "solar_penalty": round(float(r.solar_exposure_penalty), 1),
            "building_shadow_fraction": finite_or_none(round(float(r.building_shadow_fraction), 4)) if np.isfinite(r.building_shadow_fraction) else None,
            "tree_shade_potential": finite_or_none(round(float(r.tree_shade_potential), 4)),
            "effective_shade": finite_or_none(round(float(r.effective_shade), 4)),
            "macro_air_temperature_c": finite_or_none(r.macro_air_temperature_c),
            "macro_relative_humidity_pct": finite_or_none(r.macro_relative_humidity_pct),
            "macro_wind_speed_ms": finite_or_none(r.macro_wind_speed_ms),
            "macro_solar_radiation_wm2": finite_or_none(r.macro_solar_radiation_wm2),
            "solar_azimuth": round(float(r.solar_azimuth), 1),
            "solar_elevation": round(float(r.solar_elevation), 1),
            "weights_used": w,
            "spatial_modifier_raw_c": finite_or_none(r.spatial_modifier_raw_c),
            # `spatial_modifier_raw_c` is the model's predicted *target*, and the
            # two branches do not predict the same quantity: the shipped day
            # model is `day_target_robust_z` (a dimensionless scene-relative
            # z-score, MAE 0.42 z) and the shipped night model is
            # `night_target_anomaly_c` (kelvin, MAE 0.83 K). The `_c` in the
            # column name dates from v1, when both branches were anomaly_c - it
            # is kept because the column is written into shipped artifacts, but
            # a reader shown 0.42 and 0.83 side by side would take them for the
            # same thing. The unit travels with the value instead.
            "spatial_modifier_target": _branch_meta.get("target"),
            "spatial_modifier_unit": (None if is_public_profile(self.cfg) else
                                      "K" if _branch_meta.get("target_tag") == "anomaly_c" else "z"),
            **({"release_profile": profile_contract()} if is_public_profile(self.cfg) else {}),
            "disclaimer": DISCLAIMER,
        }

    def heatmap(self, timestamp, preset: str | None = None,
                bbox: tuple | None = None, limit: int | None = None) -> pd.DataFrame:
        df = self.road_heat(timestamp, preset=preset)
        if bbox is not None:
            minx, miny, maxx, maxy = bbox
            df = df[(df.centroid_lon >= minx) & (df.centroid_lon <= maxx)
                    & (df.centroid_lat >= miny) & (df.centroid_lat <= maxy)]
        keep = ["road_id", "rhes", "confidence", "macro_heat_score", "spatial_modifier",
                "effective_shade", "building_shadow_fraction", "solar_exposure_penalty",
                "spatial_modifier_raw_c", "branch", "macro_air_temperature_c",
                "macro_relative_humidity_pct", "macro_wind_speed_ms",
                "macro_solar_radiation_wm2", "centroid_lon", "centroid_lat"]
        keep = [c for c in keep if c in df.columns]
        out = df[keep].rename(columns={"macro_heat_score": "macro_heat",
                                       "effective_shade": "shade"})
        out["timestamp_utc"] = pd.Timestamp(timestamp).isoformat()
        if limit:
            out = out.head(limit)
        return out

    def timestamps(self) -> list[str]:
        return [pd.Timestamp(t).isoformat() for t in self.weather_ts]


_PUBLIC_ROAD_OPENNESS = {
    "motorway": 0.95,
    "trunk": 0.92,
    "primary": 0.85,
    "secondary": 0.72,
    "tertiary": 0.52,
    "unclassified": 0.48,
    "residential": 0.34,
    "service": 0.36,
    "living_street": 0.22,
    "cycleway": 0.18,
    "pedestrian": 0.14,
    "footway": 0.10,
    "path": 0.08,
    "steps": 0.10,
    "track": 0.15,
}


def _public_morphology_modifier(roads: pd.DataFrame) -> pd.DataFrame:
    """Explicit, license-clean urban-morphology heat modifier from public columns.

    Uses only ESA WorldCover 10 m (`builtup_ratio_50m`, `tree_cover_ratio_20m`,
    `tree_cover_ratio_50m`) and Overture Maps (`building_coverage_ratio_50m`,
    `road_class`). No CNBH building heights or learned LST models are used.
    """
    out = roads[["road_id"]].copy()
    n = len(roads)
    builtup = (roads["builtup_ratio_50m"].fillna(0.5).clip(0.0, 1.0).to_numpy(dtype=float)
               if "builtup_ratio_50m" in roads.columns else np.full(n, 0.5))
    tree20 = (roads["tree_cover_ratio_20m"].fillna(0.0).clip(0.0, 1.0).to_numpy(dtype=float)
              if "tree_cover_ratio_20m" in roads.columns else np.zeros(n))
    tree50 = (roads["tree_cover_ratio_50m"].fillna(0.0).clip(0.0, 1.0).to_numpy(dtype=float)
              if "tree_cover_ratio_50m" in roads.columns else np.zeros(n))
    bldg50 = (roads["building_coverage_ratio_50m"].fillna(0.0).clip(0.0, 1.0).to_numpy(dtype=float)
              if "building_coverage_ratio_50m" in roads.columns else np.zeros(n))
    if "road_class" in roads.columns:
        openness = roads["road_class"].astype(str).str.lower().map(_PUBLIC_ROAD_OPENNESS).fillna(0.50).to_numpy(dtype=float)
    else:
        openness = np.full(n, 0.50)

    canopy = 0.65 * tree20 + 0.35 * tree50
    out["day_spatial_thermal_modifier"] = (
        0.44 * builtup + 0.34 * openness - 0.52 * canopy - 0.12 * bldg50
    )
    out["night_spatial_thermal_modifier"] = (
        0.55 * builtup + 0.25 * bldg50 + 0.15 * openness - 0.30 * tree50
    )
    return out


def _public_corridor_enclosure(df: pd.DataFrame, solar_elevation_deg: float) -> np.ndarray:
    """2-D street-corridor enclosure proxy from Overture footprint density and road width class."""
    if solar_elevation_deg <= 3.0:
        return np.zeros(len(df), dtype=float)
    bldg = df["building_coverage_ratio_50m"].fillna(0.0).clip(0.0, 1.0).to_numpy(dtype=float)
    openness = (df["road_class"].astype(str).str.lower().map(_PUBLIC_ROAD_OPENNESS).fillna(0.50).to_numpy(dtype=float)
                if "road_class" in df.columns else np.full(len(df), 0.50))
    narrowness = np.clip(1.0 - openness, 0.05, 0.95)
    # Lower sun angles increase lateral corridor shading from adjacent footprints.
    low_sun_boost = np.clip((75.0 - min(max(solar_elevation_deg, 5.0), 75.0)) / 65.0, 0.20, 1.0)
    return np.clip(0.65 * bldg * narrowness * (0.45 + 0.55 * low_sun_boost), 0.0, 0.55)


def _clean_name(v):
    """v0 road_name is sometimes a NaN float, sometimes an empty string."""
    if v is None:
        return None
    if isinstance(v, float):
        return None if not np.isfinite(v) else str(v)
    s = str(v).strip()
    return s or None


DISCLAIMER = (
    "RHES (Relative Heat Exposure Score) is a relative decision-support indicator "
    "derived from open meteorological, remote-sensing and urban-form data. "
    "It is not WBGT and must not be interpreted as a medical or occupational "
    "safety threshold."
)


if __name__ == "__main__":
    import time

    # Shadows ON: this smoke test prints `effective_shade`, and with shadows off
    # every `building_shadow_fraction` is NaN, so the column it prints would be
    # tree shade wearing a label that says otherwise.
    eng = HeatEngine()
    ts = "2026-07-20T04:00:00"
    t0 = time.time()
    df = eng.road_heat(ts)
    print(f"road_heat({ts}) {len(df)} roads in {time.time()-t0:.1f}s")
    print(df[["road_id", "rhes", "confidence", "macro_heat_score", "spatial_modifier",
              "solar_exposure_penalty", "effective_shade"]].describe().round(2).to_string())
    rid = df.sort_values("rhes", ascending=False).road_id.iloc[0]
    import json
    print(json.dumps(eng.get_road_heat(rid, ts), ensure_ascii=False, indent=2)[:900])
