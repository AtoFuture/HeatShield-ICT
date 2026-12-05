"""Public baseline identity and fail-closed release-input verification."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath

PUBLIC_PROFILE = "public_baseline_v1"
MANIFEST_SCHEMA = "heatshield.public-release-inputs.v1"
STATIC_COLUMNS = (
    "road_id", "road_name", "road_class", "road_subtype", "length_m",
    "access_denied", "is_bridge", "is_tunnel", "grid_lon", "grid_lat",
    "tree_cover_ratio_20m", "tree_cover_ratio_50m", "builtup_ratio_50m",
    "building_coverage_ratio_50m", "centroid_lon", "centroid_lat",
)


class PublicBaselineInputError(ValueError):
    """The public baseline must not turn absent weather into zero exposure."""


def is_public_profile(cfg: dict) -> bool:
    return cfg.get("release_profile") == PUBLIC_PROFILE


def configure_public_state(cfg: dict, root: Path, state_dir: Path) -> None:
    """Keep every writable public output outside the immutable input roots."""
    root, state_dir = Path(root).resolve(), Path(state_dir).resolve()
    protected_roots = ("runtime_data", "models", "app", "heatshield_v1", "scripts", "demo")
    if state_dir == root or any(state_dir.is_relative_to(root / name) for name in protected_roots):
        raise ValueError("public mutable state must not overlap immutable release inputs")
    cfg["public_runtime_state_dir"] = str(state_dir)
    cfg["paths"].update({"artifacts_dir": str(state_dir / "artifacts/v1"),
        "cache_dir": str(state_dir / "cache"), "reports_dir": str(state_dir / "reports/v1"),
        "figures_dir": str(state_dir / "figures/v1")})
    cfg["v1_1"].update({"artifacts_dir": str(state_dir / "artifacts/v1_1"),
        "reports_dir": str(state_dir / "reports/v1_1"), "figures_dir": str(state_dir / "figures/v1_1"),
        "demo_routes_dir": str(state_dir / "demo/routes"), "demo_tasks_dir": str(state_dir / "demo/tasks")})


def profile_contract() -> dict:
    return {
        "profile": PUBLIC_PROFILE,
        "thermal_method": "MACRO_WEATHER_URBAN_MORPHOLOGY_AND_2D_CANOPY_BASELINE",
        "learning_modifier_status": "UNAVAILABLE",
        "building_shadow_status": "UNAVAILABLE",
        "urban_morphology_modifier_status": "EXPLICIT_PUBLIC_PRIOR",
        "lst_validation_status": "NOT_VALIDATED",
        "confidence_status": "NOT_VALIDATED",
        "model_upgrade": False,
        "spatial_weight": 0.30,
        "historical_weather_is_current_observation": False,
        "missing_weather_fails_closed": True,
        "mutable_state_separate_from_inputs": True,
        "scientific_boundary": (
            "Explicit untrained public baseline. Combines macro-weather ranks, "
            "an explicit urban-morphology relative index from WorldCover 2021 "
            "(built-up and tree-cover fractions) and Overture Maps (building "
            "footprint density and road class), plus a daytime two-dimensional "
            "canopy/corridor solar penalty. No CNBH building heights, learned "
            "LST model, 3D building shadow, WBGT, street air-temperature, or validation claim."
        ),
    }


def baseline_model_metadata() -> dict:
    result = profile_contract()
    result.update({"n_features": 0, "feature_columns": [], "branches": {
        branch: {"target": None, "target_tag": None,
                 "target_definition": "No learned or observed LST modifier is used.",
                 "model_strength": "UNAVAILABLE", "strength_factor": 0.0,
                 "metrics_spatial_cv": {}, "model_validation_status": "NOT_VALIDATED"}
        for branch in ("day", "night")}})
    return result


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def validate_public_manifest(root: Path, *, strict_tree: bool = False,
                             verify_hashes: bool = True) -> dict:
    root = Path(root).resolve()
    try:
        manifest = json.loads((root / "release_manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError("public release manifest is required") from None
    if manifest.get("schema") != MANIFEST_SCHEMA or manifest.get("profile") != PUBLIC_PROFILE:
        raise ValueError("public release manifest identity mismatch")
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise ValueError("public release manifest files are required")
    expected = {"release_manifest.json"}
    for row in files:
        rel = row.get("path", "")
        pure = PurePosixPath(rel)
        if (not rel or "\\" in rel or pure.is_absolute() or ".." in pure.parts
                or ":" in rel or rel in expected):
            raise ValueError("invalid public manifest path")
        lowered = rel.lower()
        if any(token in lowered for token in (
            ".joblib", ".pkl", ".pickle", "cnbh", "modifier_predictions",
            "modeling_table", "buildings_heights", "cache/shadow", ".secrets", ".env",
        )):
            raise ValueError("restricted public manifest payload: " + rel)
        target = root / rel
        if target.is_symlink() or not target.is_file() or not target.resolve().is_relative_to(root):
            raise ValueError("missing or linked public payload: " + rel)
        if verify_hashes and (target.stat().st_size != row.get("bytes")
                              or sha256(target) != row.get("sha256")):
            raise ValueError("public payload hash mismatch: " + rel)
        expected.add(rel)
    if "tree_sha256" in manifest:
        ordered = sorted(files, key=lambda row: row["path"])
        tree_bytes = "".join(f"{row['path']}\0{row['bytes']}\0{row['sha256']}\n" for row in ordered).encode()
        if hashlib.sha256(tree_bytes).hexdigest() != manifest["tree_sha256"]:
            raise ValueError("public manifest tree hash mismatch")
    if strict_tree:
        actual = {
            p.relative_to(root).as_posix()
            for p in root.rglob("*")
            if p.is_file() and not p.relative_to(root).as_posix().startswith("state/")
        }
        if actual != expected:
            raise ValueError("unexpected public context files: " + str(sorted(actual - expected)[:8]))
    return manifest


def validate_public_data(root: Path) -> dict:
    """Inspect only the small, declared data inputs; never inspect source corpora."""
    import pyarrow.parquet as pq
    root = Path(root)
    columns = pq.ParquetFile(root / "runtime_data/hdu_road_static_features.parquet").schema_arrow.names
    if set(columns) != set(STATIC_COLUMNS):
        raise ValueError("public static feature schema is not the explicit allowlist")
    if pq.ParquetFile(root / "runtime_data/hdu_road_static_features.parquet").schema_arrow.metadata:
        raise ValueError("public static features must not retain upstream schema metadata")
    meta = json.loads((root / "models/model_metadata.json").read_text(encoding="utf-8"))
    if meta != baseline_model_metadata():
        raise ValueError("public metadata must describe the untrained baseline exactly")
    # These are runtime roots in every profile. A file copied there outside the
    # manifest must not silently restore a legacy model, shadow, or prediction.
    for directory in ("models", "artifacts", "runtime_data"):
        for path in (root / directory).rglob("*"):
            if path.is_file() and any(token in path.name.lower() for token in (
                "cnbh", "modifier_predictions", "modeling_table", "buildings_heights",
                ".joblib", ".pkl", ".pickle",
            )):
                raise ValueError("restricted public runtime payload: " + path.name)
    import sqlite3
    database = root / "runtime_data/public_city/city_geometry.sqlite"
    with sqlite3.connect("file:" + database.as_posix() + "?mode=ro", uri=True) as con:
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        expected_tables = {"roads", "metadata", "connector_memberships", "road_index",
                           "road_index_rowid", "road_index_node", "road_index_parent"}
        if tables != expected_tables:
            raise ValueError("public city database must contain only public geometry/connector tables")
        road_columns = [row[1] for row in con.execute("PRAGMA table_info(roads)")]
        if road_columns != ["pk", "source_id", "class", "name", "geometry", "connectors"]:
            raise ValueError("public city road schema mismatch")
        metadata = {key: json.loads(value) for key, value in con.execute("SELECT key,value FROM metadata")}
        if metadata.get("no_thermal_columns") is not True or metadata.get("city_routing_graph_built") is not False:
            raise ValueError("public city metadata must not imply thermal scores or a routing graph")
    return profile_contract()
