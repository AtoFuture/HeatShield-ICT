"""HeatShield Hangzhou v1 — shared paths, config and small numeric helpers.

Scientific boundary (applies to every module in this package):
    RHES (Relative Heat Exposure Score) is a *relative decision-support proxy*
    built from open meteorological, remote-sensing and urban-form data.
    It is NOT WBGT. It is NOT a medical or occupational safety threshold.
    It is NOT ground truth of any kind.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import numpy as np
import yaml

# --------------------------------------------------------------------- paths
# PROJECT_ROOT is the repository root: the parent directory of heatshield_v1/.
# Derived from this file's location so the project keeps working after a move
# (the v0 config pinned an absolute path and broke when the tree was relocated).
# HEATSHIELD_ROOT overrides, for parity with the v0 pipeline.
_HERE = Path(__file__).resolve().parent
PROJECT_ROOT = Path(os.environ.get("HEATSHIELD_ROOT", _HERE.parent)).resolve()

CONFIG_PATH = _HERE / "config.yaml"


def load_config(path: Path | str | None = None) -> dict:
    """Load config.yaml. Paths inside stay relative to PROJECT_ROOT."""
    with open(path or CONFIG_PATH, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


CFG = load_config()

# The local research model remains the default. Public deployment is an
# explicit profile and requires a separately generated, hash-pinned context.
_profile = os.environ.get("HEATSHIELD_PROFILE", "local_model_v1")
if _profile not in {"local_model_v1", "public_baseline_v1"}:
    raise ValueError("Unknown HEATSHIELD_PROFILE")
CFG["release_profile"] = _profile
if _profile == "public_baseline_v1":
    from .release_profile import (configure_public_state, validate_public_manifest,
                                  validate_public_data)
    validate_public_manifest(PROJECT_ROOT)
    validate_public_data(PROJECT_ROOT)
    configure_public_state(CFG, PROJECT_ROOT, Path(os.environ.get(
        "HEATSHIELD_RUNTIME_DATA_DIR", str(PROJECT_ROOT / "state"))))
    CFG["v1_1"]["demo_mode"] = False


def resolve(rel: str | Path) -> Path:
    """Resolve a config-relative path against PROJECT_ROOT."""
    p = Path(rel)
    return p if p.is_absolute() else (PROJECT_ROOT / p)


def paths() -> dict[str, Path]:
    return {k: resolve(v) for k, v in CFG["paths"].items()}


def ensure_dirs() -> dict[str, Path]:
    p = paths()
    for key in ("models_dir", "artifacts_dir", "reports_dir", "figures_dir", "cache_dir"):
        p[key].mkdir(parents=True, exist_ok=True)
    return p


# ------------------------------------------------------------------ helpers
def robust_sigma(x: np.ndarray) -> float:
    """IQR / 1.349 — a normal-consistent robust scale estimate."""
    x = np.asarray(x, dtype=float)
    x = x[np.isfinite(x)]
    if x.size < 4:
        return float("nan")
    q1, q3 = np.percentile(x, [25, 75])
    return float((q3 - q1) / 1.349)


def robust_percentile_rank(x: np.ndarray, clip=(1.0, 99.0)) -> np.ndarray:
    """Map values to 0-100 by rank, so the result is monotone and outlier-safe.

    Ranks (not the raw values) are used because RHES is explicitly a *relative*
    indicator: it orders road segments against each other, it does not measure
    an absolute physical quantity.
    """
    x = np.asarray(x, dtype=float)
    out = np.full(x.shape, np.nan)
    ok = np.isfinite(x)
    if ok.sum() == 0:
        return out
    v = x[ok]
    lo, hi = np.percentile(v, clip)
    if hi <= lo:
        out[ok] = 50.0
        return out
    scaled = np.clip((v - lo) / (hi - lo), 0.0, 1.0)
    out[ok] = 100.0 * scaled
    return out


def percentile_rank_unit(x: np.ndarray) -> np.ndarray:
    """Empirical CDF -> 0..1, NaN-preserving. Used for macro heat components."""
    x = np.asarray(x, dtype=float)
    out = np.full(x.shape, np.nan)
    ok = np.isfinite(x)
    if ok.sum() == 0:
        return out
    v = x[ok]
    order = np.argsort(np.argsort(v))
    out[ok] = order / max(len(v) - 1, 1)
    return out


def combine_shade(building_shadow: float, tree_shade: float) -> float:
    """Probabilistic union of two *proxies*: no double counting when both apply.

    Both inputs are geometric/area proxies, not measured shade. See config.rhes.
    """
    b = 0.0 if building_shadow is None or not np.isfinite(building_shadow) else building_shadow
    t = 0.0 if tree_shade is None or not np.isfinite(tree_shade) else tree_shade
    b = min(max(b, 0.0), 1.0)
    t = min(max(t, 0.0), 1.0)
    return float(1.0 - (1.0 - b) * (1.0 - t))


def renormalise(weights: dict[str, float], available: dict[str, bool]) -> dict[str, float]:
    """Drop unavailable components and renormalise the rest to sum to 1.

    Returns an all-zero dict if nothing is available, so callers can detect it.
    """
    keep = {k: w for k, w in weights.items() if available.get(k, False) and w > 0}
    total = sum(keep.values())
    if total <= 0:
        return {k: 0.0 for k in weights}
    return {k: v / total for k, v in keep.items()}


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2, default=_json_default)


def _json_default(o):
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating,)):
        return None if not np.isfinite(o) else float(o)
    if isinstance(o, (np.ndarray,)):
        return o.tolist()
    if isinstance(o, (Path,)):
        return str(o)
    raise TypeError(f"not JSON serialisable: {type(o)}")


def finite_or_none(x):
    """JSON-safe float: NaN/inf become null rather than invalid JSON literals."""
    if x is None:
        return None
    try:
        xf = float(x)
    except (TypeError, ValueError):
        return None
    return xf if np.isfinite(xf) else None
