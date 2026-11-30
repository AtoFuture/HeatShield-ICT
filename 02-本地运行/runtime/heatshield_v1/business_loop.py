"""Stage 07B rolling Regulation -> Rest -> Station -> Reschedule planner."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .regulations import RegulationDecision, RegulationEngine, RegulationProfile
from .rest import ExposureLedger, RestPolicy, utc
from .scheduler import _parse_hhmm
from .stations import StationRepository, StationSelector


SCIENTIFIC_BOUNDARY = (
    "RHES is a relative model-defined exposure proxy. "
    "It is not WBGT, medical risk, or legal compliance evidence."
)


def _method_lambda(method: str, value: float | None) -> float:
    if value is not None:
        return float(value)
    return {
        "nearest_neighbour": 0.0,
        "tsp_distance": 0.0,
        "heatshield_balanced": 1.0,
        "heatshield_exposure": 5.0,
    }.get(method, 1.0)


def _window_time(task: dict, name: str, anchor: pd.Timestamp) -> pd.Timestamp | None:
    utc_key = "window_start_utc" if name == "earliest" else "window_end_utc"
    direct = task.get(utc_key)
    if direct:
        return utc(direct)
    value = task.get(name)
    if not value:
        return None
    if "T" in str(value):
        return utc(value)
    return utc(_parse_hhmm(str(value), anchor))


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if np.isfinite(result) else default


def _route_details(leg: dict) -> dict:
    return {
        "distance_m": _finite(leg.get("distance_m")),
        "travel_minutes": _finite(leg.get("travel_minutes")),
        "relative_exposure_rhes_minutes": _finite(
            leg.get("exposure_rhes_minutes")
        ),
        "edge_ids": leg.get("edge_ids", []),
        "edge_index": leg.get("edge_index", []),
    }


def _decision_record(
    code: str,
    message: str,
    *,
    source_type: str,
    rule_id: str | None,
    verified: bool,
    before: dict,
    after: dict,
    task_id: str | None = None,
    station_id: str | None = None,
) -> dict:
    return {
        "reason_code": code,
        "message": message,
        "source_type": source_type,
        "rule_id": rule_id,
        "verified": bool(verified),
        "before": before,
        "after": after,
        "task_id": task_id,
        "station_id": station_id,
    }


def _rule_for_decision(profile: RegulationProfile, decision: RegulationDecision):
    ids = set(decision.rule_ids)
    for rule in profile.rules:
        if rule.rule_id in ids:
            return rule
    return None


def _legacy_summary(legacy: dict) -> dict:
    return {
        "sequence": legacy.get("sequence", []),
        "completed": legacy.get("completed", []),
        "n_completed": legacy.get("n_completed", 0),
        "total_travel_minutes": legacy.get("total_travel_minutes", 0.0),
        "total_lateness_minutes": legacy.get("total_lateness_minutes", 0.0),
        "total_exposure": legacy.get("total_exposure", 0.0),
        "regulation_violations": "not_evaluated",
        "status": "LEGACY_NO_BUSINESS_LOOP",
    }


def run_business_loop(
    solver,
    tasks: list[dict],
    depot,
    start_time,
    *,
    profile: RegulationProfile | dict | str | Path,
    station_repository: StationRepository,
    method: str = "heatshield_balanced",
    lambda_heat: float | None = None,
    deadline_seconds: float | None = None,
    max_station_snap_distance_m: float = 60.0,
    station_top_k: int = 3,
    regulation_context: dict[str, Any] | None = None,
    competition_facing: bool = False,
) -> dict:
    """Run a live rolling plan over existing route and heat implementations."""
    profile = (
        RegulationProfile.from_path(profile)
        if isinstance(profile, (str, Path))
        else RegulationProfile.from_dict(profile)
        if isinstance(profile, dict)
        else profile
    )
    lam = _method_lambda(method, lambda_heat)
    start = utc(start_time)
    prepared = solver._prepare(tasks)
    by_id = {str(task["task_id"]): task for task in prepared}
    # The legacy Solver remains the source of the candidate order, but the
    # rolling loop does not need to spend the full local-search budget before
    # it can evaluate its first regulation event. A deterministic
    # nearest-neighbour seed is an existing Solver method, not a duplicate
    # optimizer. This keeps the business-loop latency bounded while the
    # event-level route and heat calculations remain live.
    candidate_method = "nearest_neighbour"
    candidate_order = solver.nearest_neighbour(prepared, depot, start, lam)
    legacy = solver.simulate(candidate_order, depot, start, lam)
    legacy["method"] = candidate_method
    legacy["order_engine"] = candidate_method
    legacy["optimality"] = "FEASIBLE_NOT_PROVEN_OPTIMAL"
    legacy["optimality_note"] = (
        "Business-loop candidate seed is existing nearest_neighbour; "
        "regulation, rest, station, and rolling re-planning are evaluated live."
    )
    ordered_ids = [
        str(task_id) for task_id in legacy.get("sequence", []) if str(task_id) in by_id
    ]
    order = [by_id[task_id] for task_id in ordered_ids]
    order.extend(task for task in prepared if task["task_id"] not in set(ordered_ids))

    engine = RegulationEngine(profile, allow_simulated=True)
    policy = RestPolicy()
    selector = StationSelector(
        solver,
        station_repository,
        max_snap_distance_m=max_station_snap_distance_m,
        top_k=station_top_k,
        competition_facing=competition_facing,
    )
    regulation_context = dict(regulation_context or {})
    pending = list(order)
    current_time = start
    current_node = solver._depot_node(depot)[0]
    completed: list[str] = []
    timeline: list[dict] = []
    decisions: list[dict] = []
    rest_events: list[dict] = []
    station_decisions: list[dict] = []
    violations: list[dict] = []
    ledger = ExposureLedger()
    continuous_work = 0.0
    daily_work = 0.0
    station_detour_minutes = 0.0
    total_lateness = 0.0
    replans = 0
    rest_counter = 0
    stall_count = 0
    status = "RUNNING"
    max_events = max(20, len(prepared) * 12)
    event_count = 0

    def state_snapshot() -> dict:
        return {
            "current_time": current_time.isoformat(),
            "current_node": int(current_node),
            "continuous_work_minutes": round(continuous_work, 3),
            "daily_work_minutes": round(daily_work, 3),
            "relative_exposure_rhes_minutes": round(ledger.total_exposure, 3),
            "pending_task_ids": [str(t["task_id"]) for t in pending],
        }

    def add_decision(
        code: str,
        message: str,
        *,
        rule_id: str | None = None,
        verified: bool = False,
        task_id: str | None = None,
        station_id: str | None = None,
        before: dict | None = None,
        after: dict | None = None,
        source_type: str = "BUSINESS_LOOP",
    ) -> None:
        decisions.append(
            _decision_record(
                code,
                message,
                source_type=source_type,
                rule_id=rule_id,
                verified=verified,
                before=before or {},
                after=after or {},
                task_id=task_id,
                station_id=station_id,
            )
        )

    while pending and status == "RUNNING" and event_count < max_events:
        event_count += 1
        task = pending[0]
        task_id = str(task["task_id"])
        leg = solver._leg(current_node, task["node"], current_time, lam)
        if not leg.get("found"):
            pending.pop(0)
            violations.append({
                "reason_code": "ROUTE_UNREACHABLE",
                "task_id": task_id,
                "message": "The next task is unreachable in the source graph.",
            })
            add_decision(
                "ROUTE_UNREACHABLE",
                "The next task is unreachable in the source graph.",
                task_id=task_id,
                before=state_snapshot(),
                after=state_snapshot(),
            )
            stall_count += 1
            if stall_count >= max(1, len(pending) + 1):
                status = "INFEASIBLE"
            continue

        arrival = utc(leg["arrival_utc"])
        earliest = _window_time(task, "earliest", start)
        work_start = max(arrival, earliest) if earliest is not None else arrival
        if work_start > arrival:
            wait_exposure = 0.0
            wait_known = False
            try:
                h = solver.heat.rhes_map(arrival).get(task.get("road_id"), np.nan)
                wait_known = bool(np.isfinite(h))
                wait_exposure = float(h) * (
                    (work_start - arrival).total_seconds() / 60.0
                ) if wait_known else 0.0
            except Exception:
                pass
            timeline.append(ledger.add(
                "WAIT",
                arrival,
                work_start,
                exposure=wait_exposure,
                rhes_known=wait_known,
                task_id=task_id,
                reason_code="TASK_WINDOW_PRIORITY",
                details={"status": "waiting_for_earliest_window"},
            ))

        service_minutes = _finite(task.get("service_minutes"))
        work_end = work_start + pd.Timedelta(minutes=service_minutes)
        decision = engine.evaluate({
            **regulation_context,
            "event_type": "work",
            "task_id": task_id,
            "start_time": work_start,
            "end_time": work_end,
            "work_duration_minutes": service_minutes,
            "continuous_work_minutes": continuous_work,
            "daily_work_minutes": daily_work,
        })

        if decision.status == "BLOCKED":
            pending.pop(0)
            pending.append(task)
            violations.extend(v.to_dict() for v in decision.violations)
            add_decision(
                "REGULATION_DEFER",
                decision.message,
                rule_id=decision.rule_ids[0] if decision.rule_ids else None,
                verified=decision.regulation_verified,
                task_id=task_id,
                before=state_snapshot(),
                after=state_snapshot(),
                source_type="REGULATION_ENGINE",
            )
            stall_count += 1
            if stall_count >= max(1, len(pending)):
                status = "INFEASIBLE"
            continue

        if decision.status in {"UNCONFIGURED", "UNRESOLVED_INPUT"}:
            violations.extend(v.to_dict() for v in decision.violations)
            add_decision(
                decision.reason_code,
                decision.message,
                rule_id=decision.rule_ids[0] if decision.rule_ids else None,
                verified=decision.regulation_verified,
                task_id=task_id,
                before=state_snapshot(),
                after=state_snapshot(),
                source_type="REGULATION_ENGINE",
            )
            status = "UNCONFIGURED"
            break

        if decision.status in {"REQUIRES_REST", "REQUIRES_STATION"}:
            rule = _rule_for_decision(profile, decision)
            duration = policy.duration_from_rule(rule)
            if duration is None:
                add_decision(
                    "REGULATION_UNCONFIGURED",
                    "The rest requirement has no configured duration.",
                    rule_id=decision.rule_ids[0] if decision.rule_ids else None,
                    verified=decision.regulation_verified,
                    task_id=task_id,
                    before=state_snapshot(),
                    after=state_snapshot(),
                    source_type="REGULATION_ENGINE",
                )
                status = "UNCONFIGURED"
                break
            if service_minutes > duration and continuous_work == 0:
                status = "INFEASIBLE"
                add_decision(
                    "REGULATION_BLOCK",
                    "The task duration exceeds the configured continuous-work rule "
                    "even after a rest reset.",
                    rule_id=decision.rule_ids[0] if decision.rule_ids else None,
                    verified=decision.regulation_verified,
                    task_id=task_id,
                    before=state_snapshot(),
                    after=state_snapshot(),
                    source_type="REGULATION_ENGINE",
                )
                break
            station_result = selector.select(
                current_node=current_node,
                current_time=current_time,
                next_tasks=pending,
                lambda_heat=lam,
                rest_duration_minutes=duration,
            )
            station_decisions.append({
                "task_id": task_id,
                "reason_code": station_result["reason_code"],
                "selected": (
                    station_result["selected"]["station"]
                    if station_result.get("selected") else None
                ),
                "candidates": station_result.get("candidates", []),
                "rejected": station_result.get("rejected", []),
                "verified": station_repository.to_dict()["verified"],
            })
            if not station_result.get("selected"):
                add_decision(
                    "STATION_UNAVAILABLE",
                    "No graph-routable, open station with the required provenance "
                    "is available for the required rest.",
                    rule_id=decision.rule_ids[0] if decision.rule_ids else None,
                    verified=decision.regulation_verified,
                    task_id=task_id,
                    before=state_snapshot(),
                    after=state_snapshot(),
                    source_type="STATION_SELECTOR",
                )
                status = "REST_UNAVAILABLE"
                break

            chosen = station_result["selected"]
            station = next(
                item for item in station_repository.stations
                if item.station_id == chosen["station"]["station_id"]
            )
            station_leg = chosen["route_to_station"]
            station_arrival = utc(station_leg["arrival_utc"])
            before = state_snapshot()
            timeline.append(ledger.add(
                "TRAVEL",
                current_time,
                station_arrival,
                exposure=_finite(station_leg.get("exposure_rhes_minutes")),
                rhes_known=True,
                station_id=station.station_id,
                reason_code="STATION_SELECTED",
                details={
                    "status": "station_detour",
                    "from_node": int(current_node),
                    "to_node": int(station.graph_node),
                    "route": _route_details(station_leg),
                },
            ))
            station_detour_minutes += _finite(station_leg.get("travel_minutes"))
            current_node = int(station.graph_node)
            current_time = station_arrival
            rest_counter += 1
            event = policy.create_event(
                rest_id=f"rest-{rest_counter}",
                start_time=current_time,
                duration_minutes=duration,
                location_node=current_node,
                station_id=station.station_id,
                reason_code="REST_REQUIRED",
                trigger_type=decision.reason_code,
                mandatory=True,
                rule_id=decision.rule_ids[0] if decision.rule_ids else None,
                source=profile.source,
                verified=profile.verified,
                station_status=station.status,
            )
            rest_events.append(event.to_dict())
            current_time = utc(event.end_time)
            continuous_work = 0.0
            timeline.append(ledger.add(
                "REST",
                event.start_time,
                event.end_time,
                exposure=0.0,
                rhes_known=True,
                station_id=station.station_id,
                reason_code="REST_INSERTED",
                details={
                    "rest_id": event.rest_id,
                    "mandatory": True,
                    "station_status": station.status,
                    "recovery_claim": "none",
                },
            ))
            pending_before = [str(item["task_id"]) for item in pending]
            try:
                reordered = solver.nearest_neighbour(
                    pending, current_node, current_time, lam
                )
                seen = set()
                pending = [
                    item for item in reordered
                    if not (str(item["task_id"]) in seen
                            or seen.add(str(item["task_id"])))
                ]
            except Exception:
                # The event is still valid if the optional re-ordering helper
                # is unavailable; the next loop will preserve the pending
                # order and still recompute every route at the new timestamp.
                pending = list(pending)
            pending_after = [str(item["task_id"]) for item in pending]
            add_decision(
                "REST_INSERTED",
                "A configured simulated rest requirement changed current_time "
                "and triggered rolling re-planning.",
                rule_id=event.rule_id,
                verified=profile.verified,
                task_id=task_id,
                station_id=station.station_id,
                before=before,
                after=state_snapshot(),
                source_type="REST_POLICY",
            )
            add_decision(
                "ROUTE_RECOMPUTED",
                "Remaining tasks were re-evaluated from the selected station "
                "at the end of the RestEvent.",
                verified=profile.verified,
                task_id=task_id,
                station_id=station.station_id,
                before=before,
                after={
                    **state_snapshot(),
                    "pending_order_before": pending_before,
                    "pending_order_after": pending_after,
                },
                source_type="BUSINESS_LOOP",
            )
            replans += 1
            continue

        # Work is accepted only after the hard regulation decision.
        pending.pop(0)
        before = state_snapshot()
        timeline.append(ledger.add(
            "TRAVEL",
            current_time,
            arrival,
            exposure=_finite(leg.get("exposure_rhes_minutes")),
            rhes_known=True,
            task_id=task_id,
            reason_code="ROUTE_RECOMPUTED" if replans else "TASK_SELECTED",
            details={
                "status": "travel_to_task",
                "from_node": int(current_node),
                "to_node": int(task["node"]),
                "route": _route_details(leg),
            },
        ))
        h = solver.heat.rhes_map(work_start).get(task.get("road_id"), np.nan)
        known = bool(np.isfinite(h))
        work_exposure = float(h) * service_minutes if known else 0.0
        timeline.append(ledger.add(
            "WORK",
            work_start,
            work_end,
            exposure=work_exposure,
            rhes_known=known,
            task_id=task_id,
            reason_code=decision.reason_code,
            details={
                "status": "done",
                "rhes_at_start": round(float(h), 3) if known else None,
                "service_minutes": service_minutes,
            },
        ))
        latest = _window_time(task, "latest", start)
        late = (
            max(0.0, (work_start - latest).total_seconds() / 60.0)
            if latest is not None else 0.0
        )
        if late:
            total_lateness += late
            add_decision(
                "TASK_WINDOW_PRIORITY",
                "The task was completed after its configured soft latest time.",
                task_id=task_id,
                verified=False,
                before=before,
                after=state_snapshot(),
                source_type="SCHEDULER",
            )
        completed.append(task_id)
        current_node = int(task["node"])
        current_time = work_end
        continuous_work += service_minutes
        daily_work += service_minutes
        stall_count = 0
        add_decision(
            "TASK_COMPLETED",
            "The task passed the hard regulation check and was added to the "
            "business-loop timeline.",
            rule_id=decision.rule_ids[0] if decision.rule_ids else None,
            verified=decision.regulation_verified,
            task_id=task_id,
            before=before,
            after=state_snapshot(),
            source_type="REGULATION_ENGINE",
        )

    if event_count >= max_events and pending:
        status = "INFEASIBLE"
        add_decision(
            "BUSINESS_LOOP_EVENT_LIMIT",
            "The rolling planner stopped at its deterministic event limit.",
            verified=False,
            before=state_snapshot(),
            after=state_snapshot(),
        )
    if status == "RUNNING":
        status = "LATE" if total_lateness > 0 else "FEASIBLE"
    if pending and status == "FEASIBLE":
        status = "INFEASIBLE"

    station_meta = station_repository.to_dict()
    from .verified_data import competition_validation_status

    validation_status = competition_validation_status(
        profile,
        station_repository,
        weather_input_verified=bool(regulation_context.get("weather_input_verified", False)),
    )
    overall = (
        "ENGINEERING DEMO"
        if profile.profile_kind == "SIMULATED" or not profile.verified
        else validation_status
    )
    legacy_summary = _legacy_summary(legacy)
    business_summary = {
        "sequence": completed,
        "completed": completed,
        "n_completed": len(completed),
        "total_travel_minutes": round(ledger.category_minutes["TRAVEL"], 3),
        "total_lateness_minutes": round(total_lateness, 3),
        "total_exposure": round(ledger.total_exposure, 3),
        "regulation_violations": len(violations),
        "status": status,
    }
    return {
        "business_loop": True,
        "plan_status": status,
        "method": method,
        "candidate_method": candidate_method,
        "lambda_heat": lam,
        "sequence": completed,
        "completed": completed,
        "uncompleted": [str(task["task_id"]) for task in pending],
        "n_completed": len(completed),
        "n_tasks": len(prepared),
        "start_utc": start.isoformat(),
        "end_utc": current_time.isoformat(),
        "current_time": current_time.isoformat(),
        "current_node": int(current_node),
        "timeline": timeline,
        "event_ledger": ledger.to_dict(),
        "rest_events": rest_events,
        "rest_count": len(rest_events),
        "station_decisions": station_decisions,
        "station_data": station_meta,
        "station_detour_minutes": round(station_detour_minutes, 3),
        "decisions": decisions,
        "regulation_violations": violations,
        "regulation_status": status if violations else "ALLOWED",
        "regulation_profile": profile.to_dict(),
        "regulation_verified": profile.verified,
        "regulation_validation_status": validation_status,
        "weather_input_provenance": {
            "daily_max_temperature_c": regulation_context.get("daily_max_temperature_c"),
            "temperature_source": regulation_context.get("temperature_source"),
            "temperature_source_type": regulation_context.get("temperature_source_type"),
            "temperature_source_timestamp": regulation_context.get("temperature_source_timestamp"),
            "temperature_source_verified": bool(regulation_context.get("weather_input_verified", False)),
            "peak_temperature_window": regulation_context.get("peak_temperature_window"),
            "peak_window_source": regulation_context.get("peak_window_source"),
        },
        "station_data_verified": station_meta["verified"],
        "overall_business_validation": overall,
        "scientific_boundary": SCIENTIFIC_BOUNDARY,
        "total_travel_minutes": round(ledger.category_minutes["TRAVEL"], 3),
        "total_service_minutes": round(ledger.category_minutes["WORK"], 3),
        "total_wait_minutes": round(ledger.category_minutes["WAIT"], 3),
        "total_rest_minutes": round(ledger.category_minutes["REST"], 3),
        "total_lateness_minutes": round(total_lateness, 3),
        "travel_exposure": round(ledger.category_exposure["TRAVEL"], 3),
        "service_exposure": round(ledger.category_exposure["WORK"], 3),
        "total_exposure": round(ledger.total_exposure, 3),
        "relative_exposure_rhes_minutes": round(ledger.total_exposure, 3),
        "replans": replans,
        "candidate_plan": _legacy_summary(legacy),
        "comparison": {
            "legacy": legacy_summary,
            "business_loop": business_summary,
            "metrics": {
                "task_completion": {
                    "legacy": legacy.get("n_completed", 0),
                    "business_loop": len(completed),
                },
                "travel_minutes": {
                    "legacy": legacy.get("total_travel_minutes", 0.0),
                    "business_loop": round(ledger.category_minutes["TRAVEL"], 3),
                },
                "lateness": {
                    "legacy": legacy.get("total_lateness_minutes", 0.0),
                    "business_loop": round(total_lateness, 3),
                },
                "relative_exposure": {
                    "legacy": legacy.get("total_exposure", 0.0),
                    "business_loop": round(ledger.total_exposure, 3),
                },
                "rest_count": {"legacy": "not_applicable", "business_loop": len(rest_events)},
                "station_detour": {
                    "legacy": "not_applicable",
                    "business_loop": round(station_detour_minutes, 3),
                },
                "regulation_violations": {
                    "legacy": "not_evaluated",
                    "business_loop": len(violations),
                },
            },
        },
        "optimality": legacy.get("optimality"),
        "optimality_note": legacy.get("optimality_note"),
        "route_cache": legacy.get("route_cache"),
    }
