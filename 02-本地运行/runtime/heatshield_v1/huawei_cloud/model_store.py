"""Fetch a frozen research model with an already authenticated Huawei ObsClient.

Uses object GETs, never an OBS filesystem mount or bucket enumeration. The host
owns authentication: construct ObsClient with HTTPS, certificate verification,
zero retries/redirects and a bounded timeout before calling this function.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re

from .errors import CloudBridgeError


FILES = {"model.joblib", "manifest.json", "validation_report.json", "ATTRIBUTION.txt"}


def download_research_model(obs_client, descriptor: dict, destination: str | Path) -> dict:
    """Download four approved objects into a NEW directory; publish ready.json last.

    No credential discovery, upload, delete, model unpickling or inference occurs.
    Failed transfers leave an incomplete new directory without ready.json. Callers
    must not start the model service until this function returns successfully.
    """
    if descriptor.get("schema") != "heatshield.research-model-objects.v1":
        raise ValueError("research model object descriptor required")
    if descriptor.get("production_enabled") is not False:
        raise ValueError("research-only model descriptor required")
    bucket, prefix = descriptor.get("bucket", ""), descriptor.get("prefix", "")
    if (not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket)
            or not re.fullmatch(r"[A-Za-z0-9_/-]+/", prefix)
            or prefix.startswith("/") or "//" in prefix):
        raise ValueError("explicit OBS bucket and object prefix required")
    objects = descriptor.get("objects", [])
    if (len(objects) != 4 or {row.get("name") for row in objects} != FILES
            or any(not re.fullmatch(r"[0-9a-f]{64}", row.get("sha256", ""))
                   or type(row.get("size_bytes")) is not int
                   or not 0 < row["size_bytes"] <= 16 * 1024 * 1024 for row in objects)):
        raise ValueError("four fixed-size, SHA256-pinned research objects required")

    root = Path(destination).resolve()
    root.mkdir(parents=True, exist_ok=False)
    receipts = []
    try:
        for row in objects:
            response = obs_client.getObject(bucket, prefix + row["name"], loadStreamInMemory=False)
            status = int(response.status or 0)
            if status != 200:
                raise CloudBridgeError(f"OBS_MODEL_GET_HTTP_{status}")
            stream = response.body.response
            digest, size = hashlib.sha256(), 0
            try:
                with (root / row["name"]).open("xb") as output:
                    while True:
                        chunk = stream.read(min(65536, row["size_bytes"] - size + 1))
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > row["size_bytes"]:
                            raise CloudBridgeError("OBS_MODEL_SIZE_MISMATCH")
                        digest.update(chunk)
                        output.write(chunk)
            finally:
                stream.close()
            if size != row["size_bytes"] or digest.hexdigest() != row["sha256"]:
                raise CloudBridgeError("OBS_MODEL_HASH_MISMATCH")
            request_id = getattr(response, "requestId", None)
            receipts.append({**row, "http_status": status,
                             "request_id": request_id if isinstance(request_id, str)
                             and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id) else None})

        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        hashes = {row["name"]: row["sha256"] for row in objects}
        if (manifest.get("model_sha256") != hashes["model.joblib"]
                or manifest.get("validation_report_sha256") != hashes["validation_report.json"]
                or manifest.get("production_enabled") is not False
                or manifest.get("cloud_upload_authorized") is not True
                or manifest.get("authorized_destination") != f"obs://{bucket}/{prefix}"):
            raise CloudBridgeError("OBS_MODEL_MANIFEST_MISMATCH")

        receipt = {"schema": "heatshield.research-model-download.v1",
                   "storage_status": "OBS_OBJECTS_SHA256_VERIFIED",
                   "bucket": bucket, "prefix": prefix, "objects": receipts,
                   "model_sha256": hashes["model.joblib"],
                   "logical_get_requests": len(receipts), "modelarts_execution_verified": False,
                   "production_enabled": False, "model_directory": str(root),
                   "verified_at_utc": datetime.now(timezone.utc).isoformat()}
        with (root / "ready.json").open("x", encoding="utf-8") as output:
            json.dump(receipt, output, indent=2, ensure_ascii=False)
        return receipt
    except CloudBridgeError:
        raise
    except Exception:
        # SDK exceptions can include signed request details. Expose no raw text.
        raise CloudBridgeError("OBS_MODEL_TRANSFER_FAILED") from None
