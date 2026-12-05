"""Verify the real HeatShield route API against Redis from the current host."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import ipaddress
import json
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
PRIVATE_NETWORKS = tuple(ipaddress.ip_network(net) for net in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
))
ROUTE_FIELDS = ("fastest", "balanced", "low_heat", "shade_highlights")


def verify(port, cache):
    opener = build_opener(ProxyHandler({}))

    def call(path, data=None):
        req = Request(f"http://127.0.0.1:{port}{path}", data=data,
                      headers={"Content-Type": "application/json"})
        with opener.open(req, timeout=60) as response:
            return json.load(response)

    fixture = ROOT / "demo/supervisor_scenarios/xiasha_sanitation_midday_v1.json"
    scenario = json.loads(fixture.read_text(encoding="utf-8"))
    start = scenario["start_location"]
    target = next(task["location"] for task in scenario["tasks"] if task["task_id"] == "T02")
    # Vary the cache key while remaining on the same snapped road.
    spread = uuid4().int % 1_000_000 * 1e-12
    origin = [start["longitude"] + spread, start["latitude"]]
    destination = [target["longitude"], target["latitude"]]
    payload = json.dumps({
        "origin": origin, "dest": destination, "departure_utc": "2026-07-20T05:00:00Z",
    }).encode()

    before = call("/api/health")["route_options_cache"]
    t0 = monotonic()
    cold = call("/api/routes/options", payload)
    cold_ms = round((monotonic() - t0) * 1000, 1)
    after_write = call("/api/health")["route_options_cache"]
    key = cache.key(cold["temporal_context"]["environment_snapshot_id"], origin, destination)
    routes = {field: cold[field] for field in ROUTE_FIELDS}
    if cache.get(key) != routes:
        raise RuntimeError("Redis does not contain the exact route response written by the application")

    t0 = monotonic()
    warm = call("/api/routes/options", payload)
    warm_ms = round((monotonic() - t0) * 1000, 1)
    after_hit = call("/api/health")["route_options_cache"]
    if (
        before["backend"] != "redis"
        or after_write["misses"] != before["misses"] + 1
        or after_write["writes"] != before["writes"] + 1
        or after_hit["hits"] != after_write["hits"] + 1
        or after_hit["writes"] != after_write["writes"]
        or after_hit["errors"] != before["errors"]
        or any(warm[field] != routes[field] for field in ROUTE_FIELDS)
    ):
        raise RuntimeError("Expected one application Redis miss/write followed by one hit with identical results")
    return {
        "endpoint": "/api/routes/options",
        "health_endpoint": "/api/health",
        "cold_request_ms": cold_ms,
        "warm_request_ms": warm_ms,
        "cache_stats": {"before": before, "after_write": after_write, "after_hit": after_hit},
        "redis_value_matched": True,
        "route_result_sha256": sha256(json.dumps(routes, sort_keys=True).encode()).hexdigest(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ecs-name", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()

    host = os.getenv("HEATSHIELD_REDIS_HOST", "")
    password = os.getenv("HEATSHIELD_REDIS_PASSWORD", "")
    if not host or not password:
        parser.error("Set HEATSHIELD_REDIS_HOST and HEATSHIELD_REDIS_PASSWORD securely in this session.")
    redis_port = int(os.getenv("HEATSHIELD_REDIS_PORT", "6379"))
    addrs = {ipaddress.ip_address(item[4][0]) for item in socket.getaddrinfo(
        host, redis_port, type=socket.SOCK_STREAM,
    )}
    if not addrs or not all(any(addr in net for net in PRIVATE_NETWORKS) for addr in addrs):
        parser.error("Redis must resolve to private VPC addresses.")

    from heatshield_v1.huawei_cloud.provisioning import verify_redis_resp
    from heatshield_v1.route_cache import RedisRouteCache
    import uvicorn

    probe = verify_redis_resp(host, redis_port, password)
    if not probe.get("verified"):
        raise RuntimeError(f"Private Redis RESP2 check failed: {probe.get('status')}")

    with TemporaryDirectory(prefix="heatshield-redis-verify-") as state, socket.socket() as listener:
        os.environ.update(
            HEATSHIELD_PROFILE="public_baseline_v1",
            HEATSHIELD_ROOT=str(ROOT),
            HEATSHIELD_RUNTIME_DATA_DIR=state,
            HEATSHIELD_RUNTIME_LOG_DIR=str(Path(state) / "logs"),
            HEATSHIELD_LAN_IP="",
            HEATSHIELD_STORAGE="local",
        )
        from app.backend.main import app

        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
        worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        until = monotonic() + 90
        try:
            while not server.started:
                if not worker.is_alive() or monotonic() >= until:
                    raise RuntimeError("HeatShield could not start for verification")
                sleep(0.1)
            cache = RedisRouteCache(ROOT / "release_manifest.json")
            result = verify(port, cache)
        finally:
            server.should_exit = True
            worker.join(timeout=5)

    receipt = {
        "schema": "heatshield.cloud.redis-route-app.v1",
        "verified_at_utc": datetime.now(timezone.utc).isoformat(),
        "ecs_name_operator_supplied": args.ecs_name,
        "redis_port": redis_port,
        "redis_network": "private_ipv4",
        "redis_resp2_roundtrip": True,
        "application_route_cache_verified": True,
        **result,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(receipt, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(args.output)


if __name__ == "__main__":
    main()
