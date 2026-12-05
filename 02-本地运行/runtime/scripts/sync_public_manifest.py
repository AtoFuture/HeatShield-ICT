#!/usr/bin/env python3
"""Synchronize release_sources.json and release_manifest.json for staged public builds."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_TOKENS = (
    ".joblib", ".pkl", ".pickle", "cnbh", "modifier_predictions",
    "modeling_table", "buildings_heights", "cache/shadow", ".secrets", ".env",
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def clean_macos_noise(root: Path) -> None:
    for item in list(root.rglob(".DS_Store")):
        item.unlink(missing_ok=True)
    for cache_dir in list(root.rglob("__pycache__")):
        if cache_dir.is_dir():
            for child in cache_dir.rglob("*"):
                if child.is_file():
                    child.unlink(missing_ok=True)
            cache_dir.rmdir()


def sync(root: Path) -> dict:
    clean_macos_noise(root)
    sys.path.insert(0, str(root))
    import os
    os.environ.pop("HEATSHIELD_PROFILE", None)
    from heatshield_v1.release_profile import (
        MANIFEST_SCHEMA, PUBLIC_PROFILE, baseline_model_metadata, profile_contract,
    )

    model_meta_path = root / "models/model_metadata.json"
    if model_meta_path.parent.is_dir():
        model_meta_path.write_text(
            json.dumps(baseline_model_metadata(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    sources_path = root / "release_sources.json"
    if sources_path.is_file():
        sources = json.loads(sources_path.read_text(encoding="utf-8"))
    else:
        sources = {"schema": "heatshield.public-release-sources.v1", "profile": PUBLIC_PROFILE}

    all_files = sorted(
        (p for p in root.rglob("*") if p.is_file()),
        key=lambda p: p.relative_to(root).as_posix(),
    )
    source_hashes = {}
    for path in all_files:
        rel = path.relative_to(root).as_posix()
        if rel in {"release_manifest.json", "release_sources.json"} or rel.startswith("state/"):
            continue
        lowered = rel.lower()
        if any(tok in lowered for tok in FORBIDDEN_TOKENS):
            raise ValueError(f"Refusing restricted file in public tree: {rel}")
        if not rel.startswith("runtime_data/public_city/") and rel not in {".dockerignore", "ATTRIBUTION.txt", "Dockerfile", "models/model_metadata.json"}:
            source_hashes[rel] = sha256_file(path)

    sources["created_at_utc"] = datetime.now(timezone.utc).isoformat()
    sources["source_sha256"] = source_hashes
    sources["runtime_contract"] = profile_contract()
    sources_path.write_text(
        json.dumps(sources, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    manifest_rows = []
    for path in sorted((p for p in root.rglob("*") if p.is_file()),
                       key=lambda p: p.relative_to(root).as_posix()):
        rel = path.relative_to(root).as_posix()
        if rel == "release_manifest.json" or rel.startswith("state/"):
            continue
        lowered = rel.lower()
        if any(tok in lowered for tok in FORBIDDEN_TOKENS):
            raise ValueError(f"Refusing restricted file in public manifest: {rel}")
        manifest_rows.append({
            "path": rel,
            "bytes": path.stat().st_size,
            "sha256": sha256_file(path),
        })

    tree_bytes = "".join(
        f"{row['path']}\0{row['bytes']}\0{row['sha256']}\n" for row in manifest_rows
    ).encode("utf-8")
    tree_sha256 = hashlib.sha256(tree_bytes).hexdigest()
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "profile": PUBLIC_PROFILE,
        "tree_sha256": tree_sha256,
        "files": manifest_rows,
    }
    (root / "release_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return {"file_count": len(manifest_rows), "tree_sha256": tree_sha256}


if __name__ == "__main__":
    print(json.dumps(sync(ROOT), ensure_ascii=False))
