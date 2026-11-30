"""Local immutable data/model boundary for later OBS and ModelArts adapters.

No SDK, credential lookup or network I/O. This module cannot grant publication
rights, attest a cloud run, or change production RHES/provider selection.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
from urllib.parse import urlsplit

FIELDS = {"temperature_c": (-90, 65), "humidity_pct": (0, 100),
          "wind_speed_ms": (0, 100), "solar_radiation_wm2": (0, 1500)}


def utc(value: str) -> datetime:
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("timestamp must include a timezone")
    return stamp.astimezone(timezone.utc)


def canonical(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def validate_forecast(payload: dict, *, now: datetime, max_age_seconds: int = 21600) -> dict:
    """Validate all required fields and hourly continuity; never fill nulls."""
    if now.tzinfo is None:
        raise ValueError("now must include a timezone")
    if max_age_seconds <= 0:
        raise ValueError("positive freshness limit required")
    if payload.get("data_class") not in {"FORECAST", "MODEL_PREDICTION"}:
        raise ValueError("historical/synthetic data cannot enter the forecast boundary")
    retrieved = utc(payload["retrieved_at_utc"])
    age = (now - retrieved).total_seconds()
    if age < -60 or age > max_age_seconds:
        raise ValueError("snapshot is stale or has a future retrieval time")
    rows = payload.get("forecast")
    if not isinstance(rows, list) or not rows:
        raise ValueError("empty forecast")
    times = []
    for row in rows:
        stamp = utc(row["timestamp_utc"])
        if stamp < now.replace(minute=0, second=0, microsecond=0):
            raise ValueError("expired forecast row")
        times.append(stamp)
        for field, (lower, upper) in FIELDS.items():
            value = row.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"missing or nonnumeric {field}")
            if not lower <= value <= upper:
                raise ValueError(f"out-of-range {field}")
    if any(right - left != timedelta(hours=1) for left, right in zip(times, times[1:])):
        raise ValueError("duplicate, unsorted or non-hourly forecast timestamps")
    return {"quality": "PASS", "rows": len(rows), "age_seconds": age,
            "valid_from_utc": times[0].isoformat(), "valid_to_utc": times[-1].isoformat()}


def freeze_snapshot(payload: dict, directory: Path, *, source_url: str, licence_url: str,
                    attribution: str, now: datetime) -> dict:
    quality = validate_forecast(payload, now=now)
    for url in (source_url, licence_url):
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query:
            raise ValueError("use a public HTTPS provenance URL without credentials or query parameters")
    if not attribution.strip():
        raise ValueError("attribution required")
    # Include provenance in identity: the same numbers with different lineage
    # are distinct inputs. This is not an approval of their licence scope.
    envelope = {"schema": "heatshield.forecast-snapshot.v1", "payload": payload,
                "source_url": source_url, "licence_url": licence_url, "attribution": attribution}
    content = canonical(envelope)
    digest = hashlib.sha256(content).hexdigest()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{digest}.json"
    try:
        with target.open("xb") as stream:
            stream.write(content)
    except FileExistsError:
        if target.read_bytes() != content:
            raise ValueError("immutable snapshot hash conflict") from None
    return {"schema": envelope["schema"], "sha256": digest, "bytes": len(content),
            "local_path": str(target), "quality": quality,
            "obs_object_key": f"weather/sha256/{digest}.json", "obs_version_id": None,
            "storage_status": "LOCAL_ONLY", "cloud_verified": False}


def read_snapshot(reference: dict) -> dict:
    digest = reference.get("sha256", "")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("invalid content hash")
    content = Path(reference["local_path"]).read_bytes()
    if hashlib.sha256(content).hexdigest() != digest:
        raise ValueError("snapshot integrity failure")
    return json.loads(content)


def bind_model_prediction(prediction: dict, *, dataset: dict, model_sha256: str,
                          validation_report_sha256: str, now: datetime) -> dict:
    """Normalize a candidate's output with exact input/model/report identities.

    Passing this contract proves shape and lineage only. It deliberately does
    not activate the model or claim ModelArts executed the inference.
    """
    read_snapshot(dataset)
    for digest in (model_sha256, validation_report_sha256):
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("model and validation report SHA256 are required")
    if prediction.get("input_snapshot_sha256") != dataset["sha256"]:
        raise ValueError("prediction uses a different input snapshot")
    payload = {"data_class": "MODEL_PREDICTION", "retrieved_at_utc": prediction["generated_at_utc"],
               "forecast": prediction["forecast"]}
    quality = validate_forecast(payload, now=now)
    return {**payload, "quality": quality, "model_sha256": model_sha256,
            "input_snapshot_sha256": dataset["sha256"], "obs_version_id": dataset.get("obs_version_id"),
            "validation_report_sha256": validation_report_sha256,
            "admission": "SHADOW_CANDIDATE_ONLY", "production_enabled": False,
            "modelarts_execution_verified": False, "cloud_verified": False}
