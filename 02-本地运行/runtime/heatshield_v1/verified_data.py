"""Opt-in verified-data profile and snapshot registry for Stage 07C-2.

This module is intentionally separate from the legacy/mock asset resolver.
It never promotes unresolved coordinates, unknown hours, or unknown services
into a route candidate.  The engineering mock remains available through its
original path and aliases.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

from .regulations import RegulationProfile
from .stations import StationRepository


ROOT = Path(__file__).resolve().parents[1]
REGULATION_DIR = ROOT / "data_sources" / "regulations"
STATION_DIR = ROOT / "data_sources" / "stations"

REGULATION_PROFILES = {
    "national_outdoor_heat_v1": REGULATION_DIR / "national_outdoor_heat_v1.yaml",
    "hangzhou_sanitation_heat_v1": REGULATION_DIR / "hangzhou_sanitation_heat_v1.yaml",
    "engineering_mock_v1": ROOT / "demo" / "business_loop" / "mock_regulation_profile.yaml",
    "mock_competition_mechanism_v1": ROOT / "demo" / "business_loop" / "mock_regulation_profile.yaml",
    "mock_regulation_profile.yaml": ROOT / "demo" / "business_loop" / "mock_regulation_profile.yaml",
}

STATION_SNAPSHOTS = {
    "stations_hangzhou_2025_07": STATION_DIR / "stations_hangzhou_2025_07.json",
    "stations_hangzhou_2025_07.json": STATION_DIR / "stations_hangzhou_2025_07.json",
    "stations_hangzhou_2026_07_metadata": STATION_DIR / "stations_hangzhou_2026_07_metadata.json",
    "stations_hangzhou_2026_07_metadata.json": STATION_DIR / "stations_hangzhou_2026_07_metadata.json",
    "stage10_batch3_real_corridor_stations": STATION_DIR / "stage10_batch3_real_corridor_stations.json",
    "stage10_batch3_real_corridor_stations.json": STATION_DIR / "stage10_batch3_real_corridor_stations.json",
    "mock_stations": ROOT / "demo" / "business_loop" / "mock_stations.json",
    "mock_stations.json": ROOT / "demo" / "business_loop" / "mock_stations.json",
}


def _resolve(mapping: dict[str, Path], value: str | Path | None, kind: str) -> Path:
    if value is None:
        raise ValueError(f"{kind} profile/snapshot is required")
    if isinstance(value, Path):
        path = value
    else:
        path = mapping.get(value)
        if path is None:
            raise ValueError(f"unknown {kind} {value!r}")
    path = path.resolve()
    if not path.is_file():
        raise FileNotFoundError(f"{kind} asset is unavailable: {path}")
    return path


def regulation_path(value: str | Path | None) -> Path:
    return _resolve(REGULATION_PROFILES, value, "regulation")


def station_snapshot_path(value: str | Path | None) -> Path:
    return _resolve(STATION_SNAPSHOTS, value, "station")


def load_regulation_profile(value: str | Path) -> RegulationProfile:
    path = regulation_path(value)
    profile = RegulationProfile.from_path(path)
    parent_id = getattr(profile, "parent_profile_id", None)
    if parent_id:
        parent = load_regulation_profile(parent_id)
        inherited = tuple(parent.rules) + tuple(profile.rules)
        notes = profile.notes
        if parent.profile_id not in notes:
            notes = f"Inherits verified rules from {parent.profile_id}. {notes}".strip()
        profile = replace(profile, rules=inherited, notes=notes)
    return profile


def load_station_snapshot(value: str | Path) -> StationRepository:
    return StationRepository.from_path(station_snapshot_path(value))


def load_station_metadata(value: str | Path) -> dict[str, Any]:
    path = station_snapshot_path(value)
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and "records" in raw:
        return {
            key: raw.get(key)
            for key in (
                "snapshot_id", "snapshot_date", "source_date", "retrieved_at",
                "reported_station_count", "records_present", "pending_structured_records",
                "missing_records_count", "structured_completeness", "source", "source_title",
                "source_publisher", "source_type", "source_url", "source_hash",
            )
        }
    return raw


def competition_validation_status(
    profile: RegulationProfile,
    station_repository: StationRepository,
    *,
    weather_input_verified: bool = False,
) -> str:
    """Return a provenance-derived status, never a frontend label."""
    if not profile.verified or profile.profile_kind == "SIMULATED":
        return "ENGINEERING_SIMULATION"
    if not weather_input_verified:
        return "INPUT_PROVENANCE_INCOMPLETE"
    metadata = station_repository.to_dict()
    if metadata.get("snapshot_id") is None:
        return "VERIFIED_RULES_ONLY"
    if metadata.get("verified_coordinate_count", 0) == 0:
        return "VERIFIED_RULES_REAL_STATION_IDENTITY"
    # A single verified coordinate is not enough to claim that the real
    # station layer can route.  The validator owns this aggregate because it
    # also checks reachability and coordinate status; until it reports at
    # least one routable record, this remains an identity/address dataset.
    if metadata.get("routable_real_count", 0) <= 0:
        return "VERIFIED_RULES_REAL_STATION_IDENTITY"
    if metadata.get("verified_coordinate_count", 0) < metadata.get("records_present", 0):
        return "VERIFIED_RULES_VERIFIED_STATION_ROUTE"
    return "VERIFIED_RULES_VERIFIED_STATION_ROUTE"
