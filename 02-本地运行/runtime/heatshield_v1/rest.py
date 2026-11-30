"""Rule-driven rest events and the relative-exposure event ledger."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pandas as pd


SCIENTIFIC_BOUNDARY = (
    "RHES is a relative model-defined exposure proxy. "
    "It is not WBGT, medical risk, or legal compliance evidence."
)


def utc(value: Any) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return ts.tz_convert("UTC")


@dataclass
class RestEvent:
    rest_id: str
    start_time: str
    end_time: str
    duration_minutes: float
    location_node: int
    station_id: str | None
    reason_code: str
    trigger_type: str
    mandatory: bool
    rule_id: str | None
    source: str
    verified: bool
    station_status: str
    recovery_claim: str = "none"

    def to_dict(self) -> dict:
        return {
            "rest_id": self.rest_id,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "duration_minutes": self.duration_minutes,
            "location_node": self.location_node,
            "station_id": self.station_id,
            "reason_code": self.reason_code,
            "trigger_type": self.trigger_type,
            "mandatory": self.mandatory,
            "rule_id": self.rule_id,
            "source": self.source,
            "verified": self.verified,
            "station_status": self.station_status,
            "recovery_claim": self.recovery_claim,
        }


@dataclass
class ExposureLedger:
    """A transparent RHES-minutes ledger; rest never subtracts exposure."""

    events: list[dict] = field(default_factory=list)
    category_minutes: dict[str, float] = field(
        default_factory=lambda: {"TRAVEL": 0.0, "WORK": 0.0, "WAIT": 0.0, "REST": 0.0}
    )
    category_exposure: dict[str, float] = field(
        default_factory=lambda: {"TRAVEL": 0.0, "WORK": 0.0, "WAIT": 0.0, "REST": 0.0}
    )
    missing_rhes_categories: set[str] = field(default_factory=set)

    def add(
        self,
        event_type: str,
        start_time: Any,
        end_time: Any,
        *,
        exposure: float = 0.0,
        rhes_known: bool = True,
        task_id: str | None = None,
        station_id: str | None = None,
        reason_code: str | None = None,
        details: dict | None = None,
    ) -> dict:
        category = str(event_type).upper()
        if category not in self.category_minutes:
            raise ValueError(f"unsupported ledger event type: {event_type}")
        start = utc(start_time)
        end = utc(end_time)
        duration = max(0.0, (end - start).total_seconds() / 60.0)
        value = float(exposure or 0.0)
        self.category_minutes[category] += duration
        self.category_exposure[category] += value
        if not rhes_known and category in {"TRAVEL", "WORK", "WAIT"}:
            self.missing_rhes_categories.add(category)
        event = {
            "event_type": category,
            "start_time": start.isoformat(),
            "end_time": end.isoformat(),
            "duration_minutes": round(duration, 3),
            "relative_exposure_rhes_minutes": round(value, 3),
            "rhes_known": bool(rhes_known),
            "task_id": task_id,
            "station_id": station_id,
            "reason_code": reason_code,
        }
        if details:
            event.update(details)
        self.events.append(event)
        return event

    @property
    def total_exposure(self) -> float:
        return float(sum(self.category_exposure.values()))

    def to_dict(self) -> dict:
        return {
            "events": self.events,
            "category_minutes": {
                k: round(v, 3) for k, v in self.category_minutes.items()
            },
            "category_exposure": {
                k: round(v, 3) for k, v in self.category_exposure.items()
            },
            "relative_exposure_rhes_minutes": round(self.total_exposure, 3),
            "missing_rhes_categories": sorted(self.missing_rhes_categories),
            "recovery_claim": "none",
            "scientific_boundary": SCIENTIFIC_BOUNDARY,
        }


class RestPolicy:
    """Construct RestEvents from a regulation decision and selected station."""

    def __init__(self, default_duration_minutes: float | None = None):
        self.default_duration_minutes = default_duration_minutes

    def duration_from_rule(self, rule) -> float | None:
        if rule is None:
            return self.default_duration_minutes
        value = rule.constraint.get("rest_duration_minutes")
        if value is None:
            return self.default_duration_minutes
        return float(value)

    def create_event(
        self,
        *,
        rest_id: str,
        start_time: Any,
        duration_minutes: float,
        location_node: int,
        station_id: str | None,
        reason_code: str,
        trigger_type: str,
        mandatory: bool,
        rule_id: str | None,
        source: str,
        verified: bool,
        station_status: str,
    ) -> RestEvent:
        if duration_minutes is None or float(duration_minutes) <= 0:
            raise ValueError("a RestEvent requires a positive configured duration")
        start = utc(start_time)
        end = start + pd.Timedelta(minutes=float(duration_minutes))
        return RestEvent(
            rest_id=rest_id,
            start_time=start.isoformat(),
            end_time=end.isoformat(),
            duration_minutes=float(duration_minutes),
            location_node=int(location_node),
            station_id=station_id,
            reason_code=reason_code,
            trigger_type=trigger_type,
            mandatory=bool(mandatory),
            rule_id=rule_id,
            source=source,
            verified=bool(verified),
            station_status=station_status,
        )
