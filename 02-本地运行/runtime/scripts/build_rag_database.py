#!/usr/bin/env python3
"""Build `runtime_data/rag_knowledge.sqlite` for HeatShield Spatio-Temporal Hybrid RAG."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

sys.dont_write_bytecode = True
os.environ.setdefault("HEATSHIELD_PROFILE", "public_baseline_v1")
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from heatshield_v1.rag_engine import SpatialHybridRagEngine, build_rag_sqlite  # noqa: E402


def main() -> int:
    summary = build_rag_sqlite()
    engine = SpatialHybridRagEngine()
    sample = engine.query("午间13:00下沙哪些林荫路适合先巡检？4号大街附近有爱心驿站吗？", top_k=4)
    summary["sample_top_hits"] = [
        {"chunk_id": c["chunk_id"], "title": c["title"], "rrf_score": c["rrf_score"]}
        for c in sample["chunks"]
    ]
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
