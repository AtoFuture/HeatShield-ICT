"""ModelArts request builder with a local dry-run and guarded one-shot submit.

Default use is local-only. The Stage09-MA7 command is the only path that may
submit, and it requires explicit execute and cost-confirmation flags.
"""

from __future__ import annotations

import os
import re
import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from .config import HuaweiCloudConfig

ADAPTER_STATUS = "IMPLEMENTED_LOCAL_ONLY"
REAL_SUBMISSION_ADAPTER = "REAL_SUBMISSION_WITH_READONLY_STATUS_POLLING"
API_FAMILY = "ModelArts Training Job Management (New Version): POST /v2/{project_id}/training-jobs"
CREATE_TRAINING_JOB_DOC = "https://support.huaweicloud.com/intl/en-us/api-modelarts/CreateTrainingJob.html"
PERMISSIONS_DOC = "https://support.huaweicloud.com/intl/en-us/api-modelarts/modelarts_03_0364.html"
BOOT_FILE_DEFAULT = "modelarts_rhes_entry.py"
MODELARTS_HOME = os.path.join(os.sep, "home", "ma-user")
MODELARTS_INPUT_DIR = os.path.join(MODELARTS_HOME, "modelarts", "inputs", "parity")
MODELARTS_OUTPUT_DIR = os.path.join(MODELARTS_HOME, "modelarts", "outputs", "parity")
LOCAL_CODE_DIR_DEFAULT = os.path.join(MODELARTS_HOME, "heatshield_code")
WORKING_DIR_DEFAULT = MODELARTS_HOME
RUN_USER_DEFAULT = "1000"
CODE_DIR_LOCAL_SUBDIR = "code"
REQUEST_SCHEMA_VERSION = "stage09_modelarts_training_job_request_dryrun_v1"
DRY_RUN_SCHEMA_VERSION = "stage09_modelarts_submission_dryrun_v1"
JOB_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

STAGE09_REGION = "cn-east-3"
STAGE09_PROJECT_ID = "01a0b9af634a71449e9dcfebe97b1672"
STAGE09_WORKSPACE_ID = "0"
STAGE09_BUCKET = "heatshield-stage09-ryc"
STAGE09_PREFIX = "heatshield/stage09/modelarts/parity-v1"
STAGE09_CODE_DIR_OBS = f"obs://{STAGE09_BUCKET}/{STAGE09_PREFIX}/code/"
STAGE09_BOOT_FILE = f"{STAGE09_CODE_DIR_OBS}{BOOT_FILE_DEFAULT}"
STAGE09_INPUT_OBS_URL = (
    f"obs://{STAGE09_BUCKET}/{STAGE09_PREFIX}/input/modelarts_parity_input.json"
)
STAGE09_OUTPUT_OBS_URL = f"obs://{STAGE09_BUCKET}/{STAGE09_PREFIX}/output/"
STAGE09_LOG_OBS_URL = f"obs://{STAGE09_BUCKET}/{STAGE09_PREFIX}/logs/"
STAGE09_IMAGE_URL = "heatshield/modelarts-rhes:stage09-parity-v1"
STAGE09_SWR_IMAGE_URL = (
    "swr.cn-east-3.myhuaweicloud.com/heatshield/"
    "modelarts-rhes:stage09-parity-v1"
)
STAGE09_IMAGE_DIGEST = (
    "sha256:815a3d897127a7539c369dc769271f61659d056ddcd4f75df380f359283dd177"
)
STAGE09_RESOURCE_FLAVOR = "modelarts.vm.cpu.2u"
STAGE09_JOB_NAME = "heatshield-stage09-rhes-parity-cloud-r3"
STAGE09_HEAT_ENGINE_SHA256 = (
    "10373d534377a5c7eb8bb2ad0c1c04f60a86b968dfeb3370035467ca3ed85e04"
)
STAGE09_GOLDEN_INPUT_SHA256 = (
    "1de154d3a0c7c3ad30e2e14da80287914143da786ba631d13e4373aff2f9c439"
)
STAGE09_PACKAGE_MANIFEST_SHA256 = (
    "c5eb5ea93f1241c8251dd0c5eda04848660fc3edaeea46714f86e7fa6f5a848f"
)

REQUIRED_RUNTIME_CONFIG = (
    "HUAWEICLOUD_REGION",
    "MODELARTS_PROJECT_ID",
    "MODELARTS_CODE_DIR_OBS",
    "MODELARTS_INPUT_OBS_URL",
    "MODELARTS_OUTPUT_OBS_URL",
    "MODELARTS_LOG_OBS_URL",
    "MODELARTS_RESOURCE_SPEC",
    "MODELARTS_ACCELERATOR",
)
OPTIONAL_RUNTIME_CONFIG = (
    "MODELARTS_RESOURCE_POOL",
    "MODELARTS_BOOT_FILE",
    "MODELARTS_JOB_NAME",
    "MODELARTS_TIMEOUT_SECONDS",
    "MODELARTS_ENGINE_ID",
    "MODELARTS_ENGINE_NAME",
    "MODELARTS_ENGINE_VERSION",
    "MODELARTS_IMAGE_URL",
)
FORBIDDEN_ACCELERATOR_TOKENS = (
    "gpu",
    "npu",
    "ascend",
    "cuda",
    "visual",
    "910",
    "310",
    "v100",
    "a100",
    "t4",
)


@dataclass(frozen=True)
class ModelArtsRuntimeConfig:
    region: str | None
    project_id: str | None
    workspace_id: str | None
    credentials_present: bool
    code_dir_obs: str | None
    input_obs_url: str | None
    output_obs_url: str | None
    resource_spec: str | None
    resource_pool: str | None
    accelerator: str | None
    node_count: int | None
    boot_file: str
    job_name: str
    timeout_seconds: int
    engine_id: str | None
    engine_name: str | None
    engine_version: str | None
    image_url: str | None
    log_obs_url: str | None = None
    local_code_dir: str = LOCAL_CODE_DIR_DEFAULT
    working_dir: str = WORKING_DIR_DEFAULT
    run_user: str = RUN_USER_DEFAULT

    @classmethod
    def from_env(
        cls,
        *,
        job_name: str | None = None,
        timeout_seconds: int | None = None,
        stage09_locked: bool = False,
    ) -> "ModelArtsRuntimeConfig":
        cloud = HuaweiCloudConfig.from_env()
        node_count = _int_from_env("MODELARTS_NODE_COUNT", default=1)
        timeout = timeout_seconds
        if timeout is None:
            timeout = _int_from_env("MODELARTS_TIMEOUT_SECONDS", default=900)
        return cls(
            region=cloud.region,
            project_id=cloud.modelarts_project_id,
            workspace_id=STAGE09_WORKSPACE_ID,
            credentials_present=cloud.modelarts_credentials_present,
            code_dir_obs=(
                _blank_to_none(os.environ.get("MODELARTS_CODE_DIR_OBS"))
                or (STAGE09_CODE_DIR_OBS if stage09_locked else None)
            ),
            input_obs_url=(
                _blank_to_none(os.environ.get("MODELARTS_INPUT_OBS_URL"))
                or (STAGE09_INPUT_OBS_URL if stage09_locked else None)
            ),
            output_obs_url=(
                _blank_to_none(os.environ.get("MODELARTS_OUTPUT_OBS_URL"))
                or (STAGE09_OUTPUT_OBS_URL if stage09_locked else None)
            ),
            resource_spec=(
                _blank_to_none(os.environ.get("MODELARTS_RESOURCE_SPEC"))
                or (STAGE09_RESOURCE_FLAVOR if stage09_locked else None)
            ),
            resource_pool=_blank_to_none(os.environ.get("MODELARTS_RESOURCE_POOL")),
            accelerator=(
                _blank_to_none(os.environ.get("MODELARTS_ACCELERATOR"))
                or ("CPU" if stage09_locked else None)
            ),
            node_count=node_count,
            boot_file=(
                _blank_to_none(os.environ.get("MODELARTS_BOOT_FILE"))
                or (STAGE09_BOOT_FILE if stage09_locked else BOOT_FILE_DEFAULT)
            ),
            job_name=(
                job_name
                or _blank_to_none(os.environ.get("MODELARTS_JOB_NAME"))
                or (STAGE09_JOB_NAME if stage09_locked else "heatshield-stage09-rhes-parity-dryrun")
            ),
            timeout_seconds=int(timeout or 900),
            engine_id=_blank_to_none(os.environ.get("MODELARTS_ENGINE_ID")),
            engine_name=_blank_to_none(os.environ.get("MODELARTS_ENGINE_NAME")),
            engine_version=_blank_to_none(os.environ.get("MODELARTS_ENGINE_VERSION")),
            image_url=(
                _blank_to_none(os.environ.get("MODELARTS_IMAGE_URL"))
                or (STAGE09_IMAGE_URL if stage09_locked else None)
            ),
            log_obs_url=(
                _blank_to_none(os.environ.get("MODELARTS_LOG_OBS_URL"))
                or (STAGE09_LOG_OBS_URL if stage09_locked else None)
            ),
            local_code_dir=(
                _blank_to_none(os.environ.get("MODELARTS_LOCAL_CODE_DIR"))
                or LOCAL_CODE_DIR_DEFAULT
            ),
            working_dir=(
                _blank_to_none(os.environ.get("MODELARTS_WORKING_DIR"))
                or WORKING_DIR_DEFAULT
            ),
            run_user=(
                _blank_to_none(os.environ.get("MODELARTS_RUN_USER"))
                or RUN_USER_DEFAULT
            ),
        )


def _blank_to_none(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


def _int_from_env(name: str, default: int) -> int | None:
    value = _blank_to_none(os.environ.get(name))
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        return None


def _obs_path(value: str | None) -> bool:
    return bool(value and value.startswith("obs://") and len(value) > len("obs://"))


def _contains_forbidden_accelerator(value: str | None) -> bool:
    if not value:
        return False
    text = value.lower()
    return any(token in text for token in FORBIDDEN_ACCELERATOR_TOKENS)


def build_training_job_request(config: ModelArtsRuntimeConfig) -> dict[str, Any]:
    boot_file_name = config.boot_file.rstrip("/").rsplit("/", 1)[-1]
    local_boot_dir = f"{config.local_code_dir}/{CODE_DIR_LOCAL_SUBDIR}"
    algorithm: dict[str, Any] = {
        "code_dir": config.code_dir_obs,
        "boot_file": config.boot_file,
        "command": (
            f"python {local_boot_dir}/{boot_file_name} "
            f"--input {MODELARTS_INPUT_DIR}/modelarts_parity_input.json "
            f"--output {MODELARTS_OUTPUT_DIR}/modelarts_result.json"
        ),
        "inputs": [
            {
                "name": "parity_input",
                "remote": {"obs": {"obs_url": config.input_obs_url}},
                "local_dir": MODELARTS_INPUT_DIR,
            }
        ],
        "outputs": [
            {
                "name": "parity_output",
                "local_dir": MODELARTS_OUTPUT_DIR,
                "remote": {"obs": {"obs_url": config.output_obs_url}},
            }
        ],
        "local_code_dir": config.local_code_dir,
        "working_dir": config.working_dir,
        "environments": {
            "HEATSHIELD_MODELARTS_MODE": "FULL_RHES_PARITY_SINGLE_RECORD",
            "HEATSHIELD_NETWORK_POLICY": "NO_EXTERNAL_NETWORK_IN_ENTRYPOINT",
        },
    }
    engine = _engine_payload(config)
    if engine:
        algorithm["engine"] = engine
    resource: dict[str, Any] = {
        "flavor_id": config.resource_spec,
        "node_count": config.node_count,
    }
    if config.resource_pool:
        resource["pool_id"] = config.resource_pool
    request: dict[str, Any] = {
        "kind": "job",
        "metadata": {
            "name": config.job_name,
            "workspace_id": config.workspace_id,
            "description": (
                "HeatShield Stage09 Frozen RHES single-record cloud/local parity "
                "verification, CPU-only."
            ),
            "annotations": {
                "heatshield/stage": "09",
                "heatshield/adapter": REAL_SUBMISSION_ADAPTER,
                "heatshield/runtime": "cpu-single-node-single-record-full-rhes",
            },
        },
        "algorithm": algorithm,
        "spec": {
            "resource": resource,
        },
    }
    if config.log_obs_url:
        request["spec"]["log_export_path"] = {"obs_url": config.log_obs_url}
    return request


def _engine_payload(config: ModelArtsRuntimeConfig) -> dict[str, str]:
    engine: dict[str, str] = {}
    if config.engine_id:
        engine["engine_id"] = config.engine_id
    if config.engine_name:
        engine["engine_name"] = config.engine_name
    if config.engine_version:
        engine["engine_version"] = config.engine_version
    if config.image_url:
        engine["image_url"] = config.image_url
        engine["run_user"] = config.run_user
    return engine


def validate_training_job_request(
    request: dict[str, Any],
    config: ModelArtsRuntimeConfig,
    *,
    expected_region: str | None = None,
    expected_project_id: str | None = None,
    expected_workspace_id: str | None = None,
    final_stage: bool = False,
) -> dict[str, Any]:
    errors: list[str] = []
    missing: list[str] = []
    for name, present in (
        ("HUAWEICLOUD_REGION", bool(config.region)),
        ("MODELARTS_PROJECT_ID", bool(config.project_id)),
        ("MODELARTS_CODE_DIR_OBS", bool(config.code_dir_obs)),
        ("MODELARTS_INPUT_OBS_URL", bool(config.input_obs_url)),
        ("MODELARTS_OUTPUT_OBS_URL", bool(config.output_obs_url)),
        ("MODELARTS_LOG_OBS_URL", bool(config.log_obs_url)) if final_stage
        else ("MODELARTS_LOG_OBS_URL", True),
        ("MODELARTS_RESOURCE_SPEC", bool(config.resource_spec)),
        ("MODELARTS_ACCELERATOR", bool(config.accelerator)),
    ):
        if not present:
            missing.append(name)
    if expected_region and config.region and config.region != expected_region:
        errors.append(
            f"expected region {expected_region}, got configured region {config.region}"
        )
    if expected_project_id and config.project_id and config.project_id != expected_project_id:
        errors.append("configured MODELARTS_PROJECT_ID does not match expected project id")
    payload_workspace_id = (request.get("metadata") or {}).get("workspace_id")
    if expected_workspace_id is not None and payload_workspace_id != expected_workspace_id:
        errors.append("request payload metadata.workspace_id does not match expected workspace id")
    if config.accelerator and config.accelerator.upper() != "CPU":
        errors.append("MODELARTS_ACCELERATOR must be CPU")
    for name, value in (
        ("MODELARTS_RESOURCE_SPEC", config.resource_spec),
        ("MODELARTS_RESOURCE_POOL", config.resource_pool),
        ("MODELARTS_ENGINE_ID", config.engine_id),
        ("MODELARTS_ENGINE_NAME", config.engine_name),
        ("MODELARTS_ENGINE_VERSION", config.engine_version),
        ("MODELARTS_IMAGE_URL", config.image_url),
    ):
        if _contains_forbidden_accelerator(value):
            errors.append(f"{name} appears to select GPU/NPU/Ascend resources")
    if config.node_count != 1:
        errors.append("MODELARTS_NODE_COUNT must be 1")
    if not isinstance(config.timeout_seconds, int) or config.timeout_seconds <= 0:
        errors.append("MODELARTS_TIMEOUT_SECONDS must be a positive integer")
    if not JOB_NAME_PATTERN.match(config.job_name):
        errors.append("MODELARTS_JOB_NAME must be 1-128 letters/digits/underscore/hyphen")
    if config.code_dir_obs and not _obs_path(config.code_dir_obs):
        errors.append("MODELARTS_CODE_DIR_OBS must be an obs:// path")
    if config.input_obs_url and not _obs_path(config.input_obs_url):
        errors.append("MODELARTS_INPUT_OBS_URL must be an obs:// path")
    if config.output_obs_url and not _obs_path(config.output_obs_url):
        errors.append("MODELARTS_OUTPUT_OBS_URL must be an obs:// path")
    if config.log_obs_url and not _obs_path(config.log_obs_url):
        errors.append("MODELARTS_LOG_OBS_URL must be an obs:// path")
    if not config.local_code_dir.startswith("/home/"):
        errors.append("MODELARTS_LOCAL_CODE_DIR must be under /home")
    if config.local_code_dir in (os.path.join(os.sep, "home"), MODELARTS_HOME):
        errors.append(
            "MODELARTS_LOCAL_CODE_DIR cannot be "
            f"{os.path.join(os.sep, 'home')} or {MODELARTS_HOME}"
        )
    if not config.working_dir.startswith("/home/"):
        errors.append("MODELARTS_WORKING_DIR must be under /home")
    if config.image_url and not config.run_user:
        errors.append("MODELARTS_RUN_USER is required when MODELARTS_IMAGE_URL is set")

    algorithm = request.get("algorithm") or {}
    resource = (request.get("spec") or {}).get("resource") or {}
    if request.get("kind") != "job":
        errors.append("kind must be job")
    if not request.get("metadata", {}).get("name"):
        errors.append("metadata.name is required")
    if bool(algorithm.get("code_dir")) != bool(algorithm.get("boot_file")):
        errors.append("algorithm.code_dir and algorithm.boot_file must be supplied together")
    if resource.get("node_count") != 1:
        errors.append("spec.resource.node_count must be 1")
    input_item = (algorithm.get("inputs") or [{}])[0]
    if input_item and "remote" not in input_item:
        errors.append("algorithm.inputs must use the current remote.obs schema")
    if "resource_spec_id" in json.dumps(request, sort_keys=True):
        errors.append("resource_spec_id is not a current ModelArts request field")

    if final_stage:
        _validate_stage09_final_locks(request, config, errors)

    unique_missing = set(missing)
    known_missing = sorted(
        unique_missing.intersection(REQUIRED_RUNTIME_CONFIG),
        key=REQUIRED_RUNTIME_CONFIG.index,
    )
    unexpected_missing = sorted(unique_missing.difference(REQUIRED_RUNTIME_CONFIG))
    errors.extend(
        f"unexpected runtime config key: {name}" for name in unexpected_missing
    )
    return {
        "request_valid": not errors and not known_missing and not unexpected_missing,
        "validation_errors": errors,
        "runtime_required_config": known_missing,
        "unexpected_runtime_config": unexpected_missing,
    }


def _validate_stage09_final_locks(
    request: dict[str, Any],
    config: ModelArtsRuntimeConfig,
    errors: list[str],
) -> None:
    if config.region != STAGE09_REGION:
        errors.append(f"final region must be {STAGE09_REGION}")
    if config.project_id != STAGE09_PROJECT_ID:
        errors.append(f"final project_id must be {STAGE09_PROJECT_ID}")
    if config.workspace_id != STAGE09_WORKSPACE_ID:
        errors.append(f"final workspace_id must be {STAGE09_WORKSPACE_ID}")
    if (request.get("metadata") or {}).get("name") != STAGE09_JOB_NAME:
        errors.append(f"final job name must be {STAGE09_JOB_NAME}")
    if config.resource_spec != STAGE09_RESOURCE_FLAVOR:
        errors.append(f"final flavor must be {STAGE09_RESOURCE_FLAVOR}")
    if config.node_count != 1:
        errors.append("final node_count must be 1")
    if config.resource_pool:
        errors.append("final public-resource request must not specify a resource pool")
    if config.image_url != STAGE09_IMAGE_URL:
        errors.append("final image URL does not match the verified SWR image")
    if config.run_user != RUN_USER_DEFAULT:
        errors.append("final custom-image run_user must be 1000")
    if config.code_dir_obs != STAGE09_CODE_DIR_OBS:
        errors.append("final code_dir does not match the locked OBS prefix")
    if config.input_obs_url != STAGE09_INPUT_OBS_URL:
        errors.append("final input OBS URL does not match the locked golden input")
    if config.output_obs_url != STAGE09_OUTPUT_OBS_URL:
        errors.append("final output OBS URL does not match the locked output root")
    if config.log_obs_url != STAGE09_LOG_OBS_URL:
        errors.append("final log OBS URL does not match the locked log root")
    if config.boot_file != STAGE09_BOOT_FILE:
        errors.append(f"final boot file must be {STAGE09_BOOT_FILE}")
    if not config.boot_file.startswith(STAGE09_CODE_DIR_OBS):
        errors.append("final boot_file must belong to the final code_dir")
    if config.local_code_dir != LOCAL_CODE_DIR_DEFAULT:
        errors.append(f"final local_code_dir must be {LOCAL_CODE_DIR_DEFAULT}")
    if config.working_dir != WORKING_DIR_DEFAULT:
        errors.append(f"final working_dir must be {WORKING_DIR_DEFAULT}")

    expected_command_prefix = (
        f"python {LOCAL_CODE_DIR_DEFAULT}/{CODE_DIR_LOCAL_SUBDIR}/"
        f"{BOOT_FILE_DEFAULT}"
    )
    command = (request.get("algorithm") or {}).get("command") or ""
    if not command.startswith(expected_command_prefix):
        errors.append(
            "final command must run the boot file from the downloaded code subdirectory"
        )

    body_text = json.dumps(request, sort_keys=True)
    if STAGE09_BUCKET not in body_text or STAGE09_PREFIX not in body_text:
        errors.append("all final OBS paths must remain inside the locked bucket/prefix")
    if "resource_spec_id" in body_text:
        errors.append("final request contains forbidden resource_spec_id")
    engine = (request.get("algorithm") or {}).get("engine") or {}
    resource = (request.get("spec") or {}).get("resource") or {}
    if engine.get("image_url") != STAGE09_IMAGE_URL:
        errors.append("algorithm.engine.image_url is not the verified custom image")
    if engine.get("run_user") != RUN_USER_DEFAULT:
        errors.append("algorithm.engine.run_user must be 1000")
    if resource.get("flavor_id") != STAGE09_RESOURCE_FLAVOR:
        errors.append("spec.resource.flavor_id is not the locked CPU flavor")
    if resource.get("node_count") != 1:
        errors.append("spec.resource.node_count must be 1")
    log_export = (request.get("spec") or {}).get("log_export_path") or {}
    if log_export.get("obs_url") != STAGE09_LOG_OBS_URL:
        errors.append("spec.log_export_path.obs_url is not the locked log root")


def build_final_payload_evidence(
    config: ModelArtsRuntimeConfig,
    *,
    expected_project_id: str | None = None,
    expected_workspace_id: str | None = None,
) -> dict[str, Any]:
    request = build_training_job_request(config)
    validation = validate_training_job_request(
        request,
        config,
        expected_region=STAGE09_REGION,
        expected_project_id=expected_project_id or STAGE09_PROJECT_ID,
        expected_workspace_id=expected_workspace_id,
        final_stage=True,
    )
    return {
        "schema_version": "stage09_modelarts_final_create_job_dryrun_v1",
        "status": (
            "DRY_RUN_VALIDATED_NOT_SUBMITTED"
            if validation["request_valid"]
            else "DRY_RUN_REJECTED"
        ),
        "cloud_requests_made": False,
        "post_training_jobs_count": 0,
        "real_training_job_created": False,
        "resources_created": False,
        "endpoint": {
            "method": "POST",
            "api_family": API_FAMILY,
            "uri": "/v2/{project_id}/training-jobs",
            "project_id": config.project_id,
            "region": config.region,
            "workspace_id": config.workspace_id,
        },
        "request_body": request,
        "validation": validation,
        "custom_image": {
            "image_url": STAGE09_SWR_IMAGE_URL,
            "digest": STAGE09_IMAGE_DIGEST,
            "digest_evidence": "evidence/09_huawei_cloud/modelarts_swr_image_result.json",
            "run_user": RUN_USER_DEFAULT,
            "platform": "linux/amd64",
            "accelerator": "CPU",
        },
        "locked_lineage": {
            "package_file_count": 22,
            "package_total_bytes": 42752275,
            "package_execution_manifest_sha256": STAGE09_PACKAGE_MANIFEST_SHA256,
            "heat_engine_sha256": STAGE09_HEAT_ENGINE_SHA256,
            "golden_input_sha256": STAGE09_GOLDEN_INPUT_SHA256,
            "canonical_rhes_expected": 60.4,
            "tolerance": 0.0,
        },
        "polling_plan": {
            "method": "GET",
            "api": "GET /v2/{project_id}/training-jobs/{training_job_id}",
            "scope": "poll only the training_job_id returned by the single create call",
            "terminal_success_statuses": ["Completed"],
            "terminal_failure_statuses": ["Failed", "Terminated", "Abnormal"],
            "output_obs_url": STAGE09_OUTPUT_OBS_URL,
            "log_obs_url": STAGE09_LOG_OBS_URL,
            "cloud_parity_claim": "NOT_AVAILABLE_UNTIL_REAL_JOB_OUTPUT_IS_DOWNLOADED",
        },
        "credential_visibility": {
            "credential_values_serialized": False,
        },
    }


def parse_job_status(payload: dict[str, Any]) -> str | None:
    for key in ("status", "job_status", "phase"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    metadata = payload.get("metadata")
    if isinstance(metadata, dict):
        value = metadata.get("status")
        if isinstance(value, str) and value:
            return value
    return None


def parse_failure(payload: dict[str, Any]) -> dict[str, Any]:
    keys = ("error_code", "error_msg", "message", "failure_reason", "reason")
    found: dict[str, Any] = {}
    _collect_failure_fields(payload, found, keys)
    return {
        "failure_detected": bool(found),
        "fields": found,
    }


def _collect_failure_fields(payload: Any, found: dict[str, Any], keys: tuple[str, ...]) -> None:
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key in keys and isinstance(value, (str, int, float, bool)):
                found[key] = value
            elif isinstance(value, (dict, list)):
                _collect_failure_fields(value, found, keys)
    elif isinstance(payload, list):
        for value in payload:
            _collect_failure_fields(value, found, keys)


def build_dry_run_result(
    config: ModelArtsRuntimeConfig,
    *,
    expected_region: str | None = None,
    expected_project_id: str | None = None,
    expected_workspace_id: str | None = None,
    execute_requested: bool = False,
    confirm_cost: bool = False,
    local_parity_precheck: dict[str, Any] | None = None,
    final_stage: bool = False,
    allow_execute: bool = False,
) -> dict[str, Any]:
    request = build_training_job_request(config)
    validation = validate_training_job_request(
        request,
        config,
        expected_region=expected_region,
        expected_project_id=expected_project_id,
        expected_workspace_id=expected_workspace_id,
        final_stage=final_stage,
    )
    if execute_requested and not confirm_cost:
        mode = "CLOUD_COST_APPROVAL_REQUIRED"
    elif execute_requested and confirm_cost and not allow_execute:
        mode = "REFUSED_LOCAL_ONLY_ADAPTER"
    elif execute_requested and confirm_cost:
        mode = "EXECUTE_ONCE_PENDING"
    else:
        mode = "DRY_RUN_ONLY"
    return {
        "schema_version": DRY_RUN_SCHEMA_VERSION,
        "provider": "Huawei Cloud",
        "service": "ModelArts",
        "adapter_status": ADAPTER_STATUS,
        "submission_adapter": ADAPTER_STATUS,
        "api_family": API_FAMILY,
        "api_docs": [CREATE_TRAINING_JOB_DOC, PERMISSIONS_DOC],
        "mode": mode,
        "cloud_requests_made": False,
        "post_training_jobs_count": 0,
        "real_training_job_created": False,
        "resources_created": False,
        "real_submission_enabled": False,
        "request_valid": validation["request_valid"],
        "validation_errors": validation["validation_errors"],
        "runtime_required_config": validation["runtime_required_config"],
        "unexpected_runtime_config": validation["unexpected_runtime_config"],
        "credential_visibility": {
            "modelarts_credentials_present": config.credentials_present,
            "credential_values_serialized": False,
        },
        "gates": {
            "execute_gate": {
            "execute_requested": execute_requested,
            "required_for_real_submission": True,
                "real_submission_still_disabled": (
                    not allow_execute or not execute_requested
                ),
                "single_post_maximum": 1,
            },
            "cost_gate": {
                "confirm_cost": confirm_cost,
                "required_when_execute_requested": True,
                "passed": (not execute_requested) or confirm_cost,
            },
            "expected_region_gate": {
                "expected_region": expected_region,
                "configured_region": config.region,
                "passed": (not expected_region) or config.region == expected_region,
            },
            "expected_project_gate": {
                "expected_project_configured": bool(expected_project_id),
                "passed": (not expected_project_id) or config.project_id == expected_project_id,
            },
            "expected_workspace_gate": {
                "expected_workspace_id": expected_workspace_id,
                "payload_workspace_id": (request.get("metadata") or {}).get("workspace_id"),
                "passed": (
                    expected_workspace_id is None
                    or (request.get("metadata") or {}).get("workspace_id") == expected_workspace_id
                ),
            },
            "cpu_only_guard": {
                "accelerator": config.accelerator,
                "passed": bool(config.accelerator and config.accelerator.upper() == "CPU"),
            },
            "single_node_guard": {
                "node_count": config.node_count,
                "passed": config.node_count == 1,
            },
        },
        "timeout_seconds": config.timeout_seconds,
        "polling_strategy": {
            "implemented_parser": "parse_job_status",
            "planned_status_request": "GET /v2/{project_id}/training-jobs/{job_id}",
            "terminal_success_statuses": ["Completed"],
            "terminal_failure_statuses": ["Failed", "Terminated", "Abnormal"],
            "timeout_seconds": config.timeout_seconds,
            "cloud_requests_made_in_dry_run": False,
        },
        "failure_parsing_strategy": {
            "implemented_parser": "parse_failure",
            "fields": ["error_code", "error_msg", "message", "failure_reason", "reason"],
        },
        "cleanup_reporting_strategy": (
            "No ModelArts resource is created in dry-run. Real submission evidence "
            "records the immutable job id and terminal status; status polling is "
            "read-only, never retries create, and never deletes the job."
        ),
        "request_payload": request,
        "local_parity_precheck": local_parity_precheck,
        "final_stage": final_stage,
    }


def submit_training_job_once(
    config: ModelArtsRuntimeConfig,
    request_body: dict[str, Any],
    *,
    timeout_seconds: int = 60,
) -> dict[str, Any]:
    """Submit exactly one signed POST after the caller has passed all gates.

    Imports and the network operation are deliberately inside this function so
    every default and dry-run path remains SDK-free and network-free.
    """
    if not config.credentials_present:
        return {
            "status": "FAILED",
            "cloud_requests_made": False,
            "failure_type": "CredentialPresenceFailure",
            "failure_message": "ModelArts credentials are not present",
        }
    if not config.project_id or not config.region:
        return {
            "status": "FAILED",
            "cloud_requests_made": False,
            "failure_type": "RuntimeConfigFailure",
            "failure_message": "region and project_id are required",
        }

    if not os.environ.get("HUAWEICLOUD_SDK_AK") or not os.environ.get("HUAWEICLOUD_SDK_SK"):
        return {
            "status": "FAILED",
            "cloud_requests_made": False,
            "post_count": 0,
            "post_training_jobs_count": 0,
            "failure_type": "CredentialPresenceFailure",
            "failure_message": "HUAWEICLOUD_SDK_AK and HUAWEICLOUD_SDK_SK are required",
        }

    try:
        signed, body = _build_signed_modelarts_request(config, request_body)
    except ImportError as error:
        return {
            "status": "FAILED",
            "cloud_requests_made": False,
            "post_count": 0,
            "post_training_jobs_count": 0,
            "failure_type": "HuaweiCloudSDKUnavailable",
            "failure_message": str(error),
        }
    except Exception as error:
        return {
            "status": "FAILED",
            "cloud_requests_made": False,
            "post_count": 0,
            "post_training_jobs_count": 0,
            "real_training_job_created": False,
            "resources_created": False,
            "failure_type": "SigningError",
            "failure_message": _safe_secret_free_error_message(error),
        }
    request = urllib.request.Request(
        signed.url,
        data=body,
        headers=dict(signed.header_params),
        method="POST",
    )

    # There is intentionally one urlopen call and no retry branch.
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            response_body = response.read()
            status_code = response.status
    except urllib.error.HTTPError as error:
        response_body = error.read()
        failure_payload = _safe_json_object(response_body)
        return {
            "status": "FAILED",
            "cloud_requests_made": True,
            "post_count": 1,
            "http_status": error.code,
            "failure_type": "HTTPError",
            "post_training_jobs_count": 1,
            "real_training_job_created": False,
            "resources_created": False,
            "failure": parse_failure(failure_payload),
        }
    except (OSError, urllib.error.URLError) as error:
        return {
            "status": "FAILED",
            "cloud_requests_made": True,
            "post_count": 1,
            "post_training_jobs_count": 1,
            "real_training_job_created": False,
            "resources_created": False,
            "failure_type": type(error).__name__,
            "failure_message": str(error),
        }

    response_payload = _safe_json_object(response_body)
    metadata = response_payload.get("metadata") or {}
    training_job_id = metadata.get("id") or response_payload.get("training_job_id")
    return {
        "status": "CREATED" if status_code in (200, 201, 202) and training_job_id else "FAILED",
        "cloud_requests_made": True,
        "post_count": 1,
        "post_training_jobs_count": 1,
        "http_status": status_code,
        "training_job_id": training_job_id,
        "real_training_job_created": status_code in (200, 201, 202) and bool(training_job_id),
        "resources_created": status_code in (200, 201, 202) and bool(training_job_id),
        "job_name": metadata.get("name"),
        "workspace_id": metadata.get("workspace_id"),
        "response_status": (response_payload.get("status") or {}).get("phase"),
        "failure": parse_failure(response_payload),
    }


def _build_signed_modelarts_request(
    config: ModelArtsRuntimeConfig,
    request_body: dict[str, Any],
) -> tuple[Any, bytes]:
    """Build and sign the one-shot POST without performing transport."""
    from huaweicloudsdkcore.auth.credentials import BasicCredentials
    from huaweicloudsdkcore.sdk_request import SdkRequest

    ak = os.environ.get("HUAWEICLOUD_SDK_AK")
    sk = os.environ.get("HUAWEICLOUD_SDK_SK")
    security_token = os.environ.get("HUAWEICLOUD_SDK_SECURITY_TOKEN")
    host = f"modelarts.{config.region}.myhuaweicloud.com"
    uri = f"/v2/{config.project_id}/training-jobs"
    body = json.dumps(request_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    credentials = BasicCredentials(ak, sk, config.project_id)
    if security_token:
        credentials.with_security_token(security_token)
    unsigned = SdkRequest(
        method="POST",
        schema="https",
        host=host,
        resource_path=uri,
        uri=uri,
        query_params=[],
        header_params={"Content-Type": "application/json"},
        body=body,
    )
    return credentials.sign_request(unsigned), body


def _safe_secret_free_error_message(error: Exception) -> str:
    message = str(error)
    for value in (
        os.environ.get("HUAWEICLOUD_SDK_AK"),
        os.environ.get("HUAWEICLOUD_SDK_SK"),
        os.environ.get("HUAWEICLOUD_SDK_SECURITY_TOKEN"),
    ):
        if value:
            message = message.replace(value, "[REDACTED]")
    return message


def _safe_json_object(raw: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}
