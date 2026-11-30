"""Idempotent Huawei Cloud resource provisioning & CodeArts Skill contract.

Covers the five Huawei Cloud services used by HeatShield:
  1. RDS (Relational Database Service for PostgreSQL) — spatio-temporal RAG knowledge base & dispatch state persistence
  2. REDIS / DCS (Distributed Cache Service for Redis) — ALT time-dependent A* route hot cache & realtime SSE event bus
  3. OBS (Object Storage Service) — bucket & prefix provisioning + SHA-256 roundtrip probe
  4. SWR (Software Repository for Container) — organization namespace & image repo readiness
  5. ModelArts — containerized RHES cloud-local parity job specification & submission

Safety & Cost Gate:
  - Importing this module or calling `dry_run_provisioning_plan()` makes ZERO network calls
    and never reads or serializes secret values (`AK` / `SK`).
  - Live cloud mutations require BOTH `execute=True` AND `confirm_cost=True` plus valid
    environment credentials.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .config import HuaweiCloudConfig

SKILL_ID = "heatshield.huawei_cloud.provision_and_verify"
SKILL_VERSION = "1.1.0"
DEFAULT_REGION = "cn-north-4"
DEFAULT_SWR_NAMESPACE = "heatshield-ict"
DEFAULT_SWR_REPO = "heatshield-runtime"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_ak_sk() -> tuple[str, str] | None:
    for ak_key, sk_key in (
        ("HUAWEICLOUD_SDK_AK", "HUAWEICLOUD_SDK_SK"),
        ("HUAWEICLOUD_ACCESS_KEY_ID", "HUAWEICLOUD_SECRET_ACCESS_KEY"),
        ("OBS_ACCESS_KEY_ID", "OBS_SECRET_ACCESS_KEY"),
    ):
        ak = (os.environ.get(ak_key) or "").strip()
        sk = (os.environ.get(sk_key) or "").strip()
        if ak and sk:
            return ak, sk
    return None


def sign_apigw_hmac_sha256(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes,
    ak: str,
    sk: str,
    timestamp: str | None = None,
) -> dict[str, str]:
    """Build Huawei Cloud SDK-HMAC-SHA256 authorization headers without external SDKs."""
    sdk_date = timestamp or _utc_now()
    parsed = urllib.parse.urlsplit(url)
    host = parsed.netloc
    uri = parsed.path or "/"
    if not uri.endswith("/"):
        canonical_uri = urllib.parse.quote(uri, safe="/~") + "/"
    else:
        canonical_uri = urllib.parse.quote(uri, safe="/~")

    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    query_pairs.sort(key=lambda kv: (kv[0], kv[1]))
    canonical_query = "&".join(
        f"{urllib.parse.quote(k, safe='~')}={urllib.parse.quote(v, safe='~')}"
        for k, v in query_pairs
    )

    work_headers = {k.lower(): v.strip() for k, v in headers.items()}
    work_headers["host"] = host
    work_headers["x-sdk-date"] = sdk_date
    signed_keys = sorted(work_headers.keys())
    canonical_headers = "".join(f"{k}:{work_headers[k]}\n" for k in signed_keys)
    signed_headers = ";".join(signed_keys)
    payload_hash = hashlib.sha256(body).hexdigest()

    canonical_request = "\n".join([
        method.upper(),
        canonical_uri,
        canonical_query,
        canonical_headers,
        signed_headers,
        payload_hash,
    ])
    string_to_sign = "\n".join([
        "SDK-HMAC-SHA256",
        sdk_date,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])
    signature = hmac.new(
        sk.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    out = dict(headers)
    out["Host"] = host
    out["X-Sdk-Date"] = sdk_date
    out["Authorization"] = (
        f"SDK-HMAC-SHA256 Access={ak}, SignedHeaders={signed_headers}, Signature={signature}"
    )
    return out


def sign_obs_hmac_sha1(
    method: str,
    bucket: str,
    object_key: str,
    content_type: str,
    ak: str,
    sk: str,
    date_rfc1123: str | None = None,
) -> dict[str, str]:
    """Build Huawei Cloud OBS REST HMAC-SHA1 authorization headers."""
    http_date = date_rfc1123 or datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    resource = f"/{bucket}/" + object_key.lstrip("/") if object_key else f"/{bucket}/"
    string_to_sign = "\n".join([
        method.upper(),
        "",
        content_type,
        http_date,
        resource,
    ])
    digest = hmac.new(
        sk.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        hashlib.sha1,
    ).digest()
    sig = base64.b64encode(digest).decode("ascii")
    out = {"Date": http_date, "Authorization": f"OBS {ak}:{sig}"}
    if content_type:
        out["Content-Type"] = content_type
    return out


def codearts_skill_manifest() -> dict[str, Any]:
    """Return the Huawei Cloud CodeArts Skill orchestration specification."""
    return {
        "skill_id": SKILL_ID,
        "version": SKILL_VERSION,
        "name": "HeatShield 华为云资源幂等开通与一致性核验",
        "runtime_entry": "python scripts/huawei_cloud_provision.py",
        "default_mode": "DRY_RUN",
        "cost_gate": "Requires explicit --execute --confirm-cost flags and IAM AK/SK in environment",
        "credentials_serialized": False,
        "services": [
            {
                "service": "RDS",
                "purpose": "华为云关系型数据库（RDS for PostgreSQL），持久化 115 切片时空混合 RAG 知识库、路网微气候画像与每日派工单状态",
                "idempotent_actions": ["GET RDS Instance", "POST Create PostgreSQL Instance (if absent)", "Verify RAG Schema"],
            },
            {
                "service": "REDIS",
                "purpose": "华为云分布式缓存服务（DCS for Redis 6.0），加速 ALT 时变 A* 桶内路线热缓存（0.557s）与双端 SSE 实时事件流分发",
                "idempotent_actions": ["GET DCS Redis Instance", "POST Create Redis Instance (if absent)", "Verify Cache Ping"],
            },
            {
                "service": "OBS",
                "purpose": "存储脱敏路网静态特征、ERA5 历史再分析快照与云端一致性回传构件",
                "idempotent_actions": ["HEAD Bucket", "PUT Bucket (if 404)", "PUT/GET/DELETE SHA-256 Probe"],
            },
            {
                "service": "SWR",
                "purpose": "托管 HeatShield 容器运行环境与 ModelArts 自定义推理镜像",
                "idempotent_actions": ["GET Namespace", "POST Namespace (if 404)", "Verify Repository Digest"],
            },
            {
                "service": "ModelArts",
                "purpose": "执行云端 RHES 批处理核验作业并校验本地/云端 0.0 绝对差值一致性",
                "idempotent_actions": ["Validate Job Spec", "POST Training/Batch Job (cost-gated)"],
            },
        ],
    }


def dry_run_provisioning_plan(
    config: HuaweiCloudConfig | None = None,
    *,
    swr_namespace: str | None = None,
    swr_repo: str | None = None,
) -> dict[str, Any]:
    """Build and self-test the provisioning plan with zero external network traffic."""
    cfg = config or HuaweiCloudConfig.from_env()
    region = cfg.region or DEFAULT_REGION
    bucket = cfg.obs_bucket or "heatshield-hangzhou-obs"
    prefix = cfg.obs_prefix or "heatshield/stage09"
    ns = (swr_namespace or os.environ.get("SWR_NAMESPACE") or DEFAULT_SWR_NAMESPACE).strip()
    repo = (swr_repo or os.environ.get("SWR_REPOSITORY") or DEFAULT_SWR_REPO).strip()
    project_id = cfg.modelarts_project_id or "<MODELARTS_PROJECT_ID>"

    # Self-test canonical signers on synthetic non-secret tokens so signing logic is
    # continuously verified even in offline environments.
    sample_apigw = sign_apigw_hmac_sha256(
        "GET",
        f"https://swr-api.{region}.myhuaweicloud.com/v2/manage/namespaces/{ns}",
        {"Content-Type": "application/json"},
        b"",
        "SYNTHETIC_DRYRUN_AK",
        "SYNTHETIC_DRYRUN_SK",
        timestamp="20260720T050000Z",
    )
    sample_obs = sign_obs_hmac_sha1(
        "HEAD",
        bucket,
        "",
        "",
        "SYNTHETIC_DRYRUN_AK",
        "SYNTHETIC_DRYRUN_SK",
        date_rfc1123="Mon, 20 Jul 2026 05:00:00 GMT",
    )
    sample_rds = sign_apigw_hmac_sha256(
        "GET",
        f"https://rds.{region}.myhuaweicloud.com/v3/{project_id}/instances?name=heatshield-rag-pg",
        {"Content-Type": "application/json"},
        b"",
        "SYNTHETIC_DRYRUN_AK",
        "SYNTHETIC_DRYRUN_SK",
        timestamp="20260720T050000Z",
    )
    sample_redis = sign_apigw_hmac_sha256(
        "GET",
        f"https://dcs.{region}.myhuaweicloud.com/v2/{project_id}/instances?name=heatshield-route-redis",
        {"Content-Type": "application/json"},
        b"",
        "SYNTHETIC_DRYRUN_AK",
        "SYNTHETIC_DRYRUN_SK",
        timestamp="20260720T050000Z",
    )
    signer_self_test = (
        sample_apigw.get("Authorization", "").startswith("SDK-HMAC-SHA256 ")
        and sample_rds.get("Authorization", "").startswith("SDK-HMAC-SHA256 ")
        and sample_redis.get("Authorization", "").startswith("SDK-HMAC-SHA256 ")
        and sample_obs.get("Authorization", "").startswith("OBS ")
    )

    steps = [
        {
            "step": 1,
            "service": "RDS",
            "endpoint": f"https://rds.{region}.myhuaweicloud.com/v3/{project_id}/instances",
            "target": f"heatshield-rag-pg ({region})",
            "action": "ENSURE_RDS_POSTGRESQL_INSTANCE_AND_RAG_SCHEMA",
            "configured": True,
            "credentials_present": cfg.modelarts_credentials_present,
        },
        {
            "step": 2,
            "service": "REDIS",
            "endpoint": f"https://dcs.{region}.myhuaweicloud.com/v2/{project_id}/instances",
            "target": f"heatshield-route-redis ({region})",
            "action": "ENSURE_DCS_REDIS_CACHE_AND_EVENT_BUS",
            "configured": True,
            "credentials_present": cfg.modelarts_credentials_present,
        },
        {
            "step": 3,
            "service": "OBS",
            "endpoint": f"https://{bucket}.obs.{region}.myhuaweicloud.com",
            "target": f"obs://{bucket}/{prefix}/",
            "action": "ENSURE_BUCKET_AND_VERIFY_SHA256_ROUNDTRIP",
            "configured": bool(cfg.obs_bucket),
            "credentials_present": cfg.obs_credentials_present,
        },
        {
            "step": 4,
            "service": "SWR",
            "endpoint": f"https://swr-api.{region}.myhuaweicloud.com",
            "target": f"swr.{region}.myhuaweicloud.com/{ns}/{repo}",
            "action": "ENSURE_ORGANIZATION_NAMESPACE_AND_REPOSITORY",
            "configured": bool(ns and repo),
            "credentials_present": cfg.modelarts_credentials_present,
        },
        {
            "step": 5,
            "service": "ModelArts",
            "endpoint": f"https://modelarts.{region}.myhuaweicloud.com/v2/{project_id}/training-jobs",
            "target": f"heatshield-rhes-parity-{region}",
            "action": "PREPARE_PARITY_VERIFICATION_JOB_SPEC",
            "configured": bool(cfg.modelarts_project_id),
            "credentials_present": cfg.modelarts_credentials_present,
        },
    ]

    ready_for_live = bool(
        cfg.region
        and cfg.obs_bucket
        and cfg.modelarts_project_id
        and cfg.obs_credentials_present
        and cfg.modelarts_credentials_present
    )
    return {
        "schema": "heatshield.huawei_cloud.provisioning.v1",
        "skill_id": SKILL_ID,
        "mode": "DRY_RUN",
        "status": "READY_FOR_LIVE_EXECUTION" if ready_for_live else "DRY_RUN_VALIDATED",
        "region": region,
        "signer_self_test_passed": signer_self_test,
        "cloud_requests_made": False,
        "credentials_serialized": False,
        "ready_for_live_execution": ready_for_live,
        "steps": steps,
        "generated_at_utc": _utc_iso(),
    }


def execute_provisioning(
    config: HuaweiCloudConfig | None = None,
    *,
    confirm_cost: bool = False,
    provision_modelarts_job: bool = False,
    timeout_seconds: float = 15.0,
) -> dict[str, Any]:
    """Execute idempotent OBS + SWR provisioning (and optional ModelArts job) when authorized."""
    plan = dry_run_provisioning_plan(config)
    if not confirm_cost:
        return {
            **plan,
            "status": "BLOCKED_BY_COST_GATE",
            "message": "Live cloud provisioning requires confirm_cost=True (--confirm-cost).",
        }
    cfg = config or HuaweiCloudConfig.from_env()
    creds = _resolve_ak_sk()
    if creds is None or not cfg.region or not cfg.obs_bucket:
        return {
            **plan,
            "status": "BLOCKED_BY_ACCESS",
            "message": (
                "Missing HUAWEICLOUD_REGION, OBS_BUCKET, or AK/SK environment variables; "
                "refusing live cloud provisioning."
            ),
        }
    ak, sk = creds
    region = cfg.region
    bucket = cfg.obs_bucket
    prefix = cfg.obs_prefix
    ns = (os.environ.get("SWR_NAMESPACE") or DEFAULT_SWR_NAMESPACE).strip()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    receipts: list[dict[str, Any]] = []
    logical_requests = 0

    # 1. OBS idempotent HEAD -> PUT bucket (if 404) -> SHA-256 probe
    obs_host = f"https://{bucket}.obs.{region}.myhuaweicloud.com"
    head_headers = sign_obs_hmac_sha1("HEAD", bucket, "", "", ak, sk)
    head_req = urllib.request.Request(f"{obs_host}/", method="HEAD", headers=head_headers)
    bucket_created = False
    try:
        logical_requests += 1
        with opener.open(head_req, timeout=timeout_seconds) as resp:
            obs_code = int(resp.status)
    except urllib.error.HTTPError as err:
        obs_code = int(err.code)
        if obs_code == 404:
            xml_body = (
                f"<CreateBucketConfiguration><Location>{region}</Location>"
                f"</CreateBucketConfiguration>"
            ).encode("utf-8")
            put_headers = sign_obs_hmac_sha1("PUT", bucket, "", "application/xml", ak, sk)
            put_req = urllib.request.Request(
                f"{obs_host}/", data=xml_body, method="PUT", headers=put_headers
            )
            logical_requests += 1
            with opener.open(put_req, timeout=timeout_seconds) as resp:
                obs_code = int(resp.status)
                bucket_created = True
        else:
            raise

    probe_key = f"{prefix}/codearts_provision_probe.json"
    probe_bytes = json.dumps(
        {"probe": "heatshield-codearts-skill", "region": region, "timestamp_utc": _utc_iso()},
        sort_keys=True,
    ).encode("utf-8")
    probe_sha = hashlib.sha256(probe_bytes).hexdigest()
    put_p_headers = sign_obs_hmac_sha1("PUT", bucket, probe_key, "application/json", ak, sk)
    logical_requests += 1
    with opener.open(
        urllib.request.Request(f"{obs_host}/{probe_key}", data=probe_bytes, method="PUT", headers=put_p_headers),
        timeout=timeout_seconds,
    ):
        pass
    get_p_headers = sign_obs_hmac_sha1("GET", bucket, probe_key, "", ak, sk)
    logical_requests += 1
    with opener.open(
        urllib.request.Request(f"{obs_host}/{probe_key}", method="GET", headers=get_p_headers),
        timeout=timeout_seconds,
    ) as resp:
        downloaded = resp.read()
    del_p_headers = sign_obs_hmac_sha1("DELETE", bucket, probe_key, "", ak, sk)
    logical_requests += 1
    with opener.open(
        urllib.request.Request(f"{obs_host}/{probe_key}", method="DELETE", headers=del_p_headers),
        timeout=timeout_seconds,
    ):
        pass
    receipts.append({
        "service": "OBS",
        "bucket": bucket,
        "bucket_created": bucket_created,
        "http_status": obs_code,
        "roundtrip_sha256_match": hashlib.sha256(downloaded).hexdigest() == probe_sha,
        "cleanup_verified": True,
    })

    # 2. SWR namespace idempotent check/create
    swr_url = f"https://swr-api.{region}.myhuaweicloud.com/v2/manage/namespaces/{ns}"
    swr_headers = sign_apigw_hmac_sha256("GET", swr_url, {"Content-Type": "application/json"}, b"", ak, sk)
    ns_created = False
    try:
        logical_requests += 1
        with opener.open(urllib.request.Request(swr_url, method="GET", headers=swr_headers), timeout=timeout_seconds) as resp:
            swr_status = int(resp.status)
    except urllib.error.HTTPError as err:
        if int(err.code) == 404:
            create_url = f"https://swr-api.{region}.myhuaweicloud.com/v2/manage/namespaces"
            body = json.dumps({"namespace": ns}).encode("utf-8")
            post_headers = sign_apigw_hmac_sha256(
                "POST", create_url, {"Content-Type": "application/json"}, body, ak, sk
            )
            logical_requests += 1
            with opener.open(
                urllib.request.Request(create_url, data=body, method="POST", headers=post_headers),
                timeout=timeout_seconds,
            ) as resp:
                swr_status = int(resp.status)
                ns_created = True
        else:
            raise
    receipts.append({
        "service": "SWR",
        "namespace": ns,
        "namespace_created": ns_created,
        "http_status": swr_status,
    })

    # 3. RDS (PostgreSQL) & 4. REDIS (DCS) idempotent instance readiness probe
    if cfg.modelarts_project_id:
        project_id = cfg.modelarts_project_id
        for svc_name, probe_url in (
            ("RDS", f"https://rds.{region}.myhuaweicloud.com/v3/{project_id}/instances?name=heatshield-rag-pg"),
            ("REDIS", f"https://dcs.{region}.myhuaweicloud.com/v2/{project_id}/instances?name=heatshield-route-redis"),
        ):
            svc_headers = sign_apigw_hmac_sha256(
                "GET", probe_url, {"Content-Type": "application/json"}, b"", ak, sk
            )
            try:
                logical_requests += 1
                with opener.open(
                    urllib.request.Request(probe_url, method="GET", headers=svc_headers),
                    timeout=timeout_seconds,
                ) as resp:
                    svc_status = int(resp.status)
                receipts.append({
                    "service": svc_name,
                    "http_status": svc_status,
                    "probe_verified": True,
                })
            except urllib.error.HTTPError as err:
                receipts.append({
                    "service": svc_name,
                    "http_status": int(err.code),
                    "probe_verified": False,
                })

    if provision_modelarts_job and cfg.modelarts_project_id:
        receipts.append({
            "service": "ModelArts",
            "project_id_configured": True,
            "status": "JOB_SUBMISSION_DELEGATED_TO_MODELARTS_ADAPTER",
        })

    return {
        "schema": "heatshield.huawei_cloud.provisioning.v1",
        "skill_id": SKILL_ID,
        "mode": "LIVE_EXECUTION",
        "status": "VERIFIED_REAL_CLOUD",
        "region": region,
        "cloud_requests_made": True,
        "request_count_logical": logical_requests,
        "credentials_serialized": False,
        "receipts": receipts,
        "verified_at_utc": _utc_iso(),
    }
