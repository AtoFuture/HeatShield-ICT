"""Small, deterministic work-window recommendation engine for Stage10 Batch2.

This module deliberately knows nothing about routes, stations, regulation
authority, or the legacy multi-task solver. It evaluates a WorkTask against a
caller-supplied RHES time profile. The API layer is responsible for obtaining
that profile and attaching its LIVE/HISTORICAL provenance.
"""

from __future__ import annotations

import math
from datetime import date as date_type
from typing import Any


WORK_SOURCE_TYPES = {"REAL", "EXPERT_REVIEWED", "SCENARIO", "SIMULATED"}
PROFILE_SOURCE_TYPES = {"LIVE_NOW", "FORECAST", "HISTORICAL_REPLAY", "PROXY"}
WINDOW_STEP_MINUTES = 30


class WorkPlanningError(ValueError):
    """A caller-correctable WorkTask or profile error."""


def parse_local_hhmm(value: str, field: str = "time") -> int:
    """Return minutes after midnight for a strict local ``HH:MM`` value."""
    if not isinstance(value, str) or len(value) != 5 or value[2] != ":":
        raise WorkPlanningError(f"{field} must use local HH:MM format")
    try:
        hour, minute = int(value[:2]), int(value[3:])
    except ValueError as exc:
        raise WorkPlanningError(f"{field} must use local HH:MM format") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise WorkPlanningError(f"{field} is outside the local 00:00–23:59 day")
    return hour * 60 + minute


def format_local_hhmm(minutes: float | int) -> str:
    minute = int(round(float(minutes)))
    minute = max(0, min(23 * 60 + 59, minute))
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _date_string(value: Any) -> str:
    if isinstance(value, date_type):
        return value.isoformat()
    text = str(value or "")
    try:
        return date_type.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise WorkPlanningError("task.date must be an ISO date YYYY-MM-DD") from exc


def validate_work_task(task: dict[str, Any]) -> tuple[int, int, int]:
    """Validate the algorithm-facing WorkTask fields and return its window."""
    if not isinstance(task, dict):
        raise WorkPlanningError("task must be a JSON object")
    source = str(task.get("source", "SCENARIO")).upper()
    if source not in WORK_SOURCE_TYPES:
        raise WorkPlanningError(
            f"task.source must be one of {sorted(WORK_SOURCE_TYPES)}")
    _date_string(task.get("date"))
    earliest = parse_local_hhmm(task.get("earliest_start"), "earliest_start")
    latest = parse_local_hhmm(task.get("latest_finish"), "latest_finish")
    if latest <= earliest:
        raise WorkPlanningError(
            "latest_finish must be later than earliest_start in the same local day")
    try:
        duration = float(task.get("expected_duration_minutes"))
    except (TypeError, ValueError) as exc:
        raise WorkPlanningError("expected_duration_minutes must be numeric") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise WorkPlanningError("expected_duration_minutes must be greater than 0")
    if duration > latest - earliest:
        raise WorkPlanningError(
            "expected_duration_minutes is longer than the allowed work window")
    location = task.get("location") or {}
    for key in ("latitude", "longitude"):
        try:
            value = float(location.get(key))
        except (AttributeError, TypeError, ValueError) as exc:
            raise WorkPlanningError(f"location.{key} must be numeric") from exc
        if not math.isfinite(value):
            raise WorkPlanningError(f"location.{key} must be finite")
    return earliest, latest, int(round(duration))


def _risk_at(profile: list[dict[str, Any]], minute: float) -> float:
    """Linearly interpolate mean RHES over the supplied local-day profile."""
    if not profile:
        raise WorkPlanningError("no RHES time series is available for this task date")
    rows = sorted(profile, key=lambda row: float(row["minute_of_day"]))
    points = [(float(row["minute_of_day"]), float(row["mean_rhes"])) for row in rows]
    if minute < points[0][0] or minute > points[-1][0]:
        raise WorkPlanningError(
            "the RHES profile does not cover the complete requested work window")
    for (left_m, left_v), (right_m, right_v) in zip(points, points[1:]):
        if minute <= right_m:
            if right_m == left_m:
                return right_v
            ratio = (minute - left_m) / (right_m - left_m)
            return left_v + ratio * (right_v - left_v)
    return points[-1][1]


def _evaluate_window(profile: list[dict[str, Any]], start: int,
                     duration: int) -> dict[str, Any]:
    """Integrate RHES at deterministic 30-minute intervals."""
    elapsed = 0
    exposure = 0.0
    samples: list[float] = []
    while elapsed < duration:
        step = min(WINDOW_STEP_MINUTES, duration - elapsed)
        value = _risk_at(profile, start + elapsed + step / 2.0)
        samples.append(value)
        exposure += value * step
        elapsed += step
    return {
        "start_minute": start,
        "end_minute": start + duration,
        "start_time": format_local_hhmm(start),
        "end_time": format_local_hhmm(start + duration),
        "mean_rhes": round(exposure / duration, 3),
        "cumulative_rhes_exposure": round(exposure, 3),
        "peak_rhes": round(max(samples), 3),
        "sample_step_minutes": WINDOW_STEP_MINUTES,
    }


def _baseline_start(task: dict[str, Any], earliest: int, latest: int,
                   duration: int) -> tuple[int, str]:
    constraints = task.get("constraints") or {}
    requested = constraints.get("baseline_start")
    if requested is not None:
        value = parse_local_hhmm(requested, "constraints.baseline_start")
        if value < earliest or value + duration > latest:
            raise WorkPlanningError(
                "constraints.baseline_start plus duration must fit the allowed window")
        return value, "user-provided baseline_start"
    midpoint = earliest + (latest - earliest - duration) / 2.0
    return int(round(midpoint / WINDOW_STEP_MINUTES) * WINDOW_STEP_MINUTES), \
        "allowed-window midpoint"


def _distinct_top(rows: list[dict[str, Any]], reverse: bool, count: int = 3) -> list[dict[str, Any]]:
    chosen: list[dict[str, Any]] = []
    for row in sorted(rows, key=lambda item: (
            -item["cumulative_rhes_exposure"] if reverse
            else item["cumulative_rhes_exposure"],
            -item["peak_rhes"] if reverse else item["peak_rhes"],
            item["start_minute"])):
        if all(abs(row["start_minute"] - old["start_minute"])
               >= WINDOW_STEP_MINUTES for old in chosen):
            chosen.append(row)
        if len(chosen) >= count:
            break
    return chosen


def recommend_work_windows(task: dict[str, Any],
                           hourly_risk: list[dict[str, Any]],
                           profile_source: str = "HISTORICAL_REPLAY") -> dict[str, Any]:
    """Evaluate every feasible local start and return a transparent plan."""
    earliest, latest, duration = validate_work_task(task)
    profile_source = str(profile_source).upper()
    if profile_source not in PROFILE_SOURCE_TYPES:
        raise WorkPlanningError(
            f"profile_source must be one of {sorted(PROFILE_SOURCE_TYPES)}")
    if not hourly_risk:
        raise WorkPlanningError("no environment/RHES time series is available")

    starts = list(range(earliest, latest - duration + 1, WINDOW_STEP_MINUTES))
    if not starts:
        raise WorkPlanningError("no feasible candidate start fits the allowed window")
    candidates = [_evaluate_window(hourly_risk, start, duration) for start in starts]
    candidates.sort(key=lambda row: (
        row["cumulative_rhes_exposure"], row["peak_rhes"], row["start_minute"]))
    best = candidates[0]
    baseline_start, baseline_policy = _baseline_start(task, earliest, latest, duration)
    baseline = _evaluate_window(hourly_risk, baseline_start, duration)
    relative = ((best["cumulative_rhes_exposure"] - baseline["cumulative_rhes_exposure"])
                / baseline["cumulative_rhes_exposure"] * 100.0
                if baseline["cumulative_rhes_exposure"] else 0.0)

    recommended = _distinct_top(candidates, reverse=False)
    avoid = _distinct_top(candidates, reverse=True)
    avoid = [row for row in avoid if row["start_minute"] != best["start_minute"]]
    if not avoid and len(candidates) > 1:
        avoid = [candidates[-1]]

    task_date = _date_string(task["date"])
    best_start = best["start_time"]
    high_start = avoid[0]["start_time"] if avoid else None
    explanation = (
        f"该任务允许在 {format_local_hhmm(earliest)}–{format_local_hhmm(latest)} "
        f"执行，预计 {duration} 分钟。基于 {profile_source} RHES 时序，"
        f"系统建议 {best_start}–{best['end_time']}；"
        + (f"相对基线 baseline {baseline['start_time']}–{baseline['end_time']}，"
           f"累计相对 RHES 暴露变化 {relative:+.1f}%。" if baseline else "")
        + (f"较高风险候选窗口包括 {high_start} 起的时段。" if high_start else "")
        + "RHES 是相对决策支持指标，不是职业安全法定阈值（not a safety threshold）。"
    )

    return {
        "date": task_date,
        "recommended_windows": recommended,
        "avoid_windows": avoid,
        "best_start_time": best_start,
        "expected_exposure": best["cumulative_rhes_exposure"],
        "baseline_exposure": baseline["cumulative_rhes_exposure"],
        "relative_difference_pct": round(relative, 3),
        "baseline": {
            "start_time": baseline["start_time"],
            "end_time": baseline["end_time"],
            "policy": baseline_policy,
            "mean_rhes": baseline["mean_rhes"],
            "peak_rhes": baseline["peak_rhes"],
            "cumulative_rhes_exposure": baseline["cumulative_rhes_exposure"],
        },
        "hourly_risk": hourly_risk,
        "candidate_count": len(candidates),
        "candidate_step_minutes": WINDOW_STEP_MINUTES,
        "profile_source": profile_source,
        "explanation": explanation,
        "constraints": {
            "applied": [],
            "source": "No authoritative occupational regulation was applied; only the user task window and duration were evaluated.",
        },
    }
