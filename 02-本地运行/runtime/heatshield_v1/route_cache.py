"""Optional Redis cache for successful route-option calculations."""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import socket
from threading import Lock

from heatshield_v1.huawei_cloud.provisioning import _encode_resp_command

TTL_SECONDS = 120
MAX_VALUE_BYTES = 4 * 1024 * 1024


class RedisRouteCache:
    def __init__(self, manifest: Path):
        self.host = os.getenv("HEATSHIELD_REDIS_HOST", "").strip()
        self.port = os.getenv("HEATSHIELD_REDIS_PORT", "6379")
        self.password = os.getenv("HEATSHIELD_REDIS_PASSWORD", "")
        self.namespace = (
            sha256(manifest.read_bytes()).hexdigest() if self.host and manifest.is_file()
            else ""
        )
        self._lock = Lock()
        self._counts = dict(hits=0, misses=0, writes=0, errors=0)

    @property
    def enabled(self):
        return bool(self.namespace)

    def stats(self):
        with self._lock:
            return {"backend": "redis" if self.enabled else "local", **self._counts}

    def _count(self, metric):
        with self._lock:
            self._counts[metric] += 1

    def key(self, snapshot, origin, destination):
        encoded = json.dumps([snapshot, origin, destination], separators=(",", ":"))
        digest = sha256(encoded.encode()).hexdigest()
        return f"heatshield:routes:v1:{self.namespace}:{digest}"

    @staticmethod
    def _read_reply(reader):
        line = reader.readline(4096)
        if not line.endswith(b"\r\n"):
            raise ConnectionError("Incomplete Redis response")
        if line == b"+OK\r\n":
            return b"OK"
        if line == b"$-1\r\n":
            return None
        if not line.startswith(b"$"):
            raise ConnectionError("Unexpected Redis response")
        size = int(line[1:-2])
        if not 0 <= size <= MAX_VALUE_BYTES:
            raise ConnectionError("Invalid Redis payload size")
        value = reader.read(size + 2)
        if len(value) != size + 2 or not value.endswith(b"\r\n"):
            raise ConnectionError("Incomplete Redis payload")
        return value[:-2]

    def _run(self, *args):
        with socket.create_connection((self.host, int(self.port)), timeout=0.5) as sock:
            with sock.makefile("rb") as reader:
                if self.password:
                    sock.sendall(_encode_resp_command("AUTH", self.password))
                    if self._read_reply(reader) != b"OK":
                        raise ConnectionError("Redis authentication failed")
                sock.sendall(_encode_resp_command(*args))
                return self._read_reply(reader)

    def get(self, key):
        try:
            raw = self._run("GET", key)
            if raw is None:
                self._count("misses")
                return None
            data = json.loads(raw)
            if not isinstance(data, dict) or not all(
                k in data for k in ("fastest", "balanced", "low_heat", "shade_highlights")
            ):
                raise ValueError("Invalid route cache entry")
        except (OSError, ValueError):
            self._count("errors")
            return None
        self._count("hits")
        return data

    def put(self, key, result):
        try:
            raw = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            if len(raw.encode()) > MAX_VALUE_BYTES:
                return
            if self._run("SET", key, raw, "EX", str(TTL_SECONDS)) != b"OK":
                raise ConnectionError("Redis write was not acknowledged")
        except (OSError, ValueError):
            self._count("errors")
            return
        self._count("writes")
