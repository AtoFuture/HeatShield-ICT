"""Model service: a thin, dependency-light wrapper around the shipped models.

Purpose: give ModelArts / a container a single entry point that answers the
question the pipeline actually asks — "what is the spatial thermal modifier for
these roads right now?" — without importing the whole engine.

The service returns a *relative modifier*, never a temperature and never a risk
level. Callers that need RHES must go through `HeatEngine`, which applies the
weights and the strength scaling.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from .common import CFG, paths


class ThermalModifierService:
    """Loads day/night model bundles and scores feature rows."""

    def __init__(self, models_dir: Path | str | None = None):
        self.dir = Path(models_dir or paths()["models_dir"])
        self.bundles: dict[str, dict] = {}
        for branch in ("day", "night"):
            f = self.dir / f"{branch}_thermal_modifier.joblib"
            if not f.exists():
                continue
            import joblib
            self.bundles[branch] = joblib.load(f)
        meta = self.dir / "model_metadata.json"
        self.metadata = json.loads(meta.read_text(encoding="utf-8")) if meta.exists() else {}

    @property
    def available(self) -> bool:
        return bool(self.bundles)

    def describe(self) -> dict:
        return {
            "available": self.available,
            "branches": {
                b: {
                    "target": v["target"],
                    "target_definition": v["target_definition"],
                    "model_strength": v["model_strength"],
                    "strength_factor": v["strength_factor"],
                    "ensemble": list(v["weights"]),
                    "metrics_spatial_cv": v["metrics_spatial_cv"],
                } for b, v in self.bundles.items()
            },
            "warning": ("Output is an ECOSTRESS land-surface temperature anomaly. "
                        "It is not air temperature, not WBGT and not ground truth."),
        }

    def predict(self, features: pd.DataFrame, branch: str) -> np.ndarray:
        b = self.bundles.get(branch)
        if b is None:
            raise KeyError(f"no trained model for branch '{branch}'")
        missing = [c for c in b["feature_columns"] if c not in features.columns]
        if missing:
            raise ValueError(f"missing feature column(s): {missing[:8]}"
                             f"{' …' if len(missing) > 8 else ''}")
        X = features[b["feature_columns"]].to_numpy(dtype=float)
        out = np.zeros(len(X))
        for name, w in b["weights"].items():
            model = b["models"][name]
            # A clean-room runtime may not permit multiprocessing handles (the
            # Windows teammate package and restricted containers are common
            # examples). The prediction is identical with one worker, while
            # `n_jobs=-1` can fail before the first API request with a raw
            # PermissionError. Keep the package deterministic and portable.
            if hasattr(model, "n_jobs"):
                model.n_jobs = 1
            out += w * model.predict(X)
        return out


def main():
    """CLI smoke test: score the modeling table and report the distribution."""
    svc = ThermalModifierService()
    print(json.dumps(svc.describe(), ensure_ascii=False, indent=2))
    if not svc.available:
        return
    df = pd.read_parquet(paths()["artifacts_dir"] / "modeling_table.parquet")
    for branch in svc.bundles:
        p = svc.predict(df, branch)
        print(f"{branch}: n={len(p)} mean={p.mean():.3f} sd={p.std():.3f} "
              f"p05={np.percentile(p, 5):.3f} p95={np.percentile(p, 95):.3f}")


if __name__ == "__main__":
    main()
