#!/usr/bin/env python3
"""CLI entry point for Huawei Cloud CodeArts Skill resource provisioning & check.

Examples:
  # 1. Default safe offline precheck (zero cloud calls, zero cost):
  python scripts/huawei_cloud_provision.py

  # 2. Output CodeArts Skill orchestration specification JSON:
  python scripts/huawei_cloud_provision.py --emit-skill-spec

  # 3. Live idempotent OBS + SWR + DCS Redis provisioning & sanitized receipt save:
  python scripts/huawei_cloud_provision.py --execute --confirm-cost \
      --services obs,swr,dcs \
      --save-receipt ../../04-验收证据/cloud-provision-receipt.json

  # 4. Optional: include RDS PostgreSQL in the same run (adds ~4-6 min):
  python scripts/huawei_cloud_provision.py --execute --confirm-cost \
      --services obs,swr,dcs,rds \
      --save-receipt ../../04-验收证据/cloud-provision-receipt.json

  # 5. Standalone Redis RESP2 connectivity probe (run inside same-VPC ECS container):
  python scripts/huawei_cloud_provision.py --verify-redis-host <PRIVATE_IP> --redis-port 6379

  # 6. Delete temporary pay-per-use DCS / RDS instances after console screenshots & verification:
  python scripts/huawei_cloud_provision.py --cleanup --confirm-cost --services dcs,rds
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from heatshield_v1.huawei_cloud import cloud_status_payload  # noqa: E402
from heatshield_v1.huawei_cloud.provisioning import (  # noqa: E402
    cleanup_temporary_instances,
    codearts_skill_manifest,
    dry_run_provisioning_plan,
    execute_provisioning,
    plan_provisioning,
    verify_redis_resp,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="HeatShield Huawei Cloud CodeArts Skill provisioning & connectivity verifier."
    )
    parser.add_argument(
        "--emit-skill-spec",
        action="store_true",
        help="Print the CodeArts Skill specification JSON and exit.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Explicitly run safe offline precheck (default when --execute/--cleanup is omitted).",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Execute live idempotent Huawei Cloud provisioning instead of dry-run.",
    )
    parser.add_argument(
        "--plan",
        action="store_true",
        help="Read-only ONLINE precheck (GET only): real flavor/AZ, HeatShield ECS VPC/subnet, "
             "existing instance, exact create preview and real-time price. Never creates anything.",
    )
    parser.add_argument(
        "--services",
        default="obs,swr,dcs",
        help="Comma-separated services to provision/verify: obs,swr,dcs,rds (default: obs,swr,dcs).",
    )
    parser.add_argument(
        "--probe-only",
        action="store_true",
        help="Strict read-only check without creating missing cloud resources.",
    )
    parser.add_argument(
        "--no-wait",
        action="store_true",
        help="Do not poll DCS/RDS until RUNNING/ACTIVE after creation.",
    )
    parser.add_argument(
        "--cleanup-after",
        action="store_true",
        help="Immediately delete temporary DCS/RDS instances created during this run after verification.",
    )
    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="Delete temporary HeatShield DCS/RDS pay-per-use instances by default name.",
    )
    parser.add_argument(
        "--verify-redis-host",
        default="",
        help="Run standalone RESP2 PING/SET/GET/DEL connectivity probe against a Redis host (reads DCS_PASSWORD from env).",
    )
    parser.add_argument(
        "--redis-port",
        type=int,
        default=6379,
        help="Port for --verify-redis-host (default: 6379).",
    )
    parser.add_argument(
        "--save-receipt",
        default="",
        help="Optional output path to save the sanitized execution/cleanup JSON receipt.",
    )
    parser.add_argument(
        "--confirm-cost",
        action="store_true",
        help="Explicitly confirm live cloud API calls may incur pay-per-use cloud usage.",
    )
    args = parser.parse_args(argv)

    if args.emit_skill_spec:
        print(json.dumps(codearts_skill_manifest(), ensure_ascii=False, indent=2))
        return 0

    if args.verify_redis_host:
        pwd = (os.environ.get("DCS_PASSWORD") or os.environ.get("HEATSHIELD_REDIS_PASSWORD") or "").strip() or None
        res = verify_redis_resp(args.verify_redis_host.strip(), args.redis_port, pwd)
        if args.save_receipt:
            out_path = Path(args.save_receipt).expanduser().resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("verified") else 2

    svc_tuple = tuple(s.strip().lower() for s in args.services.split(",") if s.strip())

    if args.cleanup:
        result = cleanup_temporary_instances(confirm_cost=args.confirm_cost, services=svc_tuple)
        if args.save_receipt:
            out_path = Path(args.save_receipt).expanduser().resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("schema") == "heatshield.huawei_cloud.cleanup.v1" else 2

    if args.plan:
        result = plan_provisioning(services=svc_tuple)
        if args.save_receipt:
            out_path = Path(args.save_receipt).expanduser().resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("status") in ("PLAN_READY", "INSTANCE_ALREADY_PRESENT") else 2

    if args.execute:
        result = execute_provisioning(
            confirm_cost=args.confirm_cost,
            services=svc_tuple,
            create_missing=not args.probe_only,
            wait_ready=not args.no_wait,
            cleanup_after=args.cleanup_after,
        )
        if args.save_receipt:
            out_path = Path(args.save_receipt).expanduser().resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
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
