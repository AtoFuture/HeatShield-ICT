"""Thermal target construction and feature matrix assembly.

Two hard rules enforced here
----------------------------
1. NO coordinate leakage. `centroid_lon/lat`, `geom_centroid_*`, `grid_lon/lat`
   are never model features. They are used only for spatial blocking and maps.
   A model that can see where a road is will memorise the map instead of
   learning urban form.
2. NO ECOSTRESS information in the features. The LST table supplies the target
   only. `assert_no_target_leakage` fails loudly if a target-derived column ever
   reaches the feature matrix.

Target (per road segment, day and night separately)
---------------------------------------------------
For scene s:  anomaly_c = LST_segment - median(LST over all segments in s)
              robust_z  = anomaly_c / (IQR_s / 1.349)
Road target = median over that road's usable scenes. Scenes are never pooled
across day/night, and absolute LST is never a label: scene-to-scene differences
in month, hour and weather state make absolute values incomparable.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from .common import CFG, ensure_dirs, paths, robust_sigma, write_json

# --------------------------------------------------------------- feature lists
# Columns in hdu_road_static_features.parquet that are legitimate urban-form
# predictors. Verified to exist against the real schema before use.
LANDCOVER_FEATURES = [
    "tree_cover_ratio_10m", "tree_cover_ratio_20m", "tree_cover_ratio_50m",
    "shrubland_ratio_50m", "grassland_ratio_20m", "grassland_ratio_50m",
    "cropland_ratio_20m", "cropland_ratio_50m",
    "builtup_ratio_10m", "builtup_ratio_20m", "builtup_ratio_50m",
    "water_ratio_20m", "water_ratio_50m", "bare_ratio_50m",
]
BUILDING_FEATURES = [
    "building_count_20m", "building_count_50m",
    "building_coverage_ratio_20m", "building_coverage_ratio_50m",
    "mean_building_height_20m", "mean_building_height_50m",
    "median_building_height_50m", "max_building_height_50m",
    "std_building_height_50m", "areawt_mean_building_height_50m",
    "building_height_density_20m", "building_height_density_50m",
    "height_width_proxy_20m", "height_width_proxy_50m",
]
ROAD_FEATURES = ["length_m", "max_speed_kph", "road_width_m"]
BOOL_FEATURES = ["access_denied", "is_bridge", "is_tunnel"]

# Never features — coordinates and identifiers.
FORBIDDEN_FEATURE_PATTERNS = (
    "centroid_lon", "centroid_lat", "geom_centroid", "grid_lon", "grid_lat",
    "longitude", "latitude", "lon", "lat",
)

TARGET_DERIVED_PREFIXES = ("lst_", "scene_", "anomaly", "robust_z", "target")


def assert_no_target_leakage(feature_cols) -> None:
    """Raise if any feature column could leak the target or the location."""
    bad = []
    for c in feature_cols:
        cl = c.lower()
        if any(p in cl for p in FORBIDDEN_FEATURE_PATTERNS):
            bad.append((c, "coordinate"))
        elif cl.startswith(TARGET_DERIVED_PREFIXES):
            bad.append((c, "target-derived"))
    if bad:
        raise AssertionError(f"feature leakage detected: {bad}")


# ------------------------------------------------------------------- targets
def build_targets(cfg: dict | None = None) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Return (road_targets, scene_table, audit)."""
    cfg = cfg or CFG
    tc = cfg["thermal_model"]
    p = paths()

    lst = pd.read_parquet(p["lst_table"])
    lst = lst[lst["lst_skin_mean_c"].notna()].copy()

    scenes = lst.groupby("scene_utc").agg(
        lst_median_c=("lst_skin_mean_c", "median"),
        lst_q1_c=("lst_skin_mean_c", lambda s: s.quantile(0.25)),
        lst_q3_c=("lst_skin_mean_c", lambda s: s.quantile(0.75)),
        n_road_valid=("lst_skin_mean_c", "size"),
        is_day=("scene_is_day", "first"),
        cloud_frac=("scene_cloud_frac", "first"),
    )
    scenes["lst_iqr_c"] = scenes.lst_q3_c - scenes.lst_q1_c
    scenes["robust_sigma_c"] = scenes.lst_iqr_c / 1.349
    scenes["usable"] = scenes.robust_sigma_c >= tc["min_scene_sigma_c"]
    scenes["exclusion_reason"] = np.where(
        scenes.usable, "", "robust_sigma_c below min_scene_sigma_c"
    )

    used = scenes[scenes.usable]
    lst = lst[lst.scene_utc.isin(used.index)].copy()
    lst = lst[lst.lst_skin_valid_frac >= tc["min_valid_frac"]]
    lst = lst.merge(used[["lst_median_c", "robust_sigma_c"]], on="scene_utc", how="left")
    lst["anomaly_c"] = lst.lst_skin_mean_c - lst.lst_median_c
    lst["robust_z"] = lst.anomaly_c / lst.robust_sigma_c

    def _agg(g: pd.DataFrame, suffix: str) -> pd.DataFrame:
        out = g.groupby("road_id").agg(**{
            f"{suffix}_target_anomaly_c": ("anomaly_c", "median"),
            f"{suffix}_target_robust_z": ("robust_z", "median"),
            f"{suffix}_scene_count": ("anomaly_c", "size"),
            f"{suffix}_target_iqr_c": ("anomaly_c", lambda s: s.quantile(0.75) - s.quantile(0.25)),
            f"{suffix}_mean_lst_err_k": ("lst_skin_err_mean_k", "mean"),
            f"{suffix}_mean_valid_frac": ("lst_skin_valid_frac", "mean"),
        })
        return out

    day = _agg(lst[lst.scene_is_day], "day")
    night = _agg(lst[~lst.scene_is_day], "night")
    targets = day.join(night, how="outer")

    # The v1 deliverable primary target name required by the spec.
    targets["day_surface_thermal_modifier_target"] = targets.get("day_target_anomaly_c")
    targets["night_surface_thermal_modifier_target"] = targets.get("night_target_anomaly_c")

    min_n = tc["min_scenes_per_road"]
    targets["day_trainable"] = targets.get("day_scene_count", 0).fillna(0) >= min_n
    targets["night_trainable"] = targets.get("night_scene_count", 0).fillna(0) >= min_n
    targets = targets.reset_index()

    audit = {
        "scenes_total": int(len(scenes)),
        "scenes_usable": int(scenes.usable.sum()),
        "scenes_excluded": scenes.loc[~scenes.usable, "exclusion_reason"].value_counts().to_dict(),
        "scenes_used_day": int((scenes.usable & scenes.is_day).sum()),
        "scenes_used_night": int((scenes.usable & ~scenes.is_day).sum()),
        "roads_total": int(len(targets)),
        "roads_trainable_day": int(targets.day_trainable.sum()),
        "roads_trainable_night": int(targets.night_trainable.sum()),
        "min_scenes_per_road": min_n,
        "min_valid_frac": tc["min_valid_frac"],
        "target_note": (
            "Target is the per-road median ECOSTRESS land-surface SKIN temperature "
            "anomaly against the median of the same acquisition. It is a relative "
            "surface thermal modifier, NOT air temperature, NOT WBGT, NOT ground truth."
        ),
    }
    return targets, scenes.reset_index(), audit


# ------------------------------------------------------------------ features
def load_road_geometry() -> pd.DataFrame:
    """Segment geometry in the analysis CRS, with a bearing for each segment."""
    import geopandas as gpd

    p = paths()
    g = gpd.read_file(p["roads_geojson"])
    if g.crs is None or g.crs.to_epsg() != 32651:
        g = g.to_crs(32651)
    cent = g.geometry.centroid
    coords = np.column_stack([cent.x.values, cent.y.values])
    # Bearing from each segment's first->last vertex (0 = north, clockwise).
    def _bearing(geom):
        xs, ys = geom.xy
        if len(xs) < 2:
            return np.nan
        dx, dy = xs[-1] - xs[0], ys[-1] - ys[0]
        if dx == 0 and dy == 0:
            return np.nan
        return float((np.degrees(np.arctan2(dx, dy))) % 360.0)

    out = pd.DataFrame({
        "road_id": g.road_id.values,
        "centroid_x_m": coords[:, 0],
        "centroid_y_m": coords[:, 1],
        "road_bearing": g.geometry.map(_bearing).values,
    })
    out["sin_bearing"] = np.sin(np.radians(out.road_bearing))
    out["cos_bearing"] = np.cos(np.radians(out.road_bearing))
    return out


def build_features(cfg: dict | None = None, max_nan_frac: float = 0.5):
    """Static road-level feature matrix. Returns (features_df, meta)."""
    cfg = cfg or CFG
    p = paths()
    static = pd.read_parquet(p["static_features"])
    geo = load_road_geometry()
    df = static.merge(geo, on="road_id", how="inner", validate="1:1")

    derived = pd.DataFrame({"road_id": df.road_id.values})
    derived["vegetation_ratio_20m"] = (
        df.tree_cover_ratio_20m + df.grassland_ratio_20m
        + df.cropland_ratio_20m + df.shrubland_ratio_20m
    )
    derived["vegetation_ratio_50m"] = (
        df.tree_cover_ratio_50m + df.grassland_ratio_50m
        + df.cropland_ratio_50m + df.shrubland_ratio_50m
    )
    derived["impervious_proxy_50m"] = df.builtup_ratio_50m
    derived["open_space_proxy_50m"] = (
        1.0 - df.builtup_ratio_50m - df.water_ratio_50m - derived.vegetation_ratio_50m
    ).clip(0.0, 1.0)
    # Built volume proxy: plan-area coverage x height. A 2-D x 1-D proxy for
    # built mass, NOT a 3-D volume and NOT a sky-view factor.
    derived["building_mass_proxy_20m"] = (
        df.building_coverage_ratio_20m * df.mean_building_height_20m
    )
    derived["building_mass_proxy_50m"] = (
        df.building_coverage_ratio_50m * df.mean_building_height_50m
    )
    derived["canopy_mass_proxy_50m"] = df.tree_cover_ratio_50m

    num_cols = LANDCOVER_FEATURES + BUILDING_FEATURES + ROAD_FEATURES + BOOL_FEATURES
    num_cols = [c for c in num_cols if c in df.columns]
    missing = [c for c in (LANDCOVER_FEATURES + BUILDING_FEATURES + ROAD_FEATURES) if c not in df.columns]

    base = df[num_cols + ["road_bearing", "sin_bearing", "cos_bearing", "road_id", "road_class"]].copy()
    for c in BOOL_FEATURES:
        if c in base:
            base[c] = base[c].astype(float)

    feats = base.merge(derived, on="road_id", how="left")

    # One-hot the road class (19 levels, heavily imbalanced). Coordinates stay out.
    cls = feats.pop("road_class").fillna("unknown")
    top = cls.value_counts().head(8).index
    ohe = pd.get_dummies(cls.where(cls.isin(top), "other"), prefix="roadclass", dtype=float)
    feats = pd.concat([feats, ohe], axis=1)

    # Drop near-empty columns rather than imputing them into existence.
    nan_frac = feats.isna().mean()
    dropped = sorted(nan_frac[nan_frac > max_nan_frac].index)
    feats = feats.drop(columns=dropped)
    feats = feats.fillna({c: np.nan for c in feats.columns})

    feature_cols = [c for c in feats.columns if c != "road_id"]
    assert_no_target_leakage(feature_cols)

    meta = {
        "n_roads": int(len(feats)),
        "n_features": len(feature_cols),
        "feature_columns": feature_cols,
        "dropped_high_nan_columns": dropped,
        "max_nan_frac": max_nan_frac,
        "missing_from_static_table": missing,
        "coordinate_columns_excluded": [
            "centroid_lon", "centroid_lat", "geom_centroid_lon",
            "geom_centroid_lat", "grid_lon", "grid_lat",
        ],
        "note": (
            "Coordinates are excluded from the feature matrix by design; they are "
            "used only for spatial blocking and maps. NaN is preserved (not imputed) "
            "for tree models; linear models impute the median inside their pipeline."
        ),
    }
    return feats, meta


# -------------------------------------------------------------- spatial blocks
def spatial_blocks(features: pd.DataFrame, cfg: dict | None = None) -> pd.DataFrame:
    """Assign 1 km x 1 km block ids in EPSG:32651 for blocked cross-validation."""
    cfg = cfg or CFG
    size = float(cfg["thermal_model"]["block_size_m"])
    geo = load_road_geometry()[["road_id", "centroid_x_m", "centroid_y_m"]]
    out = features[["road_id"]].merge(geo, on="road_id", how="left")
    bx = np.floor(out.centroid_x_m / size).astype("Int64")
    by = np.floor(out.centroid_y_m / size).astype("Int64")
    out["block_id"] = bx.astype(str) + "_" + by.astype(str)
    out["block_size_m"] = size
    return out[["road_id", "block_id", "centroid_x_m", "centroid_y_m", "block_size_m"]]


def assemble(cfg: dict | None = None, verbose: bool = True):
    """Build the modelling table: features + targets + spatial blocks."""
    cfg = cfg or CFG
    feats, fmeta = build_features(cfg)
    targets, scenes, audit = build_targets(cfg)
    blocks = spatial_blocks(feats, cfg)
    df = feats.merge(targets, on="road_id", how="left").merge(
        blocks.drop(columns=["block_size_m"]), on="road_id", how="left"
    )
    if verbose:
        print(f"[dataset] roads={len(df)} features={fmeta['n_features']} "
              f"blocks={df.block_id.nunique()} | trainable day={audit['roads_trainable_day']} "
              f"night={audit['roads_trainable_night']}")
    meta = {"features": fmeta, "targets": audit,
            "n_blocks": int(df.block_id.nunique()),
            "block_size_m": float(cfg["thermal_model"]["block_size_m"])}
    return df, meta


if __name__ == "__main__":
    ensure_dirs()
    df, meta = assemble()
    out = paths()["artifacts_dir"] / "modeling_table.parquet"
    df.to_parquet(out, index=False)
    write_json(paths()["artifacts_dir"] / "modeling_table_meta.json", meta)
    print(f"[dataset] wrote {out}")
