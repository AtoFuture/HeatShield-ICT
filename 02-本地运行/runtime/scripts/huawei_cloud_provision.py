#!/usr/bin/env python3
"""CLI entry point for Huawei Cloud CodeArts Skill resource provisioning & check.

Examples:
  # Default safe offline precheck (zero cloud calls, zero cost):
  python scripts/huawei_cloud_provision.py

  # Output CodeArts Skill orchestration specification JSON:
  python scripts/huawei_cloud_provision.py --emit-skill-spec

  # Live idempotent OBS + SWR provisioning (requires IAM AK/SK in env):
  python scripts/huawei_cloud_provision.py --execute --confirm-cost
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from heatshield_v1.huawei_cloud import cloud_status_payload  # noqa: E402
from heatshield_v1.huawei_cloud.provisioning import (  # noqa: E402
    codearts_skill_manifest,
    dry_run_provisioning_plan,
    execute_provisioning,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="HeatShield Huawei Cloud CodeArts Skill provisioning & parity verifier."
    )
    parser.add_argument(
        "--emit-skill-spec",
        action="store_true",
        help="Print the CodeArts Skill specification JSON and exit.",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Execute live idempotent OBS + SWR provisioning instead of dry-run.",
    )
    parser.add_argument(
        "--confirm-cost",
        action="store_true",
        help="Explicitly confirm live cloud API calls may incur cloud usage.",
    )
    args = parser.parse_args(argv)

    if args.emit_skill_spec:
        print(json.dumps(codearts_skill_manifest(), ensure_ascii=False, indent=2))
        return 0

    if args.execute:
        result = execute_provisioning(confirm_cost=args.confirm_cost)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("status") == "VERIFIED_REAL_CLOUD" else 2

    plan = dry_run_provisioning_plan()
    status = cloud_status_payload()
    output = {
        "provisioning_plan": plan,
        "local_cloud_evidence_summary": {
            "obs_status": status.get("obs", {}).get("status"),
            "swr_status": status.get("swr_custom_image", {}).get("status"),
            "modelarts_status": status.get("modelarts", {}).get("status"),
            "frozen_rhes_parity": status.get("frozen_rhes_parity", {}),
        },
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0 if plan.get("signer_self_test_passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
