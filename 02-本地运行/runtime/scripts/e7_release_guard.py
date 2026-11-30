#!/usr/bin/env python3
"""Verify only an already staged public release; never builds or uploads."""
from pathlib import Path
import argparse
import json
import sys

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main() -> int:
    from heatshield_v1.release_profile import validate_public_manifest, validate_public_data
    parser = argparse.ArgumentParser()
    parser.add_argument("--strict-tree", action="store_true")
    args = parser.parse_args()
    try:
        manifest = validate_public_manifest(ROOT, strict_tree=args.strict_tree)
        contract = validate_public_data(ROOT)
    except (OSError, ValueError) as exc:
        print(json.dumps({"passed": False, "reason": str(exc)}))
        return 1
    print(json.dumps({"passed": True, "profile": contract["profile"],
                      "tree_sha256": manifest["tree_sha256"],
                      "file_count": len(manifest["files"]), "no_cloud_operations": True}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
