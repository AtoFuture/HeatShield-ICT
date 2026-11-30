"""Shared plumbing for the v1.1 competition-demo pass.

v1.1 adds no new data source and no new model family. It re-runs the v1
machinery over narrower feature sets, searches for demo cases instead of
hand-picking them, and precomputes the four artefacts the live demo loads.
Everything it writes goes to its own directories (`artifacts/v1_1`,
`reports/v1_1`, `figures/v1_1`, `demo/`) so a v1.1 run cannot overwrite a v1
artefact or disturb the v0 comparison in `heatshield_v1/v0_impact.py` — the
v0 census walks the *top level* of `reports/` and `figures/`, and a
subdirectory does not enter it.

DEMO MODE is a cache, not a fixture. `demo/routes/*.json` and
`demo/tasks/*.json` are produced by the same sampler and the same solver that a
live request calls; the demo merely reads the answer back instead of recomputing
it, because a judge should not watch a progress bar. `demo_mode: false` in
config.yaml makes every endpoint compute on demand.
"""

from __future__ import annotations

import json
from pathlib import Path

from .common import CFG, PROJECT_ROOT, write_json

V11 = CFG.get("v1_1", {})

# The scientific boundary travels with the numbers. Every v1.1 report and every
# demo payload carries it, because both are things a reviewer reads on their own.
BOUNDARY_EN = (
    "RHES is a relative heat-exposure indicator on a 0-100 scale, built from open "
    "meteorological, remote-sensing and urban-form data. It is not WBGT, not a "
    "medical or occupational safety threshold, and not ground truth."
)
BOUNDARY_ZH = (
    "RHES 是 0–100 的相对热暴露指标，由公开气象、遥感与城市形态数据构建。"
    "它不是 WBGT，不是医学或职业安全阈值，也不是任何形式的实测真值。"
)


def v11_paths(ensure: bool = True) -> dict[str, Path]:
    """Resolve the v1.1 output directories, creating them on demand."""
    keys = ("artifacts_dir", "reports_dir", "figures_dir",
            "demo_routes_dir", "demo_tasks_dir")
    out = {k: (PROJECT_ROOT / V11[k]) for k in keys}
    if ensure:
        for p in out.values():
            p.mkdir(parents=True, exist_ok=True)
    return out


def demo_asset(key: str) -> Path:
    """Absolute path of a configured demo asset (see `v1_1.demo_assets`)."""
    rel = V11["demo_assets"][key]
    return PROJECT_ROOT / rel


def demo_asset_exists(key: str) -> bool:
    return demo_asset(key).is_file()


def read_demo_asset(key: str) -> dict | None:
    p = demo_asset(key)
    if not p.is_file():
        return None
    with open(p, encoding="utf-8") as fh:
        return json.load(fh)


def demo_mode() -> bool:
    """True when precomputed demo payloads may be served (the default)."""
    return bool(V11.get("demo_mode", True))


def write_demo_asset(path: Path, payload: dict) -> None:
    """Write a demo payload with the boundary attached, so it cannot travel alone."""
    payload = dict(payload)
    payload.setdefault("scientific_boundary", BOUNDARY_EN)
    payload.setdefault("scientific_boundary_zh", BOUNDARY_ZH)
    payload.setdefault("generated_by", "heatshield_v1 v1.1")
    write_json(path, payload)
