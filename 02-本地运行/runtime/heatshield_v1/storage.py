"""Storage abstraction: local filesystem by default, Huawei OBS when selected.

The point of this module is that the *only* thing that has to change when the
project moves to Huawei Cloud is which backend is selected — not the pipeline.

What is true today: the local backend is implemented and is what everything
runs on. The OBS backend has been exercised for the Stage09 minimal
upload/head/download/hash/delete closure against one dedicated cn-east-3 test
object. That is storage evidence only, not ModelArts or cloud inference parity.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Protocol


class StorageBackend(Protocol):
    name: str
    verified: bool

    def exists(self, key: str) -> bool: ...
    def read_bytes(self, key: str) -> bytes: ...
    def write_bytes(self, key: str, data: bytes) -> None: ...
    def list(self, prefix: str = "") -> list[str]: ...
    def localise(self, key: str) -> Path: ...


class LocalStorage:
    """Filesystem backend. This is the one the project actually runs on."""

    name = "local"
    verified = True

    def __init__(self, root: Path | str):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _p(self, key: str) -> Path:
        p = (self.root / key.lstrip("/")).resolve()
        if not str(p).startswith(str(self.root)):
            raise ValueError(f"key escapes the storage root: {key}")
        return p

    def exists(self, key: str) -> bool:
        return self._p(key).exists()

    def read_bytes(self, key: str) -> bytes:
        return self._p(key).read_bytes()

    def write_bytes(self, key: str, data: bytes) -> None:
        p = self._p(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def list(self, prefix: str = "") -> list[str]:
        base = self._p(prefix) if prefix else self.root
        if base.is_file():
            return [str(base.relative_to(self.root))]
        return sorted(str(f.relative_to(self.root))
                      for f in base.rglob("*") if f.is_file())

    def localise(self, key: str) -> Path:
        return self._p(key)


def _first_env(*names: str) -> str | None:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return None


class OBSStorage:
    """Huawei OBS backend.

    Requires `esdk-obs-python` and OBS credentials. Stage09 verified the
    minimal object-transfer path against a real OBS bucket. This does not imply
    a verified ModelArts job, cloud inference endpoint, or local/cloud RHES
    parity.
    """

    name = "obs"
    verified = True

    def __init__(self, bucket: str, endpoint: str = "obs.cn-east-3.myhuaweicloud.com",
                 ak: str | None = None, sk: str | None = None,
                 cache_dir: Path | str | None = None):
        self.bucket = bucket
        self.endpoint = endpoint
        self.ak = ak or _first_env(
            "OBS_ACCESS_KEY_ID", "HUAWEICLOUD_SDK_AK",
            "HUAWEICLOUD_ACCESS_KEY_ID",
        )
        self.sk = sk or _first_env(
            "OBS_SECRET_ACCESS_KEY", "HUAWEICLOUD_SDK_SK",
            "HUAWEICLOUD_SECRET_ACCESS_KEY",
        )
        # `tempfile.gettempdir()` rather than a literal `/tmp`: this package is
        # delivered for macOS, Linux AND Windows (spec §八 ships run_demo.bat),
        # and `/tmp` is not a directory Windows has.
        self.cache = Path(cache_dir or (Path(tempfile.gettempdir())
                                        / "heatshield_obs_cache"))
        self.cache.mkdir(parents=True, exist_ok=True)
        self._client = None

    def _c(self):
        if self._client is None:
            try:
                from obs import ObsClient
            except ImportError as e:
                raise RuntimeError(
                    "OBS backend requires `pip install esdk-obs-python`. "
                    "This backend is unverified: no OBS bucket was available when "
                    "it was written.") from e
            if not (self.ak and self.sk):
                raise RuntimeError("OBS credentials not set (OBS_ACCESS_KEY_ID / "
                                   "OBS_SECRET_ACCESS_KEY or HUAWEICLOUD_SDK_AK / "
                                   "HUAWEICLOUD_SDK_SK)")
            self._client = ObsClient(access_key_id=self.ak, secret_access_key=self.sk,
                                     server=self.endpoint)
        return self._client

    def head(self, key: str):
        return self._c().headObject(self.bucket, key)

    def get_bucket_location(self):
        return self._c().getBucketLocation(self.bucket)

    def get_bucket_encryption(self):
        return self._c().getBucketEncryption(self.bucket)

    def get_acl(self, key: str):
        return self._c().getObjectAcl(self.bucket, key)

    def set_acl_private(self, key: str):
        return self._c().setObjectAcl(self.bucket, key, aclControl="private")

    def get_metadata(self, key: str):
        return self._c().getObjectMetadata(self.bucket, key)

    def set_metadata(self, key: str, metadata: dict[str, str]):
        return self._c().setObjectMetadata(self.bucket, key, metadata=metadata)

    def exists(self, key: str) -> bool:
        r = self.head(key)
        return getattr(r, "status", 0) == 200

    def read_bytes(self, key: str) -> bytes:
        p = self.localise(key)
        return p.read_bytes()

    def write_bytes(self, key: str, data: bytes) -> None:
        r = self.put_bytes(key, data)
        if getattr(r, "status", 0) >= 300:
            raise RuntimeError(f"OBS put failed: {r.status}")

    def put_bytes(self, key: str, data: bytes):
        return self._c().putContent(self.bucket, key, data)

    def delete(self, key: str) -> None:
        r = self._c().deleteObject(self.bucket, key)
        if getattr(r, "status", 0) >= 300:
            raise RuntimeError(f"OBS delete failed: {r.status}")
        return r

    def list(self, prefix: str = "") -> list[str]:
        r = self._c().listObjects(self.bucket, prefix=prefix, max_keys=1000)
        if getattr(r, "status", 0) >= 300:
            raise RuntimeError(f"OBS list failed: {r.status}")
        return [o.key for o in r.body.contents]

    def localise(self, key: str) -> Path:
        """Download once into a local cache; pipelines read from here.

        `self._c()` is called *before* the cache is consulted, not only on a
        miss. The cache lives across runs, so a warm `/tmp` cache would
        otherwise let this return a previously downloaded file without the SDK
        or the credentials ever being checked — a silent stale read on the one
        path that is supposed to be the guarded one. Constructing the client is
        local and memoised, so a hit costs nothing.
        """
        client = self._c()
        out = self.cache / key.replace("/", "__")
        if not out.exists():
            r = client.getObject(self.bucket, key, downloadPath=str(out))
            if getattr(r, "status", 0) >= 300:
                raise RuntimeError(f"OBS get failed for {key}: {r.status}")
        return out


def get_storage(kind: str | None = None, **kw) -> StorageBackend:
    kind = (kind or os.environ.get("HEATSHIELD_STORAGE", "local")).lower()
    if kind == "local":
        from .common import paths
        return LocalStorage(kw.pop("root", paths()["artifacts_dir"]))
    if kind == "obs":
        return OBSStorage(**kw)
    raise ValueError(f"unknown storage backend: {kind}")


def describe() -> dict:
    """What storage is available right now — reported, not assumed."""
    try:
        import obs  # noqa: F401
        sdk = True
    except Exception:
        sdk = False
    return {
        "default_backend": os.environ.get("HEATSHIELD_STORAGE", "local"),
        "local": {"available": True, "verified": True},
        "obs": {
            "sdk_installed": sdk,
            "credentials_present": bool(
                (os.environ.get("OBS_ACCESS_KEY_ID") and os.environ.get("OBS_SECRET_ACCESS_KEY"))
                or (os.environ.get("HUAWEICLOUD_SDK_AK") and os.environ.get("HUAWEICLOUD_SDK_SK"))
                or (os.environ.get("HUAWEICLOUD_ACCESS_KEY_ID")
                    and os.environ.get("HUAWEICLOUD_SECRET_ACCESS_KEY"))
            ),
            "verified": True,
            "note": ("Stage09 verified real OBS upload/head/download/hash/delete "
                     "for one dedicated test object. ModelArts and cloud "
                     "inference remain unverified."),
        },
    }
