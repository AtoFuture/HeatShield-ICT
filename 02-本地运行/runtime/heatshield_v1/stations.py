"""Graph-routed station entities and deterministic top-k selection."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd


@dataclass
class Station:
    station_id: str
    name: str
    lat: float | None
    lon: float | None
    address: str | None
    district: str | None
    opening_hours: dict[str, Any] | None
    services: list[str]
    source: str
    source_date: str | None
    verified: bool
    competition_claim_allowed: bool
    district_source: str | None = None
    district_status: str | None = None
    coordinate_status: str = "SIMULATED"
    verified_name: bool = False
    verified_address: bool = False
    verified_coordinate: bool = False
    verified_hours: bool = False
    verified_services: bool = False
    source_snapshot_id: str | None = None
    source_record_id: str | None = None
    hours_source_level: str | None = None
    service_flags: dict[str, bool | None] | None = None
    status: str = "unknown"
    graph_node: int | None = None
    snap_distance_m: float | None = None
    source_url: str | None = None
    source_snapshot_date: str | None = None
    provider: str | None = None
    provider_coordinate_crs: str | None = None
    routing_coordinate_crs: str | None = None
    source_identifier: str | None = None
    verification_status: str | None = None
    provenance_marker: str | None = None
    service_verification: str | None = None
    service_evidence: dict[str, Any] | None = None
    distance_from_route_m: float | None = None
    distance_from_shortest_route_m: float | None = None
    route_snap_success: bool | None = None
    route_snap_distance_m: float | None = None
    route_snap_node: int | None = None
    retrieved_at: str | None = None
    verified_at: str | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Station":
        raw_source = raw.get("source")
        source = str(raw_source).strip() if raw_source not in (None, "") else "UNKNOWN"
        status = str(raw.get("status", "unknown"))
        source_services = raw.get("services") or []
        if isinstance(source_services, dict):
            service_flags = {
                str(key): (None if value is None else bool(value))
                for key, value in source_services.items()
            }
            services = [key for key, value in service_flags.items() if value is True]
        else:
            services = [str(x) for x in source_services]
            service_flags = {key: True for key in services}
        coordinate_status = str(
            raw.get("coordinate_status")
            or raw.get("record_status")
            or (
                "SIMULATED"
                if source.startswith("SIMULATED") or status == "mock"
                else "VERIFIED" if raw.get("verified_coordinate", raw.get("verified", False))
                else "UNRESOLVED"
            )
        ).upper()
        lat = raw.get("lat", raw.get("latitude"))
        lon = raw.get("lon", raw.get("longitude"))
        return cls(
            station_id=str(raw["station_id"]),
            name=str(raw.get("name", raw.get("official_name", raw["station_id"]))),
            lat=float(lat) if lat is not None else None,
            lon=float(lon) if lon is not None else None,
            address=raw.get("address", raw.get("original_address")),
            district=raw.get("district"),
            district_source=raw.get("district_source"),
            district_status=raw.get("district_status"),
            opening_hours=raw.get("opening_hours"),
            services=services,
            source=source,
            source_date=raw.get("source_date", raw.get("source_snapshot_date")),
            verified=bool(raw.get(
                "verified",
                raw.get("verified_name", False)
                and raw.get("verified_address", False)
                and raw.get("verified_coordinate", False)
                and raw.get("verified_hours", False)
                and raw.get("verified_services", False),
            )),
            competition_claim_allowed=bool(
                raw.get("competition_claim_allowed", False)
            ),
            coordinate_status=coordinate_status,
            verified_name=bool(raw.get("verified_name", raw.get("verified", False))),
            verified_address=bool(raw.get("verified_address", raw.get("verified", False))),
            verified_coordinate=bool(raw.get("verified_coordinate", raw.get("verified", False))),
            verified_hours=bool(raw.get("verified_hours", raw.get("verified", False))),
            verified_services=bool(raw.get("verified_services", raw.get("verified", False))),
            source_snapshot_id=raw.get("source_snapshot_id"),
            source_record_id=raw.get("source_record_id"),
            hours_source_level=(raw.get("opening_hours") or {}).get("source_level")
            if isinstance(raw.get("opening_hours"), dict) else None,
            service_flags=service_flags,
            status=status,
            source_url=raw.get("source_url"),
            source_snapshot_date=raw.get("source_snapshot_date", raw.get("source_date")),
            provider=raw.get("provider"),
            provider_coordinate_crs=raw.get("provider_coordinate_crs"),
            routing_coordinate_crs=raw.get("routing_coordinate_crs"),
            source_identifier=raw.get("source_identifier", raw.get("provider_result_id")),
            verification_status=raw.get("verification_status", raw.get("status")),
            provenance_marker=raw.get("provenance_marker"),
            service_verification=raw.get("service_verification"),
            service_evidence=raw.get("service_evidence"),
            distance_from_route_m=(
                float(raw["distance_from_route_m"])
                if raw.get("distance_from_route_m") is not None else None
            ),
            distance_from_shortest_route_m=(
                float(raw["distance_from_shortest_route_m"])
                if raw.get("distance_from_shortest_route_m") is not None else None
            ),
            route_snap_success=raw.get("route_snap_success"),
            route_snap_distance_m=(
                float(raw["route_snap_distance_m"])
                if raw.get("route_snap_distance_m") is not None else None
            ),
            route_snap_node=(
                int(raw["route_snap_node"])
                if raw.get("route_snap_node") is not None else None
            ),
            retrieved_at=raw.get("retrieved_at", raw.get("retrieved_at_utc")),
            verified_at=raw.get("verified_at", raw.get("verified_at_utc")),
        )

    def to_dict(self) -> dict:
        return {
            "station_id": self.station_id,
            "name": self.name,
            "official_name": self.name,
            "lat": self.lat,
            "lon": self.lon,
            "latitude": self.lat,
            "longitude": self.lon,
            "address": self.address,
            "original_address": self.address,
            "district": self.district,
            "district_source": self.district_source,
            "district_status": self.district_status,
            "opening_hours": self.opening_hours,
            "hours_source_level": self.hours_source_level,
            "services": self.service_flags if self.service_flags is not None else self.services,
            "source": self.source,
            "source_url": self.source_url,
            "source_date": self.source_date,
            "source_snapshot_date": self.source_snapshot_date,
            "verified": self.verified,
            "verified_name": self.verified_name,
            "verified_address": self.verified_address,
            "verified_coordinate": self.verified_coordinate,
            "verified_hours": self.verified_hours,
            "verified_services": self.verified_services,
            "coordinate_status": self.coordinate_status,
            "source_snapshot_id": self.source_snapshot_id,
            "source_record_id": self.source_record_id,
            "competition_claim_allowed": self.competition_claim_allowed,
            "status": self.status,
            "graph_node": self.graph_node,
            "snap_distance_m": self.snap_distance_m,
            "provider": self.provider,
            "provider_coordinate_crs": self.provider_coordinate_crs,
            "routing_coordinate_crs": self.routing_coordinate_crs,
            "source_identifier": self.source_identifier,
            "verification_status": self.verification_status or self.coordinate_status,
            "provenance_marker": self.provenance_marker,
            "service_verification": self.service_verification,
            "service_evidence": self.service_evidence,
            "distance_from_route_m": self.distance_from_route_m,
            "distance_from_shortest_route_m": self.distance_from_shortest_route_m,
            "route_snap_success": self.route_snap_success,
            "route_snap_distance_m": self.route_snap_distance_m or self.snap_distance_m,
            "route_snap_node": self.route_snap_node or self.graph_node,
            "retrieved_at": self.retrieved_at,
            "verified_at": self.verified_at,
        }


class StationRepository:
    def __init__(self, stations: list[Station], metadata: dict[str, Any] | None = None):
        self.stations = stations
        self.metadata = metadata or {}

    @classmethod
    def from_path(cls, path: str | Path) -> "StationRepository":
        p = Path(path)
        raw = json.loads(p.read_text(encoding="utf-8"))
        # Keep metadata-only snapshots usable as first-class provenance
        # objects.  The 2026 public announcement reports 265 stations but
        # this workspace intentionally carries only the 263 structured
        # records from the 2025 table; it must not collapse to zero counts in
        # the API merely because no coordinates/records were added.
        metadata = (
            raw if isinstance(raw, dict)
            and ("records" in raw or "record_status" in raw or "snapshot_id" in raw)
            else {}
        )
        if raw.get("type") == "FeatureCollection":
            rows = []
            for feature in raw.get("features", []):
                props = dict(feature.get("properties") or {})
                coords = feature.get("geometry", {}).get("coordinates") or []
                props.setdefault("lon", coords[0])
                props.setdefault("lat", coords[1])
                rows.append(props)
        else:
            rows = raw.get("records", raw.get("stations", raw if isinstance(raw, list) else []))
        return cls([Station.from_dict(row) for row in rows], metadata=metadata)

    def to_dict(self) -> dict:
        coordinate_counts = {
            status: sum(station.coordinate_status == status for station in self.stations)
            for status in (
                "VERIFIED", "VERIFIED_LOCATION", "CANONICAL_LOCATION",
                "SERVICE_VERIFIED", "PROBABLE", "UNRESOLVED", "REJECTED", "SIMULATED",
            )
        }
        real_stations = [
            station for station in self.stations
            if station.source and not station.source.startswith("SIMULATED")
        ]
        return {
            "source": (
                "SIMULATED"
                if any(station.source.startswith("SIMULATED") for station in self.stations)
                else "VERIFIED_DATA_SNAPSHOT"
            ),
            "snapshot_id": self.metadata.get("snapshot_id"),
            "reported_station_count": self.metadata.get("reported_station_count", len(self.stations)),
            "records_present": self.metadata.get("records_present", len(self.stations)),
            "structured_completeness": self.metadata.get("structured_completeness"),
            "verified": bool(self.stations) and all(station.verified for station in self.stations),
            "records_total": len(self.stations),
            "verified_coordinate_count": sum(
                coordinate_counts.get(status, 0)
                for status in ("VERIFIED", "VERIFIED_LOCATION", "CANONICAL_LOCATION", "SERVICE_VERIFIED")
            ),
            "probable_coordinate_count": coordinate_counts["PROBABLE"],
            "unresolved_coordinate_count": coordinate_counts["UNRESOLVED"],
            "rejected_coordinate_count": coordinate_counts["REJECTED"],
            "routable_real_count": sum(
                station.coordinate_status in {
                    "VERIFIED", "VERIFIED_LOCATION", "CANONICAL_LOCATION",
                    "SERVICE_VERIFIED", "PROBABLE",
                }
                for station in real_stations
            ),
            "coordinate_status_counts": coordinate_counts,
            "stations": [station.to_dict() for station in self.stations],
        }


def _is_open(station: Station, at_utc: Any, timezone: str = "Asia/Shanghai") -> bool:
    hours = station.opening_hours
    if not hours:
        return False
    local = pd.Timestamp(at_utc)
    if local.tzinfo is None:
        local = local.tz_localize("UTC")
    local = local.tz_convert(timezone)
    spec = hours.get(local.day_name().lower()) or hours.get("default")
    if not spec:
        return False
    if isinstance(spec, str):
        spec = [spec]
    minute = local.hour * 60 + local.minute
    for window in spec:
        start, end = window.split("-")
        sh, sm = [int(x) for x in start.split(":")]
        eh, em = [int(x) for x in end.split(":")]
        s = sh * 60 + sm
        e = 24 * 60 if eh == 24 and em == 0 else eh * 60 + em
        if s <= minute < e or (e == 0 and minute >= s):
            return True
    return False


class StationSelector:
    def __init__(
        self,
        solver,
        repository: StationRepository,
        *,
        max_snap_distance_m: float = 60.0,
        top_k: int = 3,
        timezone: str = "Asia/Shanghai",
        competition_facing: bool = False,
    ):
        self.solver = solver
        self.repository = repository
        self.max_snap_distance_m = float(max_snap_distance_m)
        self.top_k = max(1, int(top_k))
        self.timezone = timezone
        self.competition_facing = bool(competition_facing)
        self._snap_all()

    def _snap_all(self) -> None:
        for station in self.repository.stations:
            if station.lat is None or station.lon is None:
                station.graph_node = None
                station.snap_distance_m = None
                if not station.source.startswith("SIMULATED"):
                    station.status = "unresolved"
                continue
            node, distance = self.solver.graph.nearest_node(station.lon, station.lat)
            station.graph_node = int(node)
            station.snap_distance_m = float(distance)
            if distance > self.max_snap_distance_m:
                station.status = "unreachable"

    def _eligible(
        self,
        station: Station,
        at_utc: Any,
        required_services: set[str],
    ) -> tuple[bool, str]:
        if not station.source.startswith("SIMULATED"):
            allowed = {"VERIFIED"} if self.competition_facing else {"VERIFIED", "PROBABLE"}
            if station.coordinate_status not in allowed:
                return False, "STATION_COORDINATE_UNVERIFIED"
            if not station.verified_hours:
                return False, "STATION_HOURS_UNVERIFIED"
        if station.status in {"closed", "unreachable"}:
            return False, f"STATION_{station.status.upper()}"
        if station.graph_node is None:
            return False, "STATION_SNAP_FAILED"
        if station.snap_distance_m is None or station.snap_distance_m > self.max_snap_distance_m:
            return False, "STATION_SNAP_FAILED"
        if required_services and not required_services.issubset(set(station.services)):
            return False, "STATION_SERVICE_MISSING"
        if not _is_open(station, at_utc, self.timezone):
            return False, "STATION_CLOSED"
        return True, "ELIGIBLE"

    def select(
        self,
        *,
        current_node: int,
        current_time: Any,
        next_tasks: list[dict],
        lambda_heat: float,
        rest_duration_minutes: float,
        required_services: set[str] | None = None,
    ) -> dict:
        required = set(required_services or set())
        candidates = []
        rejected = []
        for station in self.repository.stations:
            eligible, reason = self._eligible(station, current_time, required)
            if not eligible:
                rejected.append({
                    "station_id": station.station_id,
                    "reason_code": reason,
                    "snap_distance_m": station.snap_distance_m,
                })
                continue
            leg = self.solver._leg(
                current_node,
                station.graph_node,
                current_time,
                lambda_heat,
            )
            if not leg.get("found"):
                rejected.append({
                    "station_id": station.station_id,
                    "reason_code": "STATION_UNREACHABLE",
                    "snap_distance_m": station.snap_distance_m,
                })
                continue
            arrival = pd.Timestamp(leg["arrival_utc"])
            after_rest = arrival + pd.Timedelta(minutes=float(rest_duration_minutes))
            next_options = []
            for task in next_tasks[: self.top_k]:
                following = self.solver._leg(
                    station.graph_node,
                    task["node"],
                    after_rest,
                    lambda_heat,
                )
                if following.get("found"):
                    next_options.append(following)
            if next_tasks and not next_options:
                rejected.append({
                    "station_id": station.station_id,
                    "reason_code": "STATION_NEXT_TASK_UNREACHABLE",
                    "snap_distance_m": station.snap_distance_m,
                })
                continue
            following = min(
                next_options,
                key=lambda item: (
                    item["travel_minutes"],
                    item["exposure_rhes_minutes"],
                ),
                default={"travel_minutes": 0.0, "exposure_rhes_minutes": 0.0},
            )
            score = (
                float(leg["travel_minutes"])
                + float(rest_duration_minutes)
                + float(following["travel_minutes"])
                + 0.05 * (
                    float(leg["exposure_rhes_minutes"])
                    + float(following["exposure_rhes_minutes"])
                )
            )
            candidates.append({
                "station": station,
                "route_to_station": leg,
                "next_route": following,
                "score": score,
                "reason_code": "STATION_SELECTED",
            })
        candidates.sort(key=lambda x: (x["score"], x["station"].station_id))
        if not candidates:
            return {
                "selected": None,
                "candidates": [],
                "rejected": rejected,
                "reason_code": "STATION_UNAVAILABLE",
            }
        selected = candidates[0]
        station = selected["station"]
        return {
            "selected": {
                "station": station.to_dict(),
                "route_to_station": selected["route_to_station"],
                "next_route": selected["next_route"],
                "score": round(float(selected["score"]), 4),
                "reason_code": "STATION_SELECTED",
            },
            "candidates": [
                {
                    "station": item["station"].to_dict(),
                    "score": round(float(item["score"]), 4),
                }
                for item in candidates
            ],
            "rejected": rejected,
            "reason_code": "STATION_SELECTED",
        }
