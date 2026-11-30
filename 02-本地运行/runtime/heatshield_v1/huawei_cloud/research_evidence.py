"""Expose a frozen, hash-bound cloud run separately from live connectivity.

This reads only reviewed project evidence. It makes no cloud calls, loads no
model weights and never promotes the research model into the weather pipeline.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUN = Path("evidence/e6_20261022/obs_object_cloud_run")
FILES = {
    RUN / "cloud-health.json": "2cef9e454b4b1f968e72ec83bb1f6e4566fca0a64dd997edb8e33add20a8c760",
    RUN / "cloud-predict.json": "56a3be1afe6583c60920ad8ebce480bf63368296242d796bab1ba6da92f69dfa",
    RUN / "local-cloud-comparison.json": "323d6c6a388e6c554455fb9af42b5ff4565346a8fb5055ff495d3fb1a3f3eb12",
    RUN / "run-control.json": "426458bb19f425840f3e75022a2a8b9d94708ec2493056ac3b13076c26d00c7a",
    RUN / "predict-server-log.txt": "b24cbf0765f7c3e06db34134a2321e763e16a410b95a61456c377f7d5f36b94e",
    RUN / "obs-ready-logs.txt": "5c46c19dcfdb6df9ffd95d0d321eada655f35dfb819fef057792ef482bbc1ebd",
    Path("evidence/e6_20261022/obs_object_cloud_upload/swr-version-state.txt"):
        "bbb3a62fd0620591e2ddc05d5a0e9b269b9f3fee6ffee51aeb363d787ee1c5c3",
}
SWR_DIGEST = "sha256:ba85474b88f84290aa508bf6c435df754488c20da8a016d78d68284787e328fa"


def research_validation_payload(root: Path = ROOT) -> dict:
    """Return historical evidence only when all recorded inputs still match."""
    unavailable = {"available": False, "status": "EVIDENCE_UNAVAILABLE",
                   "scope": "HISTORICAL_RESEARCH", "runtime_verified": False,
                   "production_enabled": False, "cloud_requests_made": False}
    documents = {}
    try:
        for relative, digest in FILES.items():
            content = (root / relative).read_bytes()
            if hashlib.sha256(content).hexdigest() != digest:
                return {**unavailable, "status": "EVIDENCE_CHANGED"}
            documents[relative.name] = content.decode("utf-8")
        health = json.loads(documents["cloud-health.json"])
        prediction = json.loads(documents["cloud-predict.json"])
        comparison = json.loads(documents["local-cloud-comparison.json"])
        control = json.loads(documents["run-control.json"])
    except (OSError, UnicodeError, ValueError):
        return unavailable
    # Source receipts are immutable and reviewed; do not echo their logs or paths.
    return {
        "available": True, "status": "HISTORICAL_CLOUD_VERIFIED",
        "scope": "HISTORICAL_RESEARCH", "region": "cn-east-3",
        "runtime_verified": False, "cloud_requests_made": False,
        "production_enabled": prediction["production_enabled"],
        "verified_at_utc": prediction["generated_at_utc"],
        "last_observed_service_state": "STOPPED",
        "service_state_observed_at": control["stopped_at"],
        "service_id": control["service_id"],
        "deployment_version": control["deployment_version"],
        "image_source_revision": health["image_source_revision"],
        "model_source_revision": health["model_source_revision"],
        "image_tag": "obs-393170d", "image_digest": SWR_DIGEST,
        "model_sha256": prediction["model_sha256"],
        "validation_report_sha256": prediction["validation_report_sha256"],
        "input_snapshot_sha256": prediction["input_snapshot_sha256"],
        "model_source": health["model_source"],
        "storage_status": health["storage_status"], "objects_verified": 4,
        "prediction": {key: prediction[key] for key in (
            "temperature_c", "interval_c", "interval_nominal_coverage",
            "valid_time_utc", "validation_basis", "trained_model_used", "admission")},
        "prediction_requests": control["model_predictions"],
        "local_cloud_difference_c": comparison["temperature_absolute_difference_c"],
        "evidence_files_verified": len(FILES),
        "steps": [
            {"service": "SWR", "result": "PRIVATE_IMAGE_UPLOADED"},
            {"service": "OBS", "result": health["storage_status"]},
            {"service": "ModelArts", "result": "RESEARCH_INFERENCE_HTTP_200"},
        ],
    }
