"""Configurable regulation decisions for the Stage 07B business loop.

The engine is deliberately independent from routing and model code.  A rule
can be executable for engineering validation while still being explicitly
unverified.  RHES is never interpreted as a legal or medical threshold here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import yaml


SCIENTIFIC_BOUNDARY = (
    "RHES is a relative model-defined exposure proxy. "
    "It is not WBGT, medical risk, or legal compliance evidence."
)


def _utc(value: Any) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return ts.tz_convert("UTC")


def _hm(value: str) -> tuple[int, int]:
    h, m = str(value).split(":")[:2]
    hh, mm = int(h), int(m)
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"invalid HH:MM value: {value!r}")
    return hh, mm


def _temperature_band(rule: "RegulationRule") -> dict[str, Any] | None:
    band = rule.condition.get("temperature_band")
    if band is not None:
        return dict(band)
    if rule.temperature_min is not None or rule.temperature_max is not None:
        return {
            "min_c": rule.temperature_min,
            "min_inclusive": True,
            "max_c": rule.temperature_max,
            "max_inclusive": False,
        }
    return None


def _temperature_matches(rule: "RegulationRule", context: dict[str, Any]) -> bool | None:
    band = _temperature_band(rule)
    if not band:
        return True
    value = context.get("daily_max_temperature_c")
    if value is None:
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    lower = band.get("min_c")
    upper = band.get("max_c")
    lower_ok = lower is None or (value >= float(lower) if band.get("min_inclusive", True) else value > float(lower))
    upper_ok = upper is None or (value <= float(upper) if band.get("max_inclusive", True) else value < float(upper))
    return bool(lower_ok and upper_ok)


def _scope_matches(rule: "RegulationRule", context: dict[str, Any]) -> bool | None:
    scope = dict(rule.condition.get("scope") or {})
    if not scope:
        return True
    if scope.get("event_type"):
        event_type = context.get("event_type", "work")
        if event_type != scope["event_type"]:
            return False
    if scope.get("sector"):
        if context.get("sector") is None:
            return None
        if context.get("sector") != scope["sector"]:
            return False
    if scope.get("work_mode"):
        if context.get("work_mode") is None:
            return None
        if context.get("work_mode") != scope["work_mode"]:
            return False
    if scope.get("outdoor") is True:
        if context.get("outdoor") is None:
            return None
        if context.get("outdoor") is not True:
            return False
    return True


def _shift_end_timestamp(value: Any, start: pd.Timestamp, timezone: str) -> pd.Timestamp | None:
    if value is None:
        return None
    try:
        text = str(value)
        if ":" in text and "T" not in text and "-" not in text:
            hh, mm = _hm(text)
            local_start = start.tz_convert(timezone)
            local = datetime.combine(local_start.date(), time(hh, mm))
            return pd.Timestamp(local, tz=timezone).tz_convert("UTC")
        return _utc(value)
    except (TypeError, ValueError):
        return None


def _local_window_overlap(
    start: pd.Timestamp,
    end: pd.Timestamp,
    start_hm: str,
    end_hm: str,
    timezone: str,
) -> bool:
    """Return whether [start, end) overlaps a local wall-clock window."""
    tz = ZoneInfo(timezone)
    local = start.tz_convert(tz).date()
    sh, sm = _hm(start_hm)
    eh, em = _hm(end_hm)
    for offset in range(-1, 3):
        day = local + timedelta(days=offset)
        ws = pd.Timestamp(datetime.combine(day, time(sh, sm)), tz=tz).tz_convert("UTC")
        we_day = day + timedelta(days=1) if (eh, em) <= (sh, sm) else day
        we = pd.Timestamp(datetime.combine(we_day, time(eh, em)), tz=tz).tz_convert("UTC")
        if start < we and end > ws:
            return True
    return False


@dataclass(frozen=True)
class RegulationViolation:
    rule_id: str
    rule_type: str
    task_id: str | None
    severity: str
    message: str
    citation: str
    at_time: str

    def to_dict(self) -> dict:
        return {
            "rule_id": self.rule_id,
            "rule_type": self.rule_type,
            "task_id": self.task_id,
            "severity": self.severity,
            "message": self.message,
            "citation": self.citation,
            "at_time": self.at_time,
        }


@dataclass(frozen=True)
class RegulationRule:
    rule_id: str
    rule_type: str
    source: str
    citation: str
    jurisdiction: str
    effective_date: str | None
    verified: bool
    condition: dict[str, Any] = field(default_factory=dict)
    constraint: dict[str, Any] = field(default_factory=dict)
    severity: str = "hard"
    notes: str = ""
    enabled: bool = True
    precedence: int = 0
    title: str = ""
    sector: str | None = None
    threshold_source: str = "DAILY_MAX_TEMPERATURE"
    temperature_min: float | None = None
    temperature_max: float | None = None
    time_window: dict[str, Any] | None = None
    max_daily_minutes: int | None = None
    max_continuous_minutes: int | None = None
    overtime_allowed: bool | None = None
    hard_constraint: bool = True
    exception: Any = None
    publisher: str | None = None
    document_title: str | None = None
    document_number: str | None = None
    publication_date: str | None = None
    retrieved_at: str | None = None
    source_snapshot_id: str | None = None
    trust_level: str = "UNKNOWN"
    competition_claim_allowed: bool | dict[str, Any] = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RegulationRule":
        constraint = raw.get("constraint") or raw.get("parameters") or {}
        return cls(
            rule_id=str(raw["rule_id"]),
            rule_type=str(raw.get("rule_type") or raw.get("kind", "")).upper(),
            source=str(raw.get("source", "UNKNOWN")),
            citation=str(raw.get("source_url") or raw.get("citation", "")),
            jurisdiction=str(raw.get("jurisdiction", "")),
            effective_date=raw.get("effective_date"),
            verified=bool(raw.get("verified", False)),
            condition=dict(raw.get("condition") or {}),
            constraint=dict(constraint),
            severity=str(raw.get("severity", "hard")).lower(),
            notes=str(raw.get("notes", "")),
            enabled=bool(raw.get("enabled", True)),
            precedence=int(raw.get("precedence", 0)),
            title=str(raw.get("title", "")),
            sector=raw.get("sector"),
            threshold_source=str(raw.get("threshold_source", "DAILY_MAX_TEMPERATURE")),
            temperature_min=raw.get("temperature_min"),
            temperature_max=raw.get("temperature_max"),
            time_window=raw.get("time_window"),
            max_daily_minutes=raw.get("max_daily_minutes"),
            max_continuous_minutes=raw.get("max_continuous_minutes"),
            overtime_allowed=raw.get("overtime_allowed"),
            hard_constraint=bool(raw.get("hard_constraint", str(raw.get("severity", "hard")).lower() == "hard")),
            exception=raw.get("exception"),
            publisher=raw.get("publisher"),
            document_title=raw.get("document_title"),
            document_number=raw.get("document_number"),
            publication_date=raw.get("publication_date"),
            retrieved_at=raw.get("retrieved_at"),
            source_snapshot_id=raw.get("source_snapshot_id"),
            trust_level=str(raw.get("trust_level", "SIMULATED" if not raw.get("verified", False) else "UNKNOWN")),
            competition_claim_allowed=raw.get("competition_claim_allowed", False),
        )

    def to_dict(self) -> dict:
        return {
            "rule_id": self.rule_id,
            "rule_type": self.rule_type,
            "source": self.source,
            "citation": self.citation,
            "jurisdiction": self.jurisdiction,
            "effective_date": self.effective_date,
            "verified": self.verified,
            "condition": self.condition,
            "constraint": self.constraint,
            "severity": self.severity,
            "notes": self.notes,
            "enabled": self.enabled,
            "precedence": self.precedence,
            "title": self.title,
            "sector": self.sector,
            "threshold_source": self.threshold_source,
            "temperature_min": self.temperature_min,
            "temperature_max": self.temperature_max,
            "time_window": self.time_window,
            "max_daily_minutes": self.max_daily_minutes,
            "max_continuous_minutes": self.max_continuous_minutes,
            "overtime_allowed": self.overtime_allowed,
            "hard_constraint": self.hard_constraint,
            "exception": self.exception,
            "publisher": self.publisher,
            "document_title": self.document_title,
            "document_number": self.document_number,
            "publication_date": self.publication_date,
            "retrieved_at": self.retrieved_at,
            "source_snapshot_id": self.source_snapshot_id,
            "trust_level": self.trust_level,
            "competition_claim_allowed": self.competition_claim_allowed,
        }


@dataclass(frozen=True)
class RegulationProfile:
    profile_id: str
    jurisdiction: str
    source: str
    source_url: str | None
    effective_date: str | None
    verified: bool
    competition_claim_allowed: bool
    profile_kind: str
    rules: tuple[RegulationRule, ...]
    notes: str = ""
    trust_level: str = "UNKNOWN"
    source_snapshot_id: str | None = None
    publication_date: str | None = None
    retrieved_at: str | None = None
    parent_profile_id: str | None = None
    weather_input_requirement: str | None = None
    rest_duration_minutes: float | None = None
    rest_duration_source: str | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RegulationProfile":
        rules = tuple(
            RegulationRule.from_dict(item) for item in (raw.get("rules") or [])
        )
        return cls(
            profile_id=str(raw["profile_id"]),
            jurisdiction=str(raw.get("jurisdiction", "")),
            source=str(raw.get("source", "UNKNOWN")),
            source_url=raw.get("source_url"),
            effective_date=raw.get("effective_date"),
            verified=bool(raw.get("verified", False)),
            competition_claim_allowed=bool(raw.get("competition_claim_allowed", False)),
            profile_kind=str(raw.get("profile_kind", "unknown")),
            rules=rules,
            notes=str(raw.get("notes", "")),
            trust_level=str(raw.get("trust_level", raw.get("profile_kind", "UNKNOWN"))),
            source_snapshot_id=raw.get("source_snapshot_id"),
            publication_date=raw.get("publication_date"),
            retrieved_at=raw.get("retrieved_at"),
            parent_profile_id=raw.get("parent_profile_id"),
            weather_input_requirement=raw.get("weather_input_requirement"),
            rest_duration_minutes=raw.get("rest_duration_minutes"),
            rest_duration_source=raw.get("rest_duration_source"),
        )

    @classmethod
    def from_path(cls, path: str | Path) -> "RegulationProfile":
        p = Path(path)
        with p.open(encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
        return cls.from_dict(raw)

    def to_dict(self) -> dict:
        return {
            "profile_id": self.profile_id,
            "jurisdiction": self.jurisdiction,
            "source": self.source,
            "source_url": self.source_url,
            "effective_date": self.effective_date,
            "verified": self.verified,
            "competition_claim_allowed": self.competition_claim_allowed,
            "profile_kind": self.profile_kind,
            "rules": [rule.to_dict() for rule in self.rules],
            "notes": self.notes,
            "trust_level": self.trust_level,
            "source_snapshot_id": self.source_snapshot_id,
            "publication_date": self.publication_date,
            "retrieved_at": self.retrieved_at,
            "parent_profile_id": self.parent_profile_id,
            "weather_input_requirement": self.weather_input_requirement,
            "rest_duration_minutes": self.rest_duration_minutes,
            "rest_duration_source": self.rest_duration_source,
        }


@dataclass
class RegulationDecision:
    status: str
    reason_code: str
    message: str
    evaluated_at: str
    task_id: str | None
    profile_id: str
    profile_kind: str
    regulation_verified: bool
    competition_claim_allowed: bool
    rule_ids: list[str] = field(default_factory=list)
    violations: list[RegulationViolation] = field(default_factory=list)
    unknown_inputs: list[str] = field(default_factory=list)
    verification_status: str = "NOT_ASSERTED"
    weather_input_verified: bool = False
    daily_max_temperature_c: float | None = None

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "reason_code": self.reason_code,
            "message": self.message,
            "evaluated_at": self.evaluated_at,
            "task_id": self.task_id,
            "profile_id": self.profile_id,
            "profile_kind": self.profile_kind,
            "regulation_verified": self.regulation_verified,
            "competition_claim_allowed": self.competition_claim_allowed,
            "rule_ids": self.rule_ids,
            "violations": [v.to_dict() for v in self.violations],
            "unknown_inputs": self.unknown_inputs,
            "verification_status": self.verification_status,
            "weather_input_verified": self.weather_input_verified,
            "daily_max_temperature_c": self.daily_max_temperature_c,
        }


class RegulationEngine:
    """Evaluate configured rules in explicit precedence order.

    Simulated profiles are executable for the engineering demo, but their
    verification state is carried into every decision and API response.
    """

    def __init__(
        self,
        profile: RegulationProfile | dict[str, Any] | str | Path,
        *,
        allow_simulated: bool = True,
        timezone: str = "Asia/Shanghai",
    ):
        if isinstance(profile, (str, Path)):
            profile = RegulationProfile.from_path(profile)
        elif isinstance(profile, dict):
            profile = RegulationProfile.from_dict(profile)
        self.profile = profile
        self.allow_simulated = allow_simulated
        self.timezone = timezone

    def _base(self, context: dict[str, Any]) -> RegulationDecision:
        weather_verified = bool(context.get("weather_input_verified", False))
        if self.profile.verified and not weather_verified:
            verification_status = "RULE_VERIFIED_INPUT_UNVERIFIED"
        elif self.profile.verified:
            verification_status = "RULE_AND_INPUT_VERIFIED"
        else:
            verification_status = "SIMULATED_PROFILE"
        if not self.profile.rules:
            return RegulationDecision(
                status="UNCONFIGURED",
                reason_code="REGULATION_UNCONFIGURED",
                message="The regulation profile has no executable rules.",
                evaluated_at=_utc(context["start_time"]).isoformat(),
                task_id=context.get("task_id"),
                profile_id=self.profile.profile_id,
                profile_kind=self.profile.profile_kind,
                regulation_verified=self.profile.verified,
                competition_claim_allowed=self.profile.competition_claim_allowed,
                unknown_inputs=["rules"],
                verification_status=verification_status,
                weather_input_verified=weather_verified,
                daily_max_temperature_c=context.get("daily_max_temperature_c"),
            )
        return RegulationDecision(
            status="ALLOWED",
            reason_code="REGULATION_ALLOWED",
            message="No configured rule blocks the proposed event.",
            evaluated_at=_utc(context["start_time"]).isoformat(),
            task_id=context.get("task_id"),
            profile_id=self.profile.profile_id,
            profile_kind=self.profile.profile_kind,
            regulation_verified=self.profile.verified,
            competition_claim_allowed=self.profile.competition_claim_allowed,
            verification_status=verification_status,
            weather_input_verified=weather_verified,
            daily_max_temperature_c=context.get("daily_max_temperature_c"),
        )

    def evaluate(self, context: dict[str, Any]) -> RegulationDecision:
        """Evaluate one proposed event.

        Context fields are start_time, end_time, event_type, task_id,
        continuous_work_minutes, daily_work_minutes, and station_required.
        """
        start = _utc(context["start_time"])
        end = _utc(context.get("end_time", start))
        if end < start:
            return RegulationDecision(
                status="UNCONFIGURED",
                reason_code="REGULATION_INPUT_INVALID",
                message="Event end is earlier than event start.",
                evaluated_at=start.isoformat(),
                task_id=context.get("task_id"),
                profile_id=self.profile.profile_id,
                profile_kind=self.profile.profile_kind,
                regulation_verified=self.profile.verified,
                competition_claim_allowed=self.profile.competition_claim_allowed,
                unknown_inputs=["end_time"],
                verification_status=(
                    "RULE_VERIFIED_INPUT_UNVERIFIED"
                    if self.profile.verified and not context.get("weather_input_verified", False)
                    else "NOT_ASSERTED"
                ),
                weather_input_verified=bool(context.get("weather_input_verified", False)),
                daily_max_temperature_c=context.get("daily_max_temperature_c"),
            )

        decision = self._base({**context, "start_time": start})
        ordered = sorted(
            (r for r in self.profile.rules if r.enabled),
            key=lambda r: (-r.precedence, r.rule_id),
        )
        for rule in ordered:
            if not rule.verified and not self.allow_simulated:
                decision.unknown_inputs.append(rule.rule_id)
                continue
            scope_match = _scope_matches(rule, context)
            if scope_match is None:
                decision.unknown_inputs.append(f"{rule.rule_id}.scope")
                continue
            if not scope_match:
                continue
            temperature_match = _temperature_matches(rule, context)
            if temperature_match is None:
                decision.unknown_inputs.append(f"{rule.rule_id}.daily_max_temperature_c")
                continue
            if not temperature_match:
                continue
            rt = rule.rule_type
            violation = None
            if rt == "OUTDOOR_WORK_STOP":
                if context.get("event_type", "work") != "work":
                    continue
                if context.get("emergency_exception_claimed") and not context.get("emergency_exception_authorized"):
                    decision.status = "UNRESOLVED_INPUT"
                    decision.reason_code = "EXCEPTION_AUTHORIZATION_REQUIRED"
                    decision.message = "An emergency exception was claimed but not explicitly authorized."
                    decision.unknown_inputs.append(f"{rule.rule_id}.emergency_exception_authorized")
                    continue
                violation = RegulationViolation(
                    rule.rule_id,
                    rt,
                    context.get("task_id"),
                    "hard",
                    "The proposed outdoor work is blocked by the verified daily-temperature rule.",
                    rule.citation,
                    start.isoformat(),
                )
                decision.status = "BLOCKED"
                decision.reason_code = "REGULATION_BLOCK"
                decision.message = violation.message
            elif rt == "PROHIBITED_WORK_WINDOW":
                if context.get("event_type", "work") != "work":
                    continue
                windows = rule.condition.get("windows") or rule.constraint.get("windows") or []
                if rule.constraint.get("requires_peak_temperature_window"):
                    supplied = context.get("peak_temperature_window")
                    if not supplied:
                        decision.status = "UNRESOLVED_INPUT"
                        decision.reason_code = "UNRESOLVED_INPUT"
                        decision.message = (
                            "The authoritative hottest three-hour window was not supplied; "
                            "the system will not guess a clock interval."
                        )
                        decision.unknown_inputs.append("authoritative_peak_temperature_window")
                        continue
                    windows = supplied if isinstance(supplied, list) else [supplied]
                for window in windows:
                    if _local_window_overlap(
                        start,
                        end,
                        window["start"],
                        window["end"],
                        window.get("timezone", self.timezone),
                    ):
                        violation = RegulationViolation(
                            rule.rule_id,
                            rt,
                            context.get("task_id"),
                            "hard",
                            "The proposed work interval overlaps a configured "
                            "simulated prohibited window.",
                            rule.citation,
                            start.isoformat(),
                        )
                        decision.status = "BLOCKED"
                        decision.reason_code = "REGULATION_BLOCK"
                        decision.message = violation.message
            elif rt == "MAX_CONTINUOUS_WORK":
                maximum = rule.constraint.get("max_minutes")
                current = float(context.get("continuous_work_minutes", 0.0))
                duration = float(context.get("work_duration_minutes", 0.0))
                if maximum is None:
                    decision.unknown_inputs.append(f"{rule.rule_id}.max_minutes")
                elif context.get("event_type", "work") == "work" and current + duration > float(maximum) + 1e-9:
                    violation = RegulationViolation(
                        rule.rule_id,
                        rt,
                        context.get("task_id"),
                        "hard",
                        "The proposed work would exceed the configured "
                        "simulated continuous-work rule.",
                        rule.citation,
                        start.isoformat(),
                    )
                    decision.status = "REQUIRES_REST"
                    decision.reason_code = "REST_REQUIRED"
                    decision.message = violation.message
            elif rt == "MAX_DAILY_WORK":
                maximum = rule.constraint.get("max_minutes", rule.max_daily_minutes)
                current = float(context.get("daily_work_minutes", 0.0))
                duration = float(context.get("work_duration_minutes", 0.0))
                if maximum is None:
                    decision.unknown_inputs.append(f"{rule.rule_id}.max_minutes")
                elif current + duration > float(maximum) + 1e-9:
                    violation = RegulationViolation(
                        rule.rule_id,
                        rt,
                        context.get("task_id"),
                        "hard",
                        "The proposed work would exceed the configured "
                        "simulated daily-work rule.",
                        rule.citation,
                        start.isoformat(),
                    )
                    decision.status = "BLOCKED"
                    decision.reason_code = "REGULATION_BLOCK"
                    decision.message = violation.message
            elif rt == "STATION_REQUIRED":
                if context.get("station_required") and not context.get("station_id"):
                    violation = RegulationViolation(
                        rule.rule_id,
                        rt,
                        context.get("task_id"),
                        "hard",
                        "The configured rule requires a station transition.",
                        rule.citation,
                        start.isoformat(),
                    )
                    decision.status = "REQUIRES_STATION"
                    decision.reason_code = "STATION_REQUIRED"
                    decision.message = violation.message
            elif rt == "NO_OVERTIME":
                if context.get("event_type", "work") != "work":
                    continue
                overtime = context.get("overtime")
                if overtime is None:
                    shift_end = _shift_end_timestamp(
                        context.get("normal_shift_end"), start, self.timezone
                    )
                    if shift_end is None:
                        decision.status = "UNRESOLVED_INPUT"
                        decision.reason_code = "UNRESOLVED_INPUT"
                        decision.message = "Normal shift end is required to evaluate the no-overtime rule."
                        decision.unknown_inputs.append("normal_shift_end")
                        continue
                    overtime = end > shift_end
                if bool(overtime):
                    violation = RegulationViolation(
                        rule.rule_id,
                        rt,
                        context.get("task_id"),
                        "hard",
                        "The proposed outdoor work interval extends into overtime under the verified rule.",
                        rule.citation,
                        start.isoformat(),
                    )
                    decision.status = "BLOCKED"
                    decision.reason_code = "REGULATION_BLOCK"
                    decision.message = violation.message
            elif rt == "QUALITATIVE_REQUIREMENT":
                if decision.status == "ALLOWED":
                    decision.status = "UNRESOLVED_INPUT"
                    decision.reason_code = "ORGANIZATION_POLICY_REQUIRED"
                    decision.message = (
                        "The verified source requires rotation or shorter continuous work, "
                        "but no organization-specific numeric policy is configured."
                    )
                    decision.unknown_inputs.append(f"{rule.rule_id}.organization_policy")

            if violation is not None:
                decision.rule_ids.append(rule.rule_id)
                decision.violations.append(violation)

        if decision.unknown_inputs and decision.status == "ALLOWED":
            decision.status = "UNRESOLVED_INPUT" if self.profile.verified else "UNCONFIGURED"
            decision.reason_code = "UNRESOLVED_INPUT" if self.profile.verified else "REGULATION_UNCONFIGURED"
            decision.message = (
                "A required regulation parameter, weather input, or source interpretation is missing or unverified."
            )
        return decision


def load_profile(path: str | Path) -> RegulationProfile:
    return RegulationProfile.from_path(path)
