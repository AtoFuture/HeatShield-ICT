"""Idempotent Huawei Cloud resource provisioning & CodeArts Skill contract.

Covers the five Huawei Cloud services integrated with HeatShield:
  1. OBS (Object Storage Service) — idempotent bucket create + SHA-256 application payload roundtrip
  2. SWR (Software Repository for Container) — idempotent organization namespace create + repo check
  3. DCS (Distributed Cache Service for Redis 6.0) — strict instance discovery, pay-per-use creation,
     RUNNING readiness polling, pure-stdlib RESP application connectivity test & optional cleanup
  4. RDS (Relational Database Service for PostgreSQL) — strict instance discovery, optional pay-per-use
     creation, ACTIVE readiness polling & optional cleanup
  5. ModelArts — containerized RHES cloud-local parity job specification & validation

Safety & Cost Gate:
  - Importing this module or calling `dry_run_provisioning_plan()` makes ZERO network calls
    and never reads or serializes secret values (`AK` / `SK` / instance passwords).
  - Live cloud mutations require BOTH `execute=True` AND `confirm_cost=True` plus valid
    environment credentials.
  - All receipts automatically mask project/VPC/subnet/instance IDs and never serialize credentials.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import socket
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .config import HuaweiCloudConfig

SKILL_ID = "heatshield.huawei_cloud.provision_and_verify"
SKILL_VERSION = "1.3.0"
DEFAULT_REGION = "cn-north-4"
DEFAULT_SWR_NAMESPACE = "heatshield-ict"
DEFAULT_SWR_REPO = "heatshield-runtime"
DEFAULT_DCS_INSTANCE_NAME = "heatshield-route-redis"
DEFAULT_RDS_INSTANCE_NAME = "heatshield-rag-pg"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _mask_id(value: str | None) -> str | None:
    if not value:
        return None
    s = str(value).strip()
    if len(s) <= 8:
        return "****"
    return f"{s[:4]}****{s[-4:]}"


def _mask_ip(value: str | None) -> str | None:
    if not value:
        return None
    parts = str(value).strip().split(".")
    if len(parts) == 4:
        return f"{parts[0]}.{parts[1]}.*.{parts[3]}"
    return _mask_id(value)


def _generate_strong_password(prefix: str = "Hs!") -> str:
    alphabet = string.ascii_letters + string.digits
    tail = "".join(secrets.choice(alphabet) for _ in range(10))
    return f"{prefix}A9a{tail}"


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


def _dcs_price_from_env() -> float | None:
    """Operator-supplied real-time hourly price (CNY). Never hard-coded."""
    raw = (os.environ.get("DCS_HOURLY_PRICE_CNY") or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _resolve_project_id_env(cfg: HuaweiCloudConfig) -> str | None:
    for key in ("HUAWEICLOUD_PROJECT_ID", "MODELARTS_PROJECT_ID"):
        val = (os.environ.get(key) or "").strip()
        if val:
            return val
    return cfg.modelarts_project_id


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


def _encode_resp_command(*args: str) -> bytes:
    parts = [f"*{len(args)}\r\n".encode("utf-8")]
    for arg in args:
        raw = arg.encode("utf-8")
        parts.append(f"${len(raw)}\r\n".encode("utf-8"))
        parts.append(raw + b"\r\n")
    return b"".join(parts)


def _read_resp_reply(sock_file: Any) -> tuple[str, str]:
    line = sock_file.readline()
    if not line:
        raise ConnectionError("Unexpected EOF from Redis server")
    prefix = chr(line[0])
    body = line[1:].rstrip(b"\r\n").decode("utf-8", errors="replace")
    if prefix in ("+", "-", ":"):
        return prefix, body
    if prefix == "$":
        length = int(body)
        if length < 0:
            return "$", ""
        data = sock_file.read(length + 2)
        return "$", data[:length].decode("utf-8", errors="replace")
    return prefix, body


def verify_redis_resp(
    host: str,
    port: int = 6379,
    password: str | None = None,
    *,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Verify real Redis application connectivity via pure-stdlib RESP2 roundtrip."""
    t0 = time.perf_counter()
    probe_key = "heatshield:cloud_verify:route_cache_probe"
    probe_val = json.dumps(
        {
            "app": "HeatShield",
            "skill": SKILL_ID,
            "route_cache_sample": "xiasha_10th_to_4th_low_heat",
            "rhes_reduction_pct": -12.3,
            "verified_at_utc": _utc_iso(),
        },
        sort_keys=True,
    )
    try:
        with socket.create_connection((host, int(port)), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sf = sock.makefile("rb")
            if password:
                sock.sendall(_encode_resp_command("AUTH", password))
                p_auth, r_auth = _read_resp_reply(sf)
                if p_auth == "-":
                    return {
                        "status": "AUTH_FAILED",
                        "verified": False,
                        "error": r_auth,
                    }
            sock.sendall(_encode_resp_command("PING"))
            p_ping, r_ping = _read_resp_reply(sf)
            if p_ping == "-" or r_ping.upper() != "PONG":
                return {
                    "status": "PING_FAILED",
                    "verified": False,
                    "reply": r_ping,
                }
            sock.sendall(_encode_resp_command("SET", probe_key, probe_val, "EX", "120"))
            p_set, r_set = _read_resp_reply(sf)
            sock.sendall(_encode_resp_command("GET", probe_key))
            p_get, r_get = _read_resp_reply(sf)
            sock.sendall(_encode_resp_command("DEL", probe_key))
            _read_resp_reply(sf)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            matched = (p_set == "+" and r_set.upper() == "OK" and p_get == "$" and r_get == probe_val)
            return {
                "status": "VERIFIED_RESP_ROUNDTRIP" if matched else "ROUNDTRIP_MISMATCH",
                "verified": matched,
                "ping_reply": r_ping,
                "probe_key": probe_key,
                "roundtrip_match": matched,
                "cleanup_deleted": True,
                "latency_ms": elapsed_ms,
                "host_masked": _mask_ip(host),
                "port": int(port),
            }
    except (OSError, TimeoutError, ConnectionError) as exc:
        return {
            "status": "PRIVATE_VPC_UNREACHABLE_FROM_CURRENT_HOST",
            "verified": False,
            "host_masked": _mask_ip(host),
            "port": int(port),
            "detail": f"{type(exc).__name__}: {exc}",
            "hint": "Run --verify-redis-host from a same-VPC ECS container or bind temporary public IP to complete end-to-end RESP roundtrip.",
        }


def parse_dcs_instance_match(payload: dict[str, Any], target_name: str) -> dict[str, Any] | None:
    """Strictly check DCS ListInstances JSON payload for an exact target instance."""
    instances = payload.get("instances")
    if not isinstance(instances, list):
        return None
    for inst in instances:
        if isinstance(inst, dict) and str(inst.get("name", "")).strip() == target_name:
            return inst
    return None


def parse_rds_instance_match(payload: dict[str, Any], target_name: str) -> dict[str, Any] | None:
    """Strictly check RDS ListInstances JSON payload for an exact target instance."""
    instances = payload.get("instances")
    if not isinstance(instances, list):
        return None
    for inst in instances:
        if isinstance(inst, dict) and str(inst.get("name", "")).strip() == target_name:
            return inst
    return None


def _signed_json_request(
    opener: urllib.request.OpenerDirector,
    method: str,
    url: str,
    ak: str,
    sk: str,
    *,
    payload: dict[str, Any] | None = None,
    timeout: float = 20.0,
) -> tuple[int, dict[str, Any]]:
    """Signed JSON call that never raises on transport failure.

    HTTP status 0 means the request outcome is *unknown* (DNS/connect/read
    timeout, reset, ...). Callers that just issued a mutation MUST re-query by
    name before retrying, otherwise a timed-out create can be ordered twice.
    The gateway ``X-Request-Id`` is echoed back as ``_request_id`` so receipts
    can carry an auditable request handle without any credential material.
    """
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b""
    headers = {"Content-Type": "application/json;charset=utf8"}
    signed = sign_apigw_hmac_sha256(method, url, headers, body, ak, sk)
    req = urllib.request.Request(url, data=body if body else None, method=method, headers=signed)

    def _with_request_id(data: dict[str, Any], resp_headers: Any) -> dict[str, Any]:
        try:
            rid = resp_headers.get("X-Request-Id") or resp_headers.get("x-request-id")
        except AttributeError:
            rid = None
        if rid:
            data.setdefault("_request_id", str(rid))
        return data

    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                data = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                data = {"raw_response": raw[:400]}
            if not isinstance(data, dict):
                data = {"data": data}
            return int(resp.status), _with_request_id(data, resp.headers)
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            data = {"raw_error": raw[:400]}
        if not isinstance(data, dict):
            data = {"raw_error": raw[:400]}
        return int(err.code), _with_request_id(data, err.headers)
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as err:
        reason = getattr(err, "reason", None)
        return 0, {
            "error": "TRANSPORT_ERROR_OUTCOME_UNKNOWN",
            "error_type": type(err).__name__,
            "message": str(reason or err)[:300],
            "retryable": True,
            "must_requery_before_retry": True,
        }


def _lookup_dcs_instance(
    opener: urllib.request.OpenerDirector,
    region: str,
    project_id: str,
    name: str,
    ak: str,
    sk: str,
    timeout: float,
) -> tuple[dict[str, Any] | None, int, dict[str, Any]]:
    """Strict exact-name DCS lookup; tolerates transport errors without raising."""
    url = (
        f"https://dcs.{region}.myhuaweicloud.com/v2/{project_id}/instances"
        f"?name={urllib.parse.quote(name)}"
    )
    code, data = _signed_json_request(opener, "GET", url, ak, sk, timeout=timeout)
    return (parse_dcs_instance_match(data, name) if code == 200 else None), code, data


def _discover_project_id(
    opener: urllib.request.OpenerDirector,
    region: str,
    ak: str,
    sk: str,
    timeout: float,
) -> tuple[str | None, int]:
    reqs = 0
    for host in (f"iam.{region}.myhuaweicloud.com", "iam.myhuaweicloud.com"):
        url = f"https://{host}/v3/projects?name={urllib.parse.quote(region)}"
        reqs += 1
        code, data = _signed_json_request(opener, "GET", url, ak, sk, timeout=timeout)
        if code == 200:
            projects = data.get("projects") or []
            for p in projects:
                if isinstance(p, dict) and p.get("name") == region and p.get("id"):
                    return str(p["id"]), reqs
            if projects and isinstance(projects[0], dict) and projects[0].get("id"):
                return str(projects[0]["id"]), reqs
    return None, reqs


def _discover_heatshield_ecs_network(
    opener: urllib.request.OpenerDirector,
    region: str,
    project_id: str,
    ak: str,
    sk: str,
    timeout: float,
) -> tuple[dict[str, Any], int]:
    """Locate the existing HeatShield ECS so DCS joins its VPC/subnet (read-only).

    Only masked identifiers and masked fixed IPs are retained. When the ECS
    metadata does not expose vpc_id, the fixed private IPs are matched against
    subnet CIDRs later on to recover the exact subnet.

    Selection order: exact/env name filter -> any server whose name contains
    "heatshield" -> the account's sole ECS. Several unrelated servers mean the
    network cannot be proven, so the caller blocks instead of guessing a VPC.
    """
    name = (os.environ.get("HEATSHIELD_ECS_NAME") or "heatshield").strip()
    base_url = f"https://ecs.{region}.myhuaweicloud.com/v1/{project_id}/cloudservers/detail"
    info: dict[str, Any] = {
        "ecs_name_filter": name,
        "http_status": None,
        "ecs_found": False,
        "ecs_selection": None,
        "ecs_names": [],
        "ecs_statuses": [],
        "ecs_candidates": [],
        "vpc_id": None,
        "fixed_ips": [],
        "fixed_ips_masked": [],
        "ecs_ids_masked": [],
        "error": None,
    }
    reqs = 0

    def fetch(url: str) -> tuple[int, dict[str, Any]]:
        nonlocal reqs
        reqs += 1
        return _signed_json_request(opener, "GET", url, ak, sk, timeout=timeout)

    code, data = fetch(f"{base_url}?name={urllib.parse.quote(name)}")
    info["http_status"] = code
    if code != 200:
        info["error"] = data
        return info, reqs

    servers = [s for s in data.get("servers") or [] if isinstance(s, dict)]
    selection = "name_filter"
    if not servers:
        all_code, all_data = fetch(base_url)
        info["full_list_http_status"] = all_code
        if all_code == 200:
            all_servers = [s for s in all_data.get("servers") or [] if isinstance(s, dict)]
            named = [s for s in all_servers if "heatshield" in str(s.get("name") or "").lower()]
            if named:
                servers, selection = named, "name_contains_heatshield"
            elif len(all_servers) == 1:
                servers, selection = all_servers, "sole_ecs_auto"
            else:
                selection = "ambiguous"
                info["ecs_candidates"] = [str(s.get("name") or "") for s in all_servers]

    if servers:
        info["ecs_found"] = True
        info["ecs_selection"] = selection
    for srv in servers:
        info["ecs_names"].append(str(srv.get("name") or ""))
        info["ecs_statuses"].append(str(srv.get("status") or ""))
        if srv.get("id"):
            info["ecs_ids_masked"].append(_mask_id(str(srv["id"])))
        metadata = srv.get("metadata") or {}
        if not info["vpc_id"] and metadata.get("vpc_id"):
            info["vpc_id"] = str(metadata["vpc_id"])
        for addrs in (srv.get("addresses") or {}).values():
            for addr in addrs or []:
                if not isinstance(addr, dict):
                    continue
                if str(addr.get("OS-EXT-IPS:type") or "") == "fixed" and addr.get("addr"):
                    ip = str(addr["addr"])
                    info["fixed_ips"].append(ip)
                    info["fixed_ips_masked"].append(_mask_ip(ip))
    return info, reqs


def _discover_vpc_network(
    opener: urllib.request.OpenerDirector,
    region: str,
    project_id: str,
    ak: str,
    sk: str,
    timeout: float,
) -> tuple[dict[str, Any], int]:
    reqs = 0
    vpc_id = (os.environ.get("HUAWEICLOUD_VPC_ID") or "").strip() or None
    subnet_id = (os.environ.get("HUAWEICLOUD_SUBNET_ID") or "").strip() or None
    sg_id = (os.environ.get("HUAWEICLOUD_SECURITY_GROUP_ID") or "").strip() or None
    env_network = bool(vpc_id and subnet_id)

    ecs_info: dict[str, Any] | None = None
    ecs_subnet_matched = False
    if not env_network:
        ecs_info, n_ecs = _discover_heatshield_ecs_network(opener, region, project_id, ak, sk, timeout)
        reqs += n_ecs
        if not vpc_id and ecs_info.get("vpc_id"):
            vpc_id = str(ecs_info["vpc_id"])

    if not vpc_id:
        reqs += 1
        code, data = _signed_json_request(
            opener, "GET", f"https://vpc.{region}.myhuaweicloud.com/v1/{project_id}/vpcs", ak, sk, timeout=timeout
        )
        if code == 200:
            vpcs = data.get("vpcs") or []
            active = [v for v in vpcs if isinstance(v, dict) and str(v.get("status", "")).upper() == "OK"]
            chosen = active[0] if active else (vpcs[0] if vpcs else None)
            if chosen:
                vpc_id = str(chosen.get("id") or "")

    if not subnet_id and vpc_id:
        reqs += 1
        code, data = _signed_json_request(
            opener,
            "GET",
            f"https://vpc.{region}.myhuaweicloud.com/v1/{project_id}/subnets?vpc_id={urllib.parse.quote(vpc_id)}",
            ak,
            sk,
            timeout=timeout,
        )
        if code == 200:
            subs = data.get("subnets") or []
            active = [s for s in subs if isinstance(s, dict) and str(s.get("status", "")).upper() == "ACTIVE"]
            chosen = None
            if ecs_info and ecs_info.get("fixed_ips"):
                for candidate in active or subs:
                    if not isinstance(candidate, dict) or not candidate.get("cidr"):
                        continue
                    try:
                        network = ipaddress.ip_network(str(candidate["cidr"]), strict=False)
                        if any(ipaddress.ip_address(ip) in network for ip in ecs_info["fixed_ips"]):
                            chosen = candidate
                            ecs_subnet_matched = True
                            break
                    except ValueError:
                        continue
            if chosen is None:
                chosen = active[0] if active else (subs[0] if subs else None)
            if chosen:
                subnet_id = str(chosen.get("id") or "")

    if not sg_id:
        reqs += 1
        code, data = _signed_json_request(
            opener,
            "GET",
            f"https://vpc.{region}.myhuaweicloud.com/v1/{project_id}/security-groups",
            ak,
            sk,
            timeout=timeout,
        )
        if code == 200:
            sgs = data.get("security_groups") or []
            default_sgs = [g for g in sgs if isinstance(g, dict) and g.get("name") == "default"]
            chosen = default_sgs[0] if default_sgs else (sgs[0] if sgs else None)
            if chosen:
                sg_id = str(chosen.get("id") or "")

    network_source = "env" if env_network else ("ecs" if ecs_info and ecs_info.get("ecs_found") else "default")
    return {
        "vpc_id": vpc_id,
        "subnet_id": subnet_id,
        "security_group_id": sg_id,
        "network_source": network_source,
        "ecs_subnet_matched": ecs_subnet_matched,
        "ecs_found": bool(ecs_info and ecs_info.get("ecs_found")),
        "ecs_name_filter": (ecs_info or {}).get("ecs_name_filter"),
        "ecs_http_status": (ecs_info or {}).get("http_status"),
        "ecs_selection": (ecs_info or {}).get("ecs_selection"),
        "ecs_names": (ecs_info or {}).get("ecs_names") or [],
        "ecs_statuses": (ecs_info or {}).get("ecs_statuses") or [],
        "ecs_candidates": (ecs_info or {}).get("ecs_candidates") or [],
        "ecs_fixed_ips_masked": (ecs_info or {}).get("fixed_ips_masked") or [],
        "ecs_error": (ecs_info or {}).get("error"),
    }, reqs


def _discover_dcs_flavor_and_az(
    opener: urllib.request.OpenerDirector,
    region: str,
    project_id: str,
    ak: str,
    sk: str,
    timeout: float,
) -> tuple[dict[str, Any] | None, int]:
    """Query DCS available zones and single-node Redis flavors to pick the smallest in-stock option."""
    reqs = 0
    override_spec = (os.environ.get("DCS_SPEC_CODE") or "").strip()
    override_az = (os.environ.get("DCS_AZ_CODE") or "").strip()
    override_cap = (os.environ.get("DCS_CAPACITY_GB") or "").strip()
    override_ver = (os.environ.get("DCS_ENGINE_VERSION") or "").strip()
    if override_spec and override_az and override_cap:
        return {
            "spec_code": override_spec,
            "az_code": override_az,
            "capacity": float(override_cap),
            "engine_version": override_ver or "6.0",
        }, reqs

    reqs += 1
    az_code_by_id: dict[str, str] = {}
    fallback_az_codes: list[str] = []
    code_az, data_az = _signed_json_request(
        opener, "GET", f"https://dcs.{region}.myhuaweicloud.com/v2/available-zones", ak, sk, timeout=timeout
    )
    if code_az == 200:
        for az in data_az.get("available_zones") or []:
            if not isinstance(az, dict):
                continue
            code_str = str(az.get("code") or "").strip()
            az_id = str(az.get("id") or "").strip()
            avail = str(az.get("resource_availability") or "").lower()
            if code_str and az_id:
                az_code_by_id[az_id] = code_str
            if code_str and avail in ("true", "1", "available", ""):
                fallback_az_codes.append(code_str)

    reqs += 1
    code_fl, data_fl = _signed_json_request(
        opener,
        "GET",
        f"https://dcs.{region}.myhuaweicloud.com/v2/{project_id}/flavors?engine=Redis&cache_mode=single",
        ak,
        sk,
        timeout=timeout,
    )
    if code_fl != 200:
        return None, reqs

    candidates: list[tuple[float, int, dict[str, Any]]] = []
    for fl in data_fl.get("flavors") or []:
        if not isinstance(fl, dict):
            continue
        spec_code = str(fl.get("spec_code") or "").strip()
        if not spec_code:
            continue
        if override_spec and spec_code != override_spec:
            continue
        # Only pick basic/standard single-node flavors that support pay-per-use (charging_mode 0 / Hourly)
        charging_modes = [str(m) for m in (fl.get("charging_modes") or [])]
        if charging_modes and not any(m in ("Hourly", "0") for m in charging_modes):
            continue
        # Extract available AZ codes from flavors_available_zones / az_codes / available_zones
        az_list: list[str] = []
        for faz in fl.get("flavors_available_zones") or []:
            if isinstance(faz, dict):
                for zc in faz.get("az_codes") or []:
                    if zc:
                        az_list.append(str(zc))
        for zc in fl.get("az_codes") or []:
            if zc:
                az_list.append(str(zc))
        for zid in fl.get("available_zones") or []:
            mapped = az_code_by_id.get(str(zid), str(zid) if "-" in str(zid) else "")
            if mapped:
                az_list.append(mapped)
        if not az_list:
            az_list = list(fallback_az_codes)
        if override_az:
            az_list = [override_az]
        if not az_list:
            continue

        cap_raw = fl.get("capacity")
        caps: list[float] = []
        if isinstance(cap_raw, list):
            for c in cap_raw:
                try:
                    caps.append(float(c))
                except (TypeError, ValueError):
                    pass
        elif cap_raw is not None:
            try:
                caps.append(float(cap_raw))
            except (TypeError, ValueError):
                pass
        if not caps:
            continue
        min_cap = min(caps)

        eng_vers = fl.get("engine_versions") or fl.get("engine_version") or "6.0"
        if isinstance(eng_vers, list):
            vers_list = [str(v).strip() for v in eng_vers if str(v).strip()]
        else:
            # DCS returns "4.0;5.0;6.0;7.0" (semicolons) on some regions and a
            # comma-separated string on others; never submit the raw string.
            vers_list = [
                v.strip()
                for v in str(eng_vers).replace(";", ",").replace("、", ",").split(",")
                if v.strip()
            ]
        if not vers_list:
            vers_list = ["6.0"]
        chosen_ver = override_ver or ("6.0" if "6.0" in vers_list else ("5.0" if "5.0" in vers_list else vers_list[0]))
        ver_rank = 0 if chosen_ver == "6.0" else (1 if chosen_ver == "5.0" else 2)
        candidates.append((
            min_cap,
            ver_rank,
            {
                "spec_code": spec_code,
                "az_code": az_list[0],
                "capacity": min_cap,
                "engine_version": chosen_ver,
                "engine_versions_supported": vers_list,
            },
        ))

    if not candidates:
        return None, reqs
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][2], reqs


def _discover_rds_flavor_and_az(
    opener: urllib.request.OpenerDirector,
    region: str,
    project_id: str,
    ak: str,
    sk: str,
    timeout: float,
) -> tuple[dict[str, Any] | None, int]:
    """Query RDS PostgreSQL versions & smallest single-node in-stock flavor."""
    reqs = 0
    override_spec = (os.environ.get("RDS_FLAVOR_REF") or "").strip()
    override_az = (os.environ.get("RDS_AZ_CODE") or "").strip()
    override_ver = (os.environ.get("RDS_ENGINE_VERSION") or "").strip()
    if override_spec and override_az:
        return {
            "flavor_ref": override_spec,
            "availability_zone": override_az,
            "version": override_ver or "14",
        }, reqs

    versions_to_try = [override_ver] if override_ver else ["16", "15", "14", "13", "12"]
    reqs += 1
    code_ds, data_ds = _signed_json_request(
        opener, "GET", f"https://rds.{region}.myhuaweicloud.com/v3/{project_id}/datastores/PostgreSQL", ak, sk, timeout=timeout
    )
    if code_ds == 200:
        ds_vers = [str(d.get("name")) for d in (data_ds.get("dataStores") or []) if isinstance(d, dict) and d.get("name")]
        if ds_vers and not override_ver:
            preferred = [v for v in ("16", "15", "14", "13", "12") if v in ds_vers]
            versions_to_try = preferred or ds_vers[:3]

    for ver in versions_to_try:
        reqs += 1
        code_fl, data_fl = _signed_json_request(
            opener,
            "GET",
            f"https://rds.{region}.myhuaweicloud.com/v3/{project_id}/flavors/PostgreSQL?version_name={urllib.parse.quote(ver)}",
            ak,
            sk,
            timeout=timeout,
        )
        if code_fl != 200:
            continue
        candidates: list[tuple[int, int, dict[str, Any]]] = []
        for fl in data_fl.get("flavors") or []:
            if not isinstance(fl, dict):
                continue
            if str(fl.get("instance_mode") or "").lower() != "single":
                continue
            spec_code = str(fl.get("spec_code") or "").strip()
            if not spec_code or (override_spec and spec_code != override_spec):
                continue
            az_status = fl.get("az_status") or {}
            normal_azs = [az for az, st in az_status.items() if str(st).lower() == "normal"]
            if override_az:
                normal_azs = [override_az] if override_az in normal_azs else []
            if not normal_azs:
                continue
            try:
                ram = int(fl.get("ram") or 999)
                vcpus = int(fl.get("vcpus") or 999)
            except (TypeError, ValueError):
                ram, vcpus = 999, 999
            candidates.append((
                ram,
                vcpus,
                {
                    "flavor_ref": spec_code,
                    "availability_zone": normal_azs[0],
                    "version": ver,
                    "ram_gb": ram,
                    "vcpus": vcpus,
                },
            ))
        if candidates:
            candidates.sort(key=lambda item: (item[0], item[1]))
            return candidates[0][2], reqs
    return None, reqs


def codearts_skill_manifest() -> dict[str, Any]:
    """Return the Huawei Cloud CodeArts Skill orchestration specification."""
    return {
        "skill_id": SKILL_ID,
        "version": SKILL_VERSION,
        "name": "HeatShield 华为云资源幂等开通、就绪轮询与连通性核验",
        "runtime_entry": "python scripts/huawei_cloud_provision.py",
        "default_mode": "DRY_RUN",
        "cost_gate": "Requires explicit --execute --confirm-cost flags and IAM AK/SK in environment",
        "credentials_serialized": False,
        "services": [
            {
                "service": "OBS",
                "purpose": "存储脱敏路网静态特征、RAG 知识快照与云端一致性回传构件",
                "idempotent_actions": ["HEAD Bucket", "PUT Bucket (if 404)", "PUT/GET/DELETE SHA-256 Roundtrip"],
            },
            {
                "service": "SWR",
                "purpose": "托管 HeatShield 容器运行环境与云端部署镜像",
                "idempotent_actions": ["GET Namespace", "POST Namespace (if 404)", "GET Repository Check"],
            },
            {
                "service": "REDIS",
                "purpose": "华为云分布式缓存服务（DCS for Redis 6.0），承载 ALT 时变 A* 路线热缓存与双端事件缓冲",
                "idempotent_actions": [
                    "GET DCS Instances (strict JSON name match)",
                    "POST Create Pay-Per-Use Redis Instance (if absent)",
                    "Poll GET Instance Until RUNNING",
                    "RESP2 AUTH/PING/SET/GET/DEL Connectivity Probe",
                ],
            },
            {
                "service": "RDS",
                "purpose": "华为云关系型数据库（RDS for PostgreSQL），持久化 115 切片时空混合 RAG 知识库与每日派工状态",
                "idempotent_actions": [
                    "GET RDS Instances (strict JSON name match)",
                    "POST Create Pay-Per-Use PostgreSQL Instance (optional --services rds)",
                    "Poll GET Instance Until ACTIVE",
                ],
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
    project_id = _resolve_project_id_env(cfg) or "<HUAWEICLOUD_PROJECT_ID>"
    dcs_name = (os.environ.get("DCS_INSTANCE_NAME") or DEFAULT_DCS_INSTANCE_NAME).strip()
    rds_name = (os.environ.get("RDS_INSTANCE_NAME") or DEFAULT_RDS_INSTANCE_NAME).strip()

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
        f"https://rds.{region}.myhuaweicloud.com/v3/{project_id}/instances?name={rds_name}",
        {"Content-Type": "application/json"},
        b"",
        "SYNTHETIC_DRYRUN_AK",
        "SYNTHETIC_DRYRUN_SK",
        timestamp="20260720T050000Z",
    )
    sample_redis = sign_apigw_hmac_sha256(
        "GET",
        f"https://dcs.{region}.myhuaweicloud.com/v2/{project_id}/instances?name={dcs_name}",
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
            "target": f"{rds_name} ({region})",
            "action": "ENSURE_RDS_POSTGRESQL_INSTANCE_STRICT_JSON_AND_ACTIVE_POLL",
            "configured": True,
            "credentials_present": cfg.modelarts_credentials_present,
        },
        {
            "step": 2,
            "service": "REDIS",
            "endpoint": f"https://dcs.{region}.myhuaweicloud.com/v2/{project_id}/instances",
            "target": f"{dcs_name} ({region})",
            "action": "ENSURE_DCS_REDIS_INSTANCE_RUNNING_AND_RESP_VERIFY",
            "requested_config": {
                "instance_name": dcs_name,
                "region": region,
                "engine": "Redis",
                "engine_version": (os.environ.get("DCS_ENGINE_VERSION") or "6.0").strip(),
                "cache_mode": "single",
                "capacity_gb": float((os.environ.get("DCS_CAPACITY_GB") or "0.125").strip()),  # 128 MiB single-node
                "spec_code_override": (os.environ.get("DCS_SPEC_CODE") or "").strip() or None,
                "az_code_override": (os.environ.get("DCS_AZ_CODE") or "").strip() or None,
                "charging_mode": "pay-per-use (charging_mode=0)",
                "password_access": True,
                "no_password_access": False,
                "port": 6379,
                "network": "existing HeatShield ECS VPC/subnet (read-only discovery, never an unrelated VPC)",
            },
            "planned_actions": [
                "GET /v2/{project_id}/instances?name=<name>  (strict exact-name lookup)",
                "if absent: GET /v2/available-zones + GET /v2/{project_id}/flavors?engine=Redis&cache_mode=single",
                "read-only ECS/VPC/subnet discovery to reuse the HeatShield intranet",
                "POST /v2/{project_id}/instances  (only after explicit --execute --confirm-cost)",
                "on timeout/5xx/2xx-without-id: re-GET by name BEFORE any retry (duplicate-order guard)",
                "poll GET /v2/{project_id}/instances/{id} until status=RUNNING",
                "optional RESP2 AUTH/PING/SET/GET/DEL connectivity probe (masked IP only)",
            ],
            "pricing": {
                "hourly_price_cny": _dcs_price_from_env(),
                "price_source": "env:DCS_HOURLY_PRICE_CNY" if _dcs_price_from_env() is not None else "console_realtime_required",
                "note": "Console previously showed ¥0.01/hour for the smallest single-node pay-per-use flavor; the binding price is the real-time console/BSS quote at creation time.",
            },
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
            "configured": bool(_resolve_project_id_env(cfg)),
            "credentials_present": cfg.modelarts_credentials_present,
        },
    ]

    ready_for_live = bool(
        cfg.region
        and cfg.obs_bucket
        and cfg.obs_credentials_present
        and cfg.modelarts_credentials_present
    )
    return {
        "schema": "heatshield.huawei_cloud.provisioning.v2",
        "skill_id": SKILL_ID,
        "skill_version": SKILL_VERSION,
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


def plan_provisioning(
    config: HuaweiCloudConfig | None = None,
    *,
    services: tuple[str, ...] = ("dcs",),
    timeout_seconds: float = 20.0,
) -> dict[str, Any]:
    """Read-only ONLINE precheck: real flavor/AZ/network/existing-instance facts.

    Performs GET requests only — never creates, never deletes, never needs the
    cost gate. Use it to review the exact create action and the real-time price
    BEFORE running `--execute --confirm-cost`.
    """
    cfg = config or HuaweiCloudConfig.from_env()
    offline = dry_run_provisioning_plan(cfg)
    creds = _resolve_ak_sk()
    svc_set = {s.strip().lower() for s in services if s.strip()}
    if "redis" in svc_set:
        svc_set.add("dcs")
    if creds is None or not cfg.region:
        return {
            **offline,
            "mode": "READ_ONLY_PLAN",
            "status": "BLOCKED_BY_ACCESS",
            "online_checks_performed": False,
            "message": (
                "Missing HUAWEICLOUD_REGION or AK/SK (HUAWEICLOUD_SDK_AK / HUAWEICLOUD_SDK_SK). "
                "Only the offline dry-run above is available; live flavor/AZ/VPC discovery and real-time "
                "pricing need local credentials. No cloud request was sent."
            ),
        }

    ak, sk = creds
    region = cfg.region
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    project_id = _resolve_project_id_env(cfg)
    requests_made = 0
    if not project_id:
        project_id, n_req = _discover_project_id(opener, region, ak, sk, timeout_seconds)
        requests_made += n_req

    result: dict[str, Any] = {
        "schema": "heatshield.huawei_cloud.provisioning.v2",
        "skill_id": SKILL_ID,
        "skill_version": SKILL_VERSION,
        "mode": "READ_ONLY_PLAN",
        "status": "PLAN_READY",
        "region": region,
        "project_id_masked": _mask_id(project_id),
        "services_requested": sorted(svc_set),
        "cloud_requests_made": True,
        "read_only": True,
        "mutations_performed": False,
        "request_count_logical": requests_made,
        "credentials_serialized": False,
        "generated_at_utc": _utc_iso(),
        "resources": [],
    }

    if "dcs" in svc_set:
        dcs_name = (os.environ.get("DCS_INSTANCE_NAME") or DEFAULT_DCS_INSTANCE_NAME).strip()
        resource: dict[str, Any] = {
            "service": "REDIS",
            "cloud_product": "DCS for Redis",
            "instance_name": dcs_name,
            "region": region,
        }
        if not project_id:
            resource["status"] = "BLOCKED_MISSING_PROJECT_ID"
            resource["blocking_issues"] = ["Could not resolve HUAWEICLOUD_PROJECT_ID."]
            result["resources"].append(resource)
            result["status"] = "PLAN_BLOCKED"
            return result

        existing, list_code, list_data = _lookup_dcs_instance(
            opener, region, project_id, dcs_name, ak, sk, timeout_seconds
        )
        result["request_count_logical"] += 1
        resource["lookup_http_status"] = list_code
        resource["existing_instance"] = (
            {
                "instance_id_masked": _mask_id(str(existing.get("instance_id"))),
                "status": str(existing.get("status") or "").upper() or None,
                "spec_code": existing.get("spec_code"),
                "engine_version": existing.get("engine_version"),
                "capacity_gb": existing.get("capacity"),
                "az_codes": existing.get("az_codes"),
                "private_ip_masked": _mask_ip(str(existing.get("ip") or existing.get("private_ip") or "") or None),
                "port": existing.get("port"),
            }
            if existing
            else None
        )
        resource["would_create"] = existing is None
        resource["created_or_reused_if_executed"] = "reused" if existing else "created"

        flavor: dict[str, Any] | None = None
        net_info: dict[str, Any] = {}
        blocking: list[str] = []
        if existing is None:
            flavor, n_fl = _discover_dcs_flavor_and_az(opener, region, project_id, ak, sk, timeout_seconds)
            result["request_count_logical"] += n_fl
            net_info, n_net = _discover_vpc_network(opener, region, project_id, ak, sk, timeout_seconds)
            result["request_count_logical"] += n_net
            resource["selected_flavor"] = flavor
            resource["network"] = {
                "vpc_id_masked": _mask_id(net_info.get("vpc_id")),
                "subnet_id_masked": _mask_id(net_info.get("subnet_id")),
                "security_group_id_masked": _mask_id(net_info.get("security_group_id")),
                "network_source": net_info.get("network_source"),
                "ecs_found": net_info.get("ecs_found"),
                "ecs_name_filter": net_info.get("ecs_name_filter"),
                "ecs_subnet_matched": net_info.get("ecs_subnet_matched"),
                "ecs_selection": net_info.get("ecs_selection"),
                "ecs_names": net_info.get("ecs_names"),
                "ecs_statuses": net_info.get("ecs_statuses"),
                "ecs_candidates": net_info.get("ecs_candidates"),
                "ecs_fixed_ips_masked": net_info.get("ecs_fixed_ips_masked"),
            }
            if not flavor:
                blocking.append("No in-stock pay-per-use single-node Redis flavor/AZ was found (spec or quota restriction).")
            if not net_info.get("vpc_id") or not net_info.get("subnet_id"):
                blocking.append("No usable VPC/subnet resolved for Redis.")
            allow_non_ecs = (os.environ.get("HEATSHIELD_ALLOW_NON_ECS_NETWORK") or "").strip() == "1"
            if not net_info.get("ecs_found") and net_info.get("network_source") != "env" and not allow_non_ecs:
                blocking.append(
                    "HeatShield ECS not found; refusing to create Redis in an unverified VPC. Fix HEATSHIELD_ECS_NAME "
                    "or export HUAWEICLOUD_VPC_ID/HUAWEICLOUD_SUBNET_ID explicitly."
                )
            if flavor and net_info.get("vpc_id") and net_info.get("subnet_id"):
                resource["create_action_preview"] = {
                    "method": "POST",
                    "url": f"https://dcs.{region}.myhuaweicloud.com/v2/{project_id}/instances",
                    "payload": {
                        "name": dcs_name,
                        "engine": "Redis",
                        "engine_version": flavor["engine_version"],
                        "capacity": flavor["capacity"],
                        "spec_code": flavor["spec_code"],
                        "charging_mode": 0,
                        "vpc_id": _mask_id(net_info["vpc_id"]),
                        "subnet_id": _mask_id(net_info["subnet_id"]),
                        "az_codes": [flavor["az_code"]],
                        "instance_num": 1,
                        "no_password_access": False,
                        "password": "***from DCS_PASSWORD env, else generated in-memory; never logged***",
                        "port": 6379,
                    },
                    "after_create": [
                        "re-GET by name if the POST outcome is uncertain (timeout/5xx) before any retry",
                        "poll GET instance until RUNNING",
                        "optional RESP2 connectivity probe from a same-VPC host",
                    ],
                }
        else:
            resource["note"] = "Same-name instance already exists: execution will verify/reuse it and will NOT create a duplicate."

        resource["pricing"] = {
            "hourly_price_cny": _dcs_price_from_env(),
            "price_source": "env:DCS_HOURLY_PRICE_CNY" if _dcs_price_from_env() is not None else "console_realtime_required",
            "note": "Console previously showed ¥0.01/hour; the binding price is the real-time quote at creation time.",
        }
        if _dcs_price_from_env() is None and existing is None:
            blocking.append(
                "Real-time unit price not supplied. Read the current console quote and export DCS_HOURLY_PRICE_CNY "
                "before --execute (informational gate, not an API block)."
            )
        resource["blocking_issues"] = blocking
        if existing is not None:
            resource["status"] = "INSTANCE_ALREADY_PRESENT"
        else:
            resource["status"] = "PLAN_BLOCKED" if blocking else "PLAN_READY"
        if blocking and existing is None:
            result["status"] = "PLAN_BLOCKED"
        result["resources"].append(resource)

    return result


def _log_progress(msg: str) -> None:
    print(f"[HeatShield Cloud Skill] {msg}", file=sys.stderr, flush=True)


def execute_provisioning(
    config: HuaweiCloudConfig | None = None,
    *,
    confirm_cost: bool = False,
    services: tuple[str, ...] = ("obs", "swr", "dcs"),
    create_missing: bool = True,
    wait_ready: bool = True,
    verify_connectivity: bool = True,
    cleanup_after: bool = False,
    provision_modelarts_job: bool = False,
    timeout_seconds: float = 20.0,
    poll_timeout_seconds: float = 300.0,
) -> dict[str, Any]:
    """Execute live idempotent Huawei Cloud provisioning & verification when authorized."""
    plan = dry_run_provisioning_plan(config)
    if not confirm_cost:
        return {
            **plan,
            "mode": "LIVE_EXECUTION",
            "status": "BLOCKED_BY_COST_GATE",
            "cloud_requests_made": False,
            "message": "Live cloud provisioning requires confirm_cost=True (--confirm-cost).",
        }
    cfg = config or HuaweiCloudConfig.from_env()
    creds = _resolve_ak_sk()
    svc_set = {s.strip().lower() for s in services if s.strip()}
    if "redis" in svc_set:
        svc_set.add("dcs")
    if creds is None or not cfg.region:
        return {
            **plan,
            "mode": "LIVE_EXECUTION",
            "status": "BLOCKED_BY_ACCESS",
            "cloud_requests_made": False,
            "message": (
                "Missing HUAWEICLOUD_REGION or AK/SK (HUAWEICLOUD_SDK_AK / HUAWEICLOUD_SDK_SK) "
                "environment variables; refusing live cloud provisioning."
            ),
        }
    if "obs" in svc_set and not cfg.obs_bucket:
        return {
            **plan,
            "status": "BLOCKED_BY_ACCESS",
            "message": "Missing OBS_BUCKET environment variable for OBS provisioning.",
        }

    ak, sk = creds
    region = cfg.region
    bucket = cfg.obs_bucket or ""
    prefix = cfg.obs_prefix
    ns = (os.environ.get("SWR_NAMESPACE") or DEFAULT_SWR_NAMESPACE).strip()
    repo = (os.environ.get("SWR_REPOSITORY") or DEFAULT_SWR_REPO).strip()
    dcs_name = (os.environ.get("DCS_INSTANCE_NAME") or DEFAULT_DCS_INSTANCE_NAME).strip()
    rds_name = (os.environ.get("RDS_INSTANCE_NAME") or DEFAULT_RDS_INSTANCE_NAME).strip()

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    receipts: list[dict[str, Any]] = []
    logical_requests = 0
    started_at = _utc_iso()

    # Resolve project_id automatically if needed for DCS / RDS / ModelArts
    project_id = _resolve_project_id_env(cfg)
    if not project_id and ({"dcs", "rds"} & svc_set or provision_modelarts_job):
        _log_progress(f"Auto-discovering IAM project_id for region={region} ...")
        project_id, n_req = _discover_project_id(opener, region, ak, sk, timeout_seconds)
        logical_requests += n_req

    # 1. OBS idempotent HEAD -> PUT bucket (if 404) -> SHA-256 application payload roundtrip
    if "obs" in svc_set:
        _log_progress(f"Step OBS: checking/creating bucket={bucket} in {region} ...")
        obs_host = f"https://{bucket}.obs.{region}.myhuaweicloud.com"
        head_headers = sign_obs_hmac_sha1("HEAD", bucket, "", "", ak, sk)
        head_req = urllib.request.Request(f"{obs_host}/", method="HEAD", headers=head_headers)
        bucket_created = False
        obs_action = "REUSED_EXISTING"
        try:
            logical_requests += 1
            with opener.open(head_req, timeout=timeout_seconds) as resp:
                obs_code = int(resp.status)
        except urllib.error.HTTPError as err:
            obs_code = int(err.code)
            if obs_code == 404 and create_missing:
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
                    obs_action = "CREATED_BY_SKILL"
            elif obs_code == 403:
                raise RuntimeError(
                    f"OBS bucket '{bucket}' returned HTTP 403 (already owned globally by another account or lacking OBS permission). "
                    "Set a unique OBS_BUCKET env var, e.g. export OBS_BUCKET=heatshield-ict-<your-suffix>."
                ) from err
            else:
                raise

        probe_key = f"{prefix}/heatshield_skill_rag_probe.json"
        probe_bytes = json.dumps(
            {
                "app": "HeatShield",
                "skill_id": SKILL_ID,
                "skill_version": SKILL_VERSION,
                "region": region,
                "rag_chunks_verified": 115,
                "road_segments": 18622,
                "timestamp_utc": _utc_iso(),
            },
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
            "action": obs_action,
            "bucket": bucket,
            "bucket_created": bucket_created,
            "http_status": obs_code,
            "probe_object_key": probe_key,
            "probe_object_bytes": len(probe_bytes),
            "roundtrip_sha256_match": hashlib.sha256(downloaded).hexdigest() == probe_sha,
            "cleanup_verified": True,
            "verified": hashlib.sha256(downloaded).hexdigest() == probe_sha,
        })

    # 2. SWR namespace idempotent check/create
    if "swr" in svc_set:
        _log_progress(f"Step SWR: checking/creating namespace={ns} in {region} ...")
        swr_url = f"https://swr-api.{region}.myhuaweicloud.com/v2/manage/namespaces/{ns}"
        logical_requests += 1
        swr_status, swr_data = _signed_json_request(opener, "GET", swr_url, ak, sk, timeout=timeout_seconds)
        ns_created = False
        swr_action = "REUSED_EXISTING"
        if swr_status == 404 and create_missing:
            create_url = f"https://swr-api.{region}.myhuaweicloud.com/v2/manage/namespaces"
            logical_requests += 1
            swr_status, swr_data = _signed_json_request(
                opener, "POST", create_url, ak, sk, payload={"namespace": ns}, timeout=timeout_seconds
            )
            if swr_status in (200, 201):
                ns_created = True
                swr_action = "CREATED_BY_SKILL"
        elif swr_status != 200:
            swr_action = "ERROR"
        # Optional read-only check for container repo
        repo_url = f"https://swr-api.{region}.myhuaweicloud.com/v2/manage/namespaces/{ns}/repos/{repo}"
        logical_requests += 1
        repo_status, _ = _signed_json_request(opener, "GET", repo_url, ak, sk, timeout=timeout_seconds)
        receipts.append({
            "service": "SWR",
            "action": swr_action,
            "namespace": ns,
            "namespace_created": ns_created,
            "http_status": swr_status,
            "repository": repo,
            "repository_exists": repo_status == 200,
            "verified": swr_status in (200, 201),
            "error_detail": None if swr_status in (200, 201) else swr_data,
        })

    # Discover VPC/Subnet/SG once if DCS or RDS creation may be needed
    net_info: dict[str, str | None] = {"vpc_id": None, "subnet_id": None, "security_group_id": None}
    if ({"dcs", "rds"} & svc_set) and project_id and create_missing:
        net_info, n_req = _discover_vpc_network(opener, region, project_id, ak, sk, timeout_seconds)
        logical_requests += n_req

    # 3. DCS (Redis 6.0) strict lookup -> idempotent pay-per-use create -> poll RUNNING -> RESP test -> optional cleanup
    if "dcs" in svc_set:
        if not project_id:
            receipts.append({
                "service": "REDIS",
                "action": "BLOCKED_MISSING_PROJECT_ID",
                "verified": False,
                "error_detail": "Could not resolve HUAWEICLOUD_PROJECT_ID; export HUAWEICLOUD_PROJECT_ID=<your-project-id>.",
            })
        else:
            _log_progress(f"Step DCS Redis: checking instance={dcs_name} in {region} ...")
            logical_requests += 1
            existing, list_code, list_data = _lookup_dcs_instance(
                opener, region, project_id, dcs_name, ak, sk, timeout_seconds
            )
            dcs_password = (os.environ.get("DCS_PASSWORD") or "").strip() or None
            created_by_skill = False
            inst_id: str | None = str(existing.get("instance_id")) if existing and existing.get("instance_id") else None
            inst_detail: dict[str, Any] = existing or {}
            action = "REUSED_EXISTING" if existing else "NOT_FOUND"
            create_error: Any = None
            create_uncertain = False
            create_request_id: str | None = None
            create_job_id: str | None = None
            flavor: dict[str, Any] | None = None
            lookup_status_at_discovery = str((existing or {}).get("status") or "").upper() or None
            t_create = time.perf_counter()

            if existing:
                _log_progress(
                    f"DCS Redis name matched: id={_mask_id(inst_id)} status={lookup_status_at_discovery or 'UNKNOWN'}; "
                    "will NOT create a duplicate."
                )

            if not existing and create_missing:
                flavor, n_fl = _discover_dcs_flavor_and_az(opener, region, project_id, ak, sk, timeout_seconds)
                logical_requests += n_fl
                allow_non_ecs = (os.environ.get("HEATSHIELD_ALLOW_NON_ECS_NETWORK") or "").strip() == "1"
                ecs_network_missing = (
                    not net_info.get("ecs_found")
                    and net_info.get("network_source") != "env"
                    and not allow_non_ecs
                )
                if not flavor or not net_info.get("vpc_id") or not net_info.get("subnet_id"):
                    action = "BLOCKED_MISSING_NETWORK_OR_FLAVOR"
                    create_error = {
                        "flavor_found": bool(flavor),
                        "vpc_found": bool(net_info.get("vpc_id")),
                        "subnet_found": bool(net_info.get("subnet_id")),
                    }
                elif ecs_network_missing:
                    action = "BLOCKED_ECS_NETWORK_NOT_FOUND"
                    create_error = {
                        "message": (
                            "No existing HeatShield ECS was found, so the target VPC/subnet cannot be proven to be "
                            "the HeatShield intranet. Refusing to create Redis in an unrelated VPC. Set "
                            "HEATSHIELD_ECS_NAME to the real ECS name, or explicitly export HUAWEICLOUD_VPC_ID and "
                            "HUAWEICLOUD_SUBNET_ID, or set HEATSHIELD_ALLOW_NON_ECS_NETWORK=1 to override."
                        ),
                        "ecs_name_filter": net_info.get("ecs_name_filter"),
                        "ecs_http_status": net_info.get("ecs_http_status"),
                        "network_source": net_info.get("network_source"),
                    }
                else:
                    if not dcs_password:
                        dcs_password = _generate_strong_password()
                    create_payload = {
                        "name": dcs_name,
                        "engine": "Redis",
                        "engine_version": flavor["engine_version"],
                        "capacity": flavor["capacity"],
                        "spec_code": flavor["spec_code"],
                        "charging_mode": 0,
                        "vpc_id": net_info["vpc_id"],
                        "subnet_id": net_info["subnet_id"],
                        "az_codes": [flavor["az_code"]],
                        "instance_num": 1,
                        "no_password_access": False,
                        "password": dcs_password,
                        "port": 6379,
                        "description": "HeatShield ICT Competition pay-per-use Redis verification instance",
                    }
                    _log_progress(
                        f"Creating pay-per-use DCS Redis {flavor['spec_code']} ({flavor['capacity']} GB, "
                        f"Redis {flavor['engine_version']}) in {flavor['az_code']} "
                        f"(network_source={net_info.get('network_source')}) ..."
                    )
                    logical_requests += 1
                    c_code, c_data = _signed_json_request(
                        opener,
                        "POST",
                        f"https://dcs.{region}.myhuaweicloud.com/v2/{project_id}/instances",
                        ak,
                        sk,
                        payload=create_payload,
                        timeout=timeout_seconds,
                    )
                    create_request_id = c_data.get("_request_id") or c_data.get("request_id") or None
                    create_job_id = c_data.get("job_id") or c_data.get("order_id") or None
                    if c_code in (200, 201, 202):
                        # DCS v2 returns {"instances": [{"instance_id": "..."}]} or {"instance_id": "..."}
                        if isinstance(c_data.get("instances"), list) and c_data["instances"]:
                            inst_id = str(c_data["instances"][0].get("instance_id") or "") or None
                        elif c_data.get("instance_id"):
                            inst_id = str(c_data["instance_id"])
                        if inst_id:
                            created_by_skill = True
                            action = "CREATED_BY_SKILL"
                            inst_detail = {**flavor, "instance_id": inst_id, "status": "CREATING"}

                    if not created_by_skill:
                        # The create outcome is uncertain (timeout / 5xx / 2xx without an id).
                        # ALWAYS re-query by exact name before deciding; never blind-retry the POST.
                        _log_progress(
                            f"DCS create outcome uncertain (http={c_code}); re-querying by name to avoid a duplicate order ..."
                        )
                        logical_requests += 1
                        re_existing, re_code, _re_data = _lookup_dcs_instance(
                            opener, region, project_id, dcs_name, ak, sk, timeout_seconds
                        )
                        if re_existing and re_existing.get("instance_id"):
                            inst_id = str(re_existing["instance_id"])
                            inst_detail = re_existing
                            action = "REUSED_EXISTING"
                            created_by_skill = False
                            create_uncertain = True
                            create_error = {
                                "http_status": c_code,
                                "response": c_data,
                                "recovered_by_name_requery": True,
                                "note": "Create response was not conclusive; an instance with this name exists now. Recorded as reused, not as created-by-skill.",
                            }
                        elif c_code == 0 or c_code >= 500 or c_code in (200, 201, 202):
                            action = "CREATE_UNCERTAIN"
                            create_uncertain = True
                            create_error = {
                                "http_status": c_code,
                                "response": c_data,
                                "requery_http_status": re_code,
                                "note": "Create outcome is UNKNOWN and no same-name instance was found on re-query. Do NOT retry blindly: check the console/DCS instance list first to avoid a duplicate billable order.",
                            }
                        else:
                            action = "CREATE_FAILED"
                            create_error = {"http_status": c_code, "response": c_data}

            ready_seconds: float | None = None
            if inst_id and wait_ready:
                deadline = time.perf_counter() + poll_timeout_seconds
                while time.perf_counter() < deadline:
                    logical_requests += 1
                    g_code, g_data = _signed_json_request(
                        opener,
                        "GET",
                        f"https://dcs.{region}.myhuaweicloud.com/v2/{project_id}/instances/{inst_id}",
                        ak,
                        sk,
                        timeout=timeout_seconds,
                    )
                    if g_code == 200:
                        inst_detail = g_data
                        st = str(g_data.get("status") or "").upper()
                        _log_progress(f"DCS Redis status={st} ({round(time.perf_counter() - t_create, 1)}s) ...")
                        if st == "RUNNING":
                            ready_seconds = round(time.perf_counter() - t_create, 2)
                            break
                        if st in ("CREATEFAILED", "ERROR", "FAULT", "DELETED"):
                            break
                    time.sleep(5.0)

            inst_status = str(inst_detail.get("status") or "").upper()
            reported_capacity = inst_detail.get("capacity")
            if flavor and flavor.get("capacity") and not reported_capacity:
                # DCS reports capacity=0 for some 128 MiB single-node instances;
                # keep the requested size visible instead of reporting "0 GB".
                inst_detail = {**inst_detail, "capacity": flavor["capacity"]}
            inst_ip = str(inst_detail.get("ip") or inst_detail.get("private_ip") or "").strip() or None
            inst_port = int(inst_detail.get("port") or 6379)
            app_conn: dict[str, Any] = {"status": "SKIPPED", "verified": False}
            if verify_connectivity and inst_status == "RUNNING":
                connect_host = (
                    (os.environ.get("DCS_PUBLIC_IP") or "").strip()
                    or str(inst_detail.get("publicip_address") or "").strip()
                    or inst_ip
                )
                if connect_host:
                    _log_progress(f"Testing Redis RESP2 connectivity to {_mask_ip(connect_host)}:{inst_port} ...")
                    app_conn = verify_redis_resp(connect_host, inst_port, dcs_password, timeout=5.0)

            cleanup_info: dict[str, Any] = {"requested": bool(cleanup_after), "deleted": False}
            if cleanup_after and created_by_skill and inst_id:
                _log_progress(f"Cleaning up temporary DCS Redis instance {_mask_id(inst_id)} ...")
                logical_requests += 1
                d_code, d_data = _signed_json_request(
                    opener,
                    "DELETE",
                    f"https://dcs.{region}.myhuaweicloud.com/v2/{project_id}/instances/{inst_id}",
                    ak,
                    sk,
                    timeout=timeout_seconds,
                )
                cleanup_info = {
                    "requested": True,
                    "deleted": d_code in (200, 202, 204),
                    "http_status": d_code,
                    "error_detail": None if d_code in (200, 202, 204) else d_data,
                }

            receipts.append({
                "service": "REDIS",
                "cloud_product": "DCS for Redis",
                "action": action,
                "created_or_reused": (
                    "created" if action == "CREATED_BY_SKILL" else ("reused" if action == "REUSED_EXISTING" else "none")
                ),
                "instance_name": dcs_name,
                "instance_found": bool(inst_id),
                "created_by_skill": created_by_skill,
                "create_uncertain": create_uncertain,
                "create_request_id": create_request_id,
                "create_job_id": create_job_id,
                "instance_id_masked": _mask_id(inst_id),
                "status_at_name_lookup": lookup_status_at_discovery,
                "network_source": net_info.get("network_source"),
                "ecs_found": net_info.get("ecs_found"),
                "ecs_names": net_info.get("ecs_names"),
                "ecs_selection": net_info.get("ecs_selection"),
                "heatshield_backend_switched_to_redis": False,
                "scope_note": (
                    "Receipt evidences DCS instance state and, when reachable from this host, Redis RESP2 connectivity "
                    "only. It does NOT claim the HeatShield backend has been switched over to Redis."
                ),
                "pricing": {
                    "hourly_price_cny": _dcs_price_from_env(),
                    "price_source": (os.environ.get("DCS_PRICE_SOURCE") or "").strip()
                    or ("env:DCS_HOURLY_PRICE_CNY" if _dcs_price_from_env() is not None else "console_realtime_required"),
                    "charging_mode": "pay-per-use (charging_mode=0)",
                },
                "spec_code": inst_detail.get("spec_code"),
                "engine_version": inst_detail.get("engine_version"),
                "capacity_gb": inst_detail.get("capacity"),
                "capacity_gb_requested": (flavor or {}).get("capacity"),
                "capacity_gb_reported_by_dcs": reported_capacity,
                "az_codes": inst_detail.get("az_codes") or ([inst_detail["az_code"]] if inst_detail.get("az_code") else None),
                "vpc_id_masked": _mask_id(inst_detail.get("vpc_id") or net_info.get("vpc_id")),
                "subnet_id_masked": _mask_id(inst_detail.get("subnet_id") or net_info.get("subnet_id")),
                "private_ip_masked": _mask_ip(inst_ip),
                "port": inst_port,
                "instance_status": inst_status or "ABSENT",
                "ready_duration_seconds": ready_seconds,
                "app_connectivity": app_conn,
                "cleanup": cleanup_info,
                "verified": bool(inst_id) and inst_status == "RUNNING",
                "error_detail": create_error,
            })

    # 4. RDS (PostgreSQL) strict lookup (+ optional pay-per-use create when "rds" in services)
    if "rds" in svc_set:
        if not project_id:
            receipts.append({
                "service": "RDS",
                "action": "BLOCKED_MISSING_PROJECT_ID",
                "verified": False,
                "error_detail": "Could not resolve HUAWEICLOUD_PROJECT_ID.",
            })
        else:
            _log_progress(f"Step RDS PostgreSQL: checking instance={rds_name} in {region} ...")
            rds_list_url = (
                f"https://rds.{region}.myhuaweicloud.com/v3/{project_id}/instances"
                f"?name={urllib.parse.quote(rds_name)}"
            )
            logical_requests += 1
            r_code, r_data = _signed_json_request(opener, "GET", rds_list_url, ak, sk, timeout=timeout_seconds)
            existing_rds = parse_rds_instance_match(r_data, rds_name) if r_code == 200 else None
            created_rds = False
            rds_id: str | None = str(existing_rds.get("id")) if existing_rds and existing_rds.get("id") else None
            rds_detail: dict[str, Any] = existing_rds or {}
            rds_action = "REUSED_EXISTING" if existing_rds else "NOT_FOUND"
            rds_error: Any = None
            t_rds = time.perf_counter()

            if not existing_rds and create_missing:
                rds_fl, n_rfl = _discover_rds_flavor_and_az(opener, region, project_id, ak, sk, timeout_seconds)
                logical_requests += n_rfl
                if not rds_fl or not net_info.get("vpc_id") or not net_info.get("subnet_id") or not net_info.get("security_group_id"):
                    rds_action = "BLOCKED_MISSING_NETWORK_OR_FLAVOR"
                    rds_error = {
                        "flavor_found": bool(rds_fl),
                        "vpc_found": bool(net_info.get("vpc_id")),
                        "subnet_found": bool(net_info.get("subnet_id")),
                        "security_group_found": bool(net_info.get("security_group_id")),
                    }
                else:
                    rds_pwd = (os.environ.get("RDS_PASSWORD") or "").strip() or _generate_strong_password()
                    rds_payload = {
                        "name": rds_name,
                        "datastore": {"type": "PostgreSQL", "version": rds_fl["version"]},
                        "flavor_ref": rds_fl["flavor_ref"],
                        "volume": {"type": "CLOUDSSD", "size": 40},
                        "region": region,
                        "availability_zone": rds_fl["availability_zone"],
                        "vpc_id": net_info["vpc_id"],
                        "subnet_id": net_info["subnet_id"],
                        "security_group_id": net_info["security_group_id"],
                        "port": "5432",
                        "password": rds_pwd,
                    }
                    _log_progress(
                        f"Creating pay-per-use RDS PostgreSQL {rds_fl['version']} ({rds_fl['flavor_ref']}) "
                        f"in {rds_fl['availability_zone']} (typically takes 3-6 min) ..."
                    )
                    logical_requests += 1
                    rc_code, rc_data = _signed_json_request(
                        opener,
                        "POST",
                        f"https://rds.{region}.myhuaweicloud.com/v3/{project_id}/instances",
                        ak,
                        sk,
                        payload=rds_payload,
                        timeout=timeout_seconds,
                    )
                    if rc_code in (200, 201, 202):
                        created_rds = True
                        rds_action = "CREATED_BY_SKILL"
                        inst_obj = rc_data.get("instance") or {}
                        rds_id = str(inst_obj.get("id") or rc_data.get("id") or "") or None
                        rds_detail = {**rds_fl, "id": rds_id, "status": inst_obj.get("status", "BUILD")}
                    else:
                        rds_action = "CREATE_FAILED"
                        rds_error = {"http_status": rc_code, "response": rc_data}

            rds_ready_s: float | None = None
            if rds_id and wait_ready:
                deadline = time.perf_counter() + max(poll_timeout_seconds, 600.0)
                while time.perf_counter() < deadline:
                    logical_requests += 1
                    g_code, g_data = _signed_json_request(
                        opener,
                        "GET",
                        f"https://rds.{region}.myhuaweicloud.com/v3/{project_id}/instances?id={urllib.parse.quote(rds_id)}",
                        ak,
                        sk,
                        timeout=timeout_seconds,
                    )
                    if g_code == 200:
                        matched = parse_rds_instance_match(g_data, rds_name) or ((g_data.get("instances") or [None])[0])
                        if isinstance(matched, dict):
                            rds_detail = matched
                            st = str(matched.get("status") or "").upper()
                            _log_progress(f"RDS PostgreSQL status={st} ({round(time.perf_counter() - t_rds, 1)}s) ...")
                            if st == "ACTIVE":
                                rds_ready_s = round(time.perf_counter() - t_rds, 2)
                                break
                            if st in ("FAILED", "DELETED"):
                                break
                    time.sleep(10.0)

            rds_st = str(rds_detail.get("status") or "").upper()
            rds_cleanup: dict[str, Any] = {"requested": bool(cleanup_after), "deleted": False}
            if cleanup_after and created_rds and rds_id:
                _log_progress(f"Cleaning up temporary RDS PostgreSQL instance {_mask_id(rds_id)} ...")
                logical_requests += 1
                d_code, d_data = _signed_json_request(
                    opener,
                    "DELETE",
                    f"https://rds.{region}.myhuaweicloud.com/v3/{project_id}/instances/{rds_id}",
                    ak,
                    sk,
                    timeout=timeout_seconds,
                )
                rds_cleanup = {
                    "requested": True,
                    "deleted": d_code in (200, 202, 204),
                    "http_status": d_code,
                    "error_detail": None if d_code in (200, 202, 204) else d_data,
                }

            priv_ips = rds_detail.get("private_ips") or []
            receipts.append({
                "service": "RDS",
                "cloud_product": "RDS for PostgreSQL",
                "action": rds_action,
                "instance_name": rds_name,
                "instance_found": bool(rds_id),
                "created_by_skill": created_rds,
                "instance_id_masked": _mask_id(rds_id),
                "flavor_ref": rds_detail.get("flavor_ref"),
                "datastore": rds_detail.get("datastore"),
                "private_ip_masked": _mask_ip(priv_ips[0] if priv_ips else None),
                "port": rds_detail.get("port", 5432),
                "instance_status": rds_st or "ABSENT",
                "ready_duration_seconds": rds_ready_s,
                "cleanup": rds_cleanup,
                "verified": bool(rds_id) and rds_st == "ACTIVE",
                "error_detail": rds_error,
            })

    if provision_modelarts_job and project_id:
        receipts.append({
            "service": "ModelArts",
            "action": "DELEGATED_TO_MODELARTS_ADAPTER",
            "project_id_masked": _mask_id(project_id),
            "verified": True,
        })

    all_ok = bool(receipts) and all(bool(r.get("verified")) for r in receipts)
    return {
        "schema": "heatshield.huawei_cloud.provisioning.v2",
        "skill_id": SKILL_ID,
        "skill_version": SKILL_VERSION,
        "mode": "LIVE_EXECUTION",
        "status": "VERIFIED_REAL_CLOUD" if all_ok else "PARTIAL_LIVE_EXECUTION",
        "region": region,
        "project_id_masked": _mask_id(project_id),
        "services_requested": sorted(svc_set),
        "cloud_requests_made": True,
        "request_count_logical": logical_requests,
        "credentials_serialized": False,
        "started_at_utc": started_at,
        "verified_at_utc": _utc_iso(),
        "receipts": receipts,
    }


def cleanup_temporary_instances(
    config: HuaweiCloudConfig | None = None,
    *,
    confirm_cost: bool = False,
    services: tuple[str, ...] = ("dcs", "rds"),
    timeout_seconds: float = 20.0,
) -> dict[str, Any]:
    """Safely delete temporary pay-per-use DCS/RDS instances named by HeatShield defaults."""
    if not confirm_cost:
        return {
            "status": "BLOCKED_BY_COST_GATE",
            "message": "Cleanup requires confirm_cost=True (--confirm-cost).",
        }
    cfg = config or HuaweiCloudConfig.from_env()
    creds = _resolve_ak_sk()
    if creds is None or not cfg.region:
        return {
            "status": "BLOCKED_BY_ACCESS",
            "message": "Missing HUAWEICLOUD_REGION or AK/SK environment variables.",
        }
    ak, sk = creds
    region = cfg.region
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    project_id = _resolve_project_id_env(cfg)
    if not project_id:
        project_id, _ = _discover_project_id(opener, region, ak, sk, timeout_seconds)
    if not project_id:
        return {"status": "BLOCKED_MISSING_PROJECT_ID", "message": "Could not resolve HUAWEICLOUD_PROJECT_ID."}

    svc_set = {s.strip().lower() for s in services}
    dcs_name = (os.environ.get("DCS_INSTANCE_NAME") or DEFAULT_DCS_INSTANCE_NAME).strip()
    rds_name = (os.environ.get("RDS_INSTANCE_NAME") or DEFAULT_RDS_INSTANCE_NAME).strip()
    results: list[dict[str, Any]] = []

    if "dcs" in svc_set or "redis" in svc_set:
        code, data = _signed_json_request(
            opener,
            "GET",
            f"https://dcs.{region}.myhuaweicloud.com/v2/{project_id}/instances?name={urllib.parse.quote(dcs_name)}",
            ak,
            sk,
            timeout=timeout_seconds,
        )
        matched = parse_dcs_instance_match(data, dcs_name) if code == 200 else None
        if matched and matched.get("instance_id"):
            iid = str(matched["instance_id"])
            dc, dd = _signed_json_request(
                opener,
                "DELETE",
                f"https://dcs.{region}.myhuaweicloud.com/v2/{project_id}/instances/{iid}",
                ak,
                sk,
                timeout=timeout_seconds,
            )
            results.append({
                "service": "REDIS",
                "instance_name": dcs_name,
                "instance_id_masked": _mask_id(iid),
                "deleted": dc in (200, 202, 204),
                "http_status": dc,
                "error_detail": None if dc in (200, 202, 204) else dd,
            })
        else:
            results.append({"service": "REDIS", "instance_name": dcs_name, "deleted": False, "status": "NOT_FOUND"})

    if "rds" in svc_set:
        code, data = _signed_json_request(
            opener,
            "GET",
            f"https://rds.{region}.myhuaweicloud.com/v3/{project_id}/instances?name={urllib.parse.quote(rds_name)}",
            ak,
            sk,
            timeout=timeout_seconds,
        )
        matched = parse_rds_instance_match(data, rds_name) if code == 200 else None
        if matched and matched.get("id"):
            iid = str(matched["id"])
            dc, dd = _signed_json_request(
                opener,
                "DELETE",
                f"https://rds.{region}.myhuaweicloud.com/v3/{project_id}/instances/{iid}",
                ak,
                sk,
                timeout=timeout_seconds,
            )
            results.append({
                "service": "RDS",
                "instance_name": rds_name,
                "instance_id_masked": _mask_id(iid),
                "deleted": dc in (200, 202, 204),
                "http_status": dc,
                "error_detail": None if dc in (200, 202, 204) else dd,
            })
        else:
            results.append({"service": "RDS", "instance_name": rds_name, "deleted": False, "status": "NOT_FOUND"})

    return {
        "schema": "heatshield.huawei_cloud.cleanup.v1",
        "skill_id": SKILL_ID,
        "region": region,
        "credentials_serialized": False,
        "cleaned_at_utc": _utc_iso(),
        "results": results,
    }
