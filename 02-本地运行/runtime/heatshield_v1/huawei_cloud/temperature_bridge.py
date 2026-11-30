"""Client for the packaged temperature6h research contract, not a weather provider.

The caller supplies the approved input and short-lived authentication callback.
One call performs one real HTTPS inference, without retries or model promotion.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import math
import re
from urllib.parse import urlsplit

from .live_bridge import CloudBridgeError, ModelArtsHTTPS
from .snapshot_contract import FIELDS, canonical, utc


def _hash(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("expected a SHA256 identity")
    return value


def _number(value, lower, upper):
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(value) and lower <= value <= upper)


def validate_temperature_request(request: dict) -> dict:
    """Check the actual service contract and retain exactly the submitted bytes."""
    if set(request) != {"input_snapshot_sha256", "latitude", "longitude", "history"}:
        raise ValueError("temperature6h requires a location and 25 historical hours")
    _hash(request["input_snapshot_sha256"])
    if not (_number(request["latitude"], -90, 90) and _number(request["longitude"], -180, 180)):
        raise ValueError("invalid location")
    history = request["history"]
    if not isinstance(history, list) or len(history) != 25:
        raise ValueError("25 consecutive historical hours required")
    times = []
    for row in history:
        if not isinstance(row, dict) or set(row) != {"timestamp_utc", *FIELDS}:
            raise ValueError("historical hour fields do not match the service contract")
        stamp = utc(row["timestamp_utc"])
        if stamp.minute or stamp.second or stamp.microsecond:
            raise ValueError("history timestamps must be exact UTC hours")
        times.append(stamp)
        for field, bounds in FIELDS.items():
            if not _number(row[field], *bounds):
                raise ValueError(f"invalid historical {field}")
    if any(b - a != timedelta(hours=1) for a, b in zip(times, times[1:])):
        raise ValueError("history hours must be consecutive and ordered")
    if times[-1] > datetime.now(timezone.utc) + timedelta(minutes=1):
        raise ValueError("history contains future hours")
    return {"request_sha256": hashlib.sha256(canonical(request)).hexdigest(),
            "input_snapshot_sha256": request["input_snapshot_sha256"],
            "expected_valid_time_utc": (times[-1] + timedelta(hours=6)).isoformat()}


def bind_temperature_result(request: dict, prediction: dict, manifest: dict) -> dict:
    """Bind input/model/output identities; this alone is not cloud evidence."""
    identity = validate_temperature_request(request)
    model = _hash(manifest["model_sha256"])
    report = _hash(manifest["validation_report_sha256"])
    if (prediction.get("schema") != "heatshield.temperature6h.v1"
            or prediction.get("model_sha256") != model
            or prediction.get("validation_report_sha256") != report
            or prediction.get("input_snapshot_sha256") != request["input_snapshot_sha256"]):
        raise CloudBridgeError("TEMPERATURE6H_IDENTITY_MISMATCH")
    if (prediction.get("production_enabled") is not False
            or prediction.get("admission") != "RESEARCH_SHADOW_ONLY"
            or prediction.get("trained_model_used") is not True):
        raise CloudBridgeError("TEMPERATURE6H_RESEARCH_CONTRACT_MISMATCH")
    if utc(prediction["valid_time_utc"]) != utc(identity["expected_valid_time_utc"]):
        raise CloudBridgeError("TEMPERATURE6H_HORIZON_MISMATCH")
    _hash(prediction["effective_features_sha256"])
    utc(prediction["generated_at_utc"])
    temperature, interval = prediction.get("temperature_c"), prediction.get("interval_c")
    if (not _number(temperature, -90, 65) or not isinstance(interval, list)
            or len(interval) != 2 or not all(_number(v, -200, 200) for v in interval)
            or not interval[0] <= temperature <= interval[1]):
        raise CloudBridgeError("TEMPERATURE6H_INVALID_OUTPUT")
    return {**identity, "schema": "heatshield.temperature6h-result.v1",
            "model_sha256": model, "validation_report_sha256": report,
            "prediction_sha256": hashlib.sha256(canonical(prediction)).hexdigest(),
            "prediction": prediction, "cloud_verified": False,
            "production_enabled": False, "active_weather_provider_changed": False}


def predict_temperature6h(endpoint: str, *, auth_provider, request: dict, manifest: dict) -> dict:
    """Make one authorized ModelArts request; never discover credentials."""
    parsed = urlsplit(endpoint)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment):
        raise ValueError("use the exact HTTPS inference URL from the console")
    validate_temperature_request(request)
    _hash(manifest["model_sha256"])
    _hash(manifest["validation_report_sha256"])
    if manifest.get("cloud_upload_authorized") is not True or manifest.get("production_enabled") is not False:
        raise ValueError("an approved research manifest is required")
    try:
        status, prediction, request_id = ModelArtsHTTPS(auth_provider)(endpoint, request, 30)
    except Exception:
        raise CloudBridgeError("TEMPERATURE6H_TRANSPORT_ERROR") from None
    if not 200 <= status < 300:
        raise CloudBridgeError(f"TEMPERATURE6H_HTTP_{status}")
    result = bind_temperature_result(request, prediction, manifest)
    return {**result, "cloud_verified": True, "modelarts_execution_verified": True,
            "http_status": status, "modelarts_request_id": request_id,
            "logical_requests": 1, "verified_at_utc": datetime.now(timezone.utc).isoformat()}
