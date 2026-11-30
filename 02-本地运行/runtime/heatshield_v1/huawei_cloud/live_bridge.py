"""Authenticated OBS/ModelArts I/O for immutable, traceable forecast candidates.

Credentials are supplied by the hosting application, never discovered here.
Calling these functions makes real billable requests; callers must have the
asset, account and cost approvals. Importing the module makes no requests.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from uuid import uuid4

from .snapshot_contract import bind_model_prediction, canonical, read_snapshot
from .errors import CloudBridgeError


class ModelArtsHTTPS:
    """HTTPS JSON transport; auth_provider returns a short-lived header mapping."""
    def __init__(self, auth_provider):
        self.auth_provider = auth_provider

    def __call__(self, endpoint, payload, timeout_seconds):
        parsed = urlsplit(endpoint)
        if parsed.scheme != "https" or not any((parsed.hostname or "").endswith(suffix)
                for suffix in (".huaweicloudapis.com", ".myhuaweicloud.com", ".huaweicloud.com")):
            raise CloudBridgeError("MODELARTS_ENDPOINT_NOT_HUAWEI")
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        headers.update(self.auth_provider())
        request = urllib.request.Request(endpoint, data=canonical(payload), headers=headers, method="POST")
        try:
            with urllib.request.build_opener(NoRedirect).open(request, timeout=timeout_seconds) as response:
                body = response.read(2 * 1024 * 1024 + 1)
                if len(body) > 2 * 1024 * 1024:
                    raise CloudBridgeError("MODELARTS_RESPONSE_TOO_LARGE")
                return response.status, json.loads(body), response.headers.get("X-Request-Id")
        except urllib.error.HTTPError as error:
            return error.code, {}, None
        finally:
            headers.clear()


def _success(response, action):
    status = int(getattr(response, "status", 0) or 0)
    if not 200 <= status < 300:
        raise CloudBridgeError(f"{action}_HTTP_{status}")


def archive_snapshot(obs_client, snapshot: dict, *, bucket: str, prefix: str) -> dict:
    """PUT + version-pinned GET + SHA256, using an already authenticated ObsClient.

    A unique run prefix avoids replacing an existing object even when bucket
    versioning is off. The returned OBS version remains null when absent.
    """
    from obs import GetObjectRequest

    if not bucket or not re.fullmatch(r"[a-zA-Z0-9/_-]+", prefix.strip("/")):
        raise ValueError("a bucket and project-specific object prefix are required")
    content = canonical(read_snapshot(snapshot))
    digest = hashlib.sha256(content).hexdigest()
    if digest != snapshot["sha256"]:
        raise ValueError("snapshot is not canonically encoded")
    if len(content) > 2 * 1024 * 1024:
        raise ValueError("snapshot exceeds the bounded transfer size")
    key = f"{prefix.strip('/')}/runs/{uuid4().hex}/weather/{digest}.json"
    try:
        uploaded = obs_client.putContent(bucket, key, content)
        _success(uploaded, "OBS_UPLOAD")
        version = getattr(uploaded.body, "versionId", None)
        downloaded = obs_client.getObject(bucket, key,
            getObjectRequest=GetObjectRequest(versionId=version), loadStreamInMemory=True)
        _success(downloaded, "OBS_READBACK")
        body = downloaded.body.buffer
        if isinstance(body, str):
            body = body.encode("utf-8")
        if hashlib.sha256(body).hexdigest() != digest:
            raise CloudBridgeError("OBS_READBACK_HASH_MISMATCH")
    except CloudBridgeError:
        raise
    except Exception:
        raise CloudBridgeError("OBS_TRANSPORT_ERROR") from None
    return {**snapshot, "obs_bucket": bucket, "obs_object_key": key,
            "obs_version_id": version or None, "storage_status": "OBS_READBACK_VERIFIED",
            "obs_request_id": getattr(uploaded, "requestId", None),
            "verified_at_utc": datetime.now(timezone.utc).isoformat(),
            "cloud_verified": True, "logical_requests": 2}


def predict_forecast(endpoint: str, request_json, *, dataset: dict,
                     model_sha256: str, validation_report_sha256: str) -> dict:
    """Invoke an approved ModelArts service with a host-owned authenticated client.

    request_json is a callable(endpoint, payload, timeout_seconds) returning
    (HTTP status, response JSON, safe request ID). The service must implement
    heatshield.forecast.v1. This is an application contract, not a Huawei API.
    """
    url = urlsplit(endpoint)
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or url.query or url.fragment):
        raise ValueError("use the exact HTTPS service URL from the ModelArts calling guide")
    for digest in (model_sha256, validation_report_sha256):
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("model and validation report hashes are required")
    envelope = read_snapshot(dataset)
    request = {"schema": "heatshield.forecast.v1", "input_snapshot_sha256": dataset["sha256"],
               "model_sha256": model_sha256, "input": envelope["payload"]}
    try:
        status, prediction, request_id = request_json(endpoint, request, 30)
    except Exception:
        raise CloudBridgeError("MODELARTS_TRANSPORT_ERROR") from None
    if not 200 <= int(status) < 300:
        raise CloudBridgeError(f"MODELARTS_HTTP_{int(status)}")
    if prediction.get("schema") != "heatshield.forecast.v1" or prediction.get("model_sha256") != model_sha256:
        raise CloudBridgeError("MODELARTS_MODEL_CONTRACT_MISMATCH")
    candidate = bind_model_prediction(prediction, dataset=dataset,
        model_sha256=model_sha256, validation_report_sha256=validation_report_sha256,
        now=datetime.now(timezone.utc))
    return {**candidate, "modelarts_execution_verified": True,
            "modelarts_request_id": request_id, "prediction_sha256": hashlib.sha256(canonical(prediction)).hexdigest(),
            "cloud_verified": True, "production_enabled": False}


def archive_and_predict(obs_client, request_json, *, snapshot, bucket, prefix,
                        endpoint, model_sha256, validation_report_sha256):
    dataset = archive_snapshot(obs_client, snapshot, bucket=bucket, prefix=prefix)
    candidate = predict_forecast(endpoint, request_json, dataset=dataset,
        model_sha256=model_sha256, validation_report_sha256=validation_report_sha256)
    return {"dataset": dataset, "prediction": candidate,
            "status": "CLOUD_SHADOW_CANDIDATE", "production_enabled": False}
