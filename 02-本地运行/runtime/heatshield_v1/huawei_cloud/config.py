"""Non-secret Huawei Cloud configuration and credential-presence checks.

This module is deliberately read-only: it never creates SDK clients or makes
network requests. Secret values are checked only for presence and are never
returned from this module.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


def _has_env_pair(first: str, second: str) -> bool:
    return bool(os.environ.get(first) and os.environ.get(second))


def _has_any_env_pair(*pairs: tuple[str, str]) -> bool:
    return any(_has_env_pair(first, second) for first, second in pairs)


@dataclass(frozen=True)
class HuaweiCloudConfig:
    region: str | None
    obs_bucket: str | None
    obs_prefix: str
    modelarts_project_id: str | None
    modelarts_workspace_id: str | None
    obs_credentials_present: bool
    modelarts_credentials_present: bool

    @classmethod
    def from_env(cls) -> "HuaweiCloudConfig":
        """Read documented names, but retain no credential material."""
        return cls(
            region=os.environ.get("HUAWEICLOUD_REGION") or None,
            obs_bucket=os.environ.get("OBS_BUCKET") or None,
            obs_prefix=(os.environ.get("OBS_PREFIX") or "heatshield/stage09").strip("/"),
            modelarts_project_id=os.environ.get("MODELARTS_PROJECT_ID") or None,
            modelarts_workspace_id=os.environ.get("MODELARTS_WORKSPACE_ID") or None,
            obs_credentials_present=_has_any_env_pair(
                ("OBS_ACCESS_KEY_ID", "OBS_SECRET_ACCESS_KEY"),
                ("HUAWEICLOUD_SDK_AK", "HUAWEICLOUD_SDK_SK"),
                ("HUAWEICLOUD_ACCESS_KEY_ID", "HUAWEICLOUD_SECRET_ACCESS_KEY"),
            ),
            modelarts_credentials_present=(
                _has_env_pair("HUAWEICLOUD_SDK_AK", "HUAWEICLOUD_SDK_SK")
                or _has_env_pair("HUAWEICLOUD_ACCESS_KEY_ID",
                                 "HUAWEICLOUD_SECRET_ACCESS_KEY")
            ),
        )
