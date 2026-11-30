"""Truthful, non-network capability status for the local HeatShield runtime."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from .config import HuaweiCloudConfig
from .modelarts_adapter import ADAPTER_STATUS
from .provisioning import SKILL_ID, SKILL_VERSION, dry_run_provisioning_plan
from .research_evidence import research_validation_payload

ROOT = Path(__file__).resolve().parents[2]
OBS_VERIFICATION_RESULT = ROOT / "evidence" / "09_huawei_cloud" / "obs_verification_result.json"
MODELARTS_DRY_RUN_RESULT = ROOT / "evidence" / "09_huawei_cloud" / "modelarts_dry_run_result.json"
STAGE09_FINAL_FREEZE_REPORT = ROOT / "evidence" / "09_huawei_cloud" / "STAGE09_FINAL_FREEZE_REPORT.md"
MODELARTS_FINAL_RESULT = ROOT / "evidence" / "09_huawei_cloud" / "modelarts_job_50f960bb_result.json"
MODELARTS_PARITY_RESULT = ROOT / "evidence" / "09_huawei_cloud" / "modelarts_job_50f960bb_cloud_local_parity.json"
SWR_IMAGE_RESULT = ROOT / "evidence" / "09_huawei_cloud" / "modelarts_swr_image_result.json"
FROZEN_BASELINE_MANIFEST_SHA256 = (
    "54cc97ff41d75ed28abc0271e143476907701e90ab70c3ba8913b198c9515fb3"
)
_ALLOWED = {
    "VERIFIED", "VERIFIED_REAL_CLOUD", "PARTIAL", "READY_NOT_VERIFIED",
    "READY_FOR_MANUAL_RUNTIME_PREFLIGHT", "NOT_IMPLEMENTED",
    "NOT_YET_VERIFIED", "BLOCKED_BY_ACCESS", "COMPLETED", "PASS",
    "NOT_REQUIRED_FOR_DEMO", "NOT_AVAILABLE",
}


def _cloud_status(configured: bool, credentials_present: bool) -> str:
    if not credentials_present:
        return "BLOCKED_BY_ACCESS"
    if not configured:
        return "PARTIAL"
    # Configuration and credentials are not evidence of a successful cloud call.
    return "READY_NOT_VERIFIED"


def _verified_obs_result(path: Path = OBS_VERIFICATION_RESULT) -> dict | None:
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    checks = (
        result.get("provider") == "Huawei Cloud",
        result.get("service") == "OBS",
        result.get("mode") == "REAL_OBS_UPLOAD_HEAD_DOWNLOAD_DELETE",
        result.get("upload_verified") is True,
        result.get("download_verified") is True,
        result.get("hash_match") is True,
        result.get("cleanup_verified") is True,
        result.get("cloud_requests_made") is True,
        result.get("request_count_logical") == 6,
        result.get("local_sha256") == result.get("downloaded_sha256"),
    )
    return result if all(checks) else None


def _local_parity_precheck(path: Path = MODELARTS_DRY_RUN_RESULT) -> str:
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "NOT_AVAILABLE"
    precheck = result.get("local_parity_precheck")
    if isinstance(precheck, dict) and precheck.get("result") == "PASS":
        return "LOCAL_PARITY_PRECHECK_PASS"
    return "NOT_AVAILABLE"


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _frozen_stage09_execution(obs_result: dict | None) -> dict | None:
    """Validate the immutable local copy of the Stage09 final freeze.

    This is deliberately read-only. Runtime credentials are irrelevant to this
    record: the UI must distinguish historical verified execution from whether
    the current demo process can make a new cloud request.
    """
    if obs_result is None:
        return None
    try:
        report = STAGE09_FINAL_FREEZE_REPORT.read_text(encoding="utf-8")
    except OSError:
        return None
    result = _read_json(MODELARTS_FINAL_RESULT)
    parity = _read_json(MODELARTS_PARITY_RESULT)
    swr = _read_json(SWR_IMAGE_RESULT)
    if not result or not parity or not swr:
        return None
    checks = (
        "STAGE09_FINAL_FREEZE_READY" in report,
        "MODELARTS_REAL_JOB_COMPLETED_PARITY_PASS" in report,
        result.get("status") == "MODELARTS_REAL_JOB_COMPLETED_PARITY_PASS",
        result.get("terminal_status") == "Completed",
        result.get("training_job_id") == "50f960bb-467f-408a-b614-c08239afc1b8",
        result.get("cloud_rhes") == result.get("local_rhes") == 60.4,
        result.get("absolute_difference") == 0.0,
        result.get("exact_match") is True,
        result.get("parity_result") == "PASS",
        parity.get("parity_result") == "PASS",
        parity.get("exact_match") is True,
        swr.get("status") == "VERIFIED_REAL_CLOUD",
        swr.get("push_verified") is True,
        swr.get("digest") == "sha256:815a3d897127a7539c369dc769271f61659d056ddcd4f75df380f359283dd177",
        result.get("credentials_serialized") is False,
    )
    if not all(checks):
        return None
    return {
        "job_id": result["training_job_id"],
        "terminal_status": result["terminal_status"],
        "terminal_observed_at_utc": result.get("terminal_observed_at_utc"),
        "cloud_rhes": result["cloud_rhes"],
        "local_rhes": result["local_rhes"],
        "absolute_difference": result["absolute_difference"],
        "exact_match": result["exact_match"],
        "parity_result": result["parity_result"],
        "swr_status": swr["status"],
        "swr_digest": swr["digest"],
    }


def cloud_status_payload(
    config: HuaweiCloudConfig | None = None,
    obs_result_path: Path = OBS_VERIFICATION_RESULT,
) -> dict:
    """Return safe status fields without contacting Huawei Cloud.

    ``observed_at_utc`` is only the time this local status response was built.
    It is intentionally distinct from ``last_verified_at``, which stays null
    until a real cloud execution is recorded by the verification workflow.
    """
    cfg = config or HuaweiCloudConfig.from_env()
    obs_result = _verified_obs_result(obs_result_path)
    obs_status = (
        "VERIFIED_REAL_CLOUD" if obs_result else _cloud_status(
            configured=bool(cfg.region and cfg.obs_bucket and cfg.obs_prefix),
            credentials_present=cfg.obs_credentials_present,
        )
    )
    frozen_execution = _frozen_stage09_execution(obs_result)
    modelarts_status = (
        "COMPLETED"
        if frozen_execution
        else (
            "READY_FOR_MANUAL_RUNTIME_PREFLIGHT"
            if obs_result and ADAPTER_STATUS == "IMPLEMENTED_LOCAL_ONLY"
            else _cloud_status(
                configured=bool(cfg.region and cfg.modelarts_project_id),
                credentials_present=cfg.modelarts_credentials_present,
            )
        )
    )
    swr_status = (
        "VERIFIED"
        if frozen_execution
        else "NOT_AVAILABLE"
    )
    execution_status = (
        "COMPLETED" if frozen_execution else ("NOT_YET_VERIFIED" if obs_result else (
            "BLOCKED_BY_ACCESS" if not cfg.modelarts_credentials_present
            else "READY_NOT_VERIFIED"))
    )
    parity_status = "PASS" if frozen_execution else "NOT_AVAILABLE"
    assert {obs_status, modelarts_status, swr_status, execution_status,
            parity_status}.issubset(_ALLOWED)
    obs_last_verified_at = obs_result.get("verified_at_utc") if obs_result else None
    region = cfg.region or (obs_result.get("region") if obs_result else None)
    return {
        "provider": "Huawei Cloud",
        "region": region,
        "obs": {
            "status": obs_status,
            "verified": obs_result is not None,
            "bucket_configured": bool(cfg.obs_bucket or (obs_result and obs_result.get("bucket"))),
            "bucket": obs_result.get("bucket") if obs_result else cfg.obs_bucket,
            "prefix": cfg.obs_prefix or (
                "/".join(str(obs_result.get("object_key", "")).split("/")[:2])
                if obs_result else None
            ),
            "object_key": obs_result.get("object_key") if obs_result else None,
            "object_size_bytes": obs_result.get("object_size_bytes") if obs_result else None,
            "hash_match": obs_result.get("hash_match") if obs_result else None,
            "cleanup_verified": obs_result.get("cleanup_verified") if obs_result else None,
            "request_count_logical": obs_result.get("request_count_logical") if obs_result else None,
            "last_verified_at": obs_last_verified_at,
        },
        "swr_custom_image": {
            "status": swr_status,
            "verified": bool(frozen_execution),
            "digest": frozen_execution.get("swr_digest") if frozen_execution else None,
        },
        "modelarts": {
            "status": modelarts_status,
            "verified": bool(frozen_execution),
            "submission_adapter": ADAPTER_STATUS,
            "project_configured": bool(cfg.modelarts_project_id),
            "workspace_configured": bool(cfg.modelarts_workspace_id),
            "training_job_id": frozen_execution.get("job_id") if frozen_execution else None,
            "terminal_status": frozen_execution.get("terminal_status") if frozen_execution else None,
            "last_verified_at": frozen_execution.get("terminal_observed_at_utc") if frozen_execution else None,
        },
        "cloud_execution": {
            "status": execution_status,
            "verified": bool(frozen_execution),
            "training_job_id": frozen_execution.get("job_id") if frozen_execution else None,
            "last_verified_at": frozen_execution.get("terminal_observed_at_utc") if frozen_execution else None,
        },
        "frozen_rhes_parity": {
            "status": parity_status,
            "verified": bool(frozen_execution),
            "local_rhes": frozen_execution.get("local_rhes") if frozen_execution else None,
            "cloud_rhes": frozen_execution.get("cloud_rhes") if frozen_execution else None,
            "absolute_difference": frozen_execution.get("absolute_difference") if frozen_execution else None,
            "exact_match": frozen_execution.get("exact_match") if frozen_execution else False,
        },
        "runtime_cloud_connectivity": {
            "status": "READY_NOT_VERIFIED" if cfg.modelarts_credentials_present else "BLOCKED_BY_ACCESS",
            "verified": False,
            "message": "Current OBS readback and ModelArts inference must complete before runtime integration is verified.",
        },
        "pangu_weather": {
            "status": "NOT_REQUIRED_FOR_DEMO",
            "verified": False,
            "runtime_weather_source": "ERA5-Land",
            "last_verified_at": None,
        },
        "backend_integration": {"status": "LOCAL_RUNTIME"},
        "frontend_integration": {"status": "LOCAL_RUNTIME"},
        "offline_fallback": {
            "status": "VERIFIED",
            "provider": "local Frozen RHES runtime",
            "enabled": True,
        },
        "active_heat_model": "FROZEN RHES",
        "active_heat_model_status": "PRODUCTION BASELINE / CLOUD PARITY VERIFIED" if frozen_execution else "LOCAL FROZEN BASELINE",
        "frozen_baseline_manifest_sha256": FROZEN_BASELINE_MANIFEST_SHA256,
        "c2_status": "EXPERIMENTAL_NOT_PROMOTED",
        "local_parity_precheck": _local_parity_precheck(),
        "local_cloud_parity": parity_status,
        "observed_at_utc": datetime.now(timezone.utc).isoformat(),
        "last_verified_at": frozen_execution.get("terminal_observed_at_utc") if frozen_execution else obs_last_verified_at,
        "cloud_requests_made": False,
        "historical_cloud_requests_made": bool(frozen_execution or obs_result),
        "evidence_scope": "HISTORICAL_STAGE09",
        "research_validation": research_validation_payload(),
        "provisioning_orchestrator": dry_run_provisioning_plan(cfg) | {
            "skill_version": SKILL_VERSION,
            "entry_script": "scripts/huawei_cloud_provision.py",
        },
        "current_bridge": {"implementation": "OBS_READBACK_AND_MODELARTS_FORECAST", "runtime_verified": False,
                           "required": ["authorized_obs_bucket_and_prefix", "approved_online_service_url",
                                        "interactive_authentication", "current_cost_approval", "model_admission"]},
        "credentials_returned": False,
    }
