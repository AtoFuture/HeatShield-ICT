"""Stage10 Batch3 route/station/rest/regulation integration helpers.

The helpers in this module deliberately keep the existing routing and
regulation engines as the source of truth.  They only shape their live results
into the v2 plan contract; they do not invent route gains, station eligibility,
rest durations, or legal thresholds.
"""

from __future__ import annotations

from datetime import datetime, time
from typing import Any

import numpy as np
import pandas as pd

from .regulations import RegulationEngine, RegulationProfile
from .routing import pareto_routes, route
from .stations import StationRepository


def local_start_utc(task_date: str, hhmm: str, timezone: str = "Asia/Shanghai") -> pd.Timestamp:
    """Convert a user-facing local work start into a model UTC timestamp."""
    hh, mm = [int(x) for x in str(hhmm).split(":")[:2]]
    return pd.Timestamp(
        datetime.combine(pd.Timestamp(task_date).date(), time(hh, mm)), tz=timezone
    ).tz_convert("UTC")


def _finite(value: Any, default: float | None = None) -> float | None:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return default
    return value if np.isfinite(value) else default


def _pct(value: float | None) -> float | None:
    return None if value is None else round(float(value), 3)


def _route_record(route_result: dict, strategy: str) -> dict:
    exposure = _finite(route_result.get("exposure_rhes_minutes"))
    distance = _finite(route_result.get("distance_m"))
    travel = _finite(route_result.get("travel_minutes"))
    return {
        "route_id": f"{strategy.lower()}_route",
        "strategy": strategy,
        "status": "COMPUTED",
        "geometry": {
            "edge_index": route_result.get("edge_index", []),
            "edge_ids": route_result.get("edge_ids", []),
        },
        "distance_m": distance,
        "distance_km": _finite(route_result.get("distance_km")),
        "duration_minutes": travel,
        "cumulative_rhes_minutes": exposure,
        "mean_rhes": _finite(route_result.get("mean_rhes")),
        "peak_rhes": _finite(route_result.get("max_rhes")),
        "lambda_heat": _finite(route_result.get("lambda_heat")),
        "snap_distance_origin_m": _finite(route_result.get("snap_distance_origin_m")),
        "snap_distance_dest_m": _finite(route_result.get("snap_distance_dest_m")),
        "origin_node": route_result.get("origin_node"),
        "dest_node": route_result.get("dest_node"),
        "arrival_utc": route_result.get("arrival_utc"),
    }


def _comparison(record: dict, shortest: dict) -> dict:
    base_distance = shortest.get("distance_m")
    base_duration = shortest.get("duration_minutes")
    base_exposure = shortest.get("cumulative_rhes_minutes")
    return {
        "distance_delta_m": _pct(record.get("distance_m") - base_distance)
        if record.get("distance_m") is not None and base_distance is not None else None,
        "duration_delta_minutes": _pct(record.get("duration_minutes") - base_duration)
        if record.get("duration_minutes") is not None and base_duration is not None else None,
        "distance_change_pct": _pct(100 * (record["distance_m"] / base_distance - 1))
        if base_distance and record.get("distance_m") is not None else None,
        "duration_change_pct": _pct(100 * (record["duration_minutes"] / base_duration - 1))
        if base_duration and record.get("duration_minutes") is not None else None,
        "exposure_change_pct": _pct(100 * (record["cumulative_rhes_minutes"] / base_exposure - 1))
        if base_exposure and record.get("cumulative_rhes_minutes") is not None else None,
    }


def compute_route_plan(
    graph,
    heat,
    origin: tuple[float, float],
    dest: tuple[float, float],
    departure: Any,
    cfg: dict,
    *,
    provenance: dict | None = None,
) -> dict:
    """Compute shortest and heat-aware alternatives from the live graph.

    The recommended route is the lowest-exposure route returned by the
    configured lambda grid.  This is a measured selection rule, not a claimed
    percentage gain or a copied demo-case result.
    """
    lambdas = [float(x) for x in cfg["routing"].get("lambda_heat_values", [0.0])]
    if 0.0 not in lambdas:
        lambdas.insert(0, 0.0)
    results = pareto_routes(graph, heat, origin, dest, departure,
                            lambdas=sorted(set(lambdas)), cfg=cfg)
    if not results:
        return {
            "status": "NOT_COMPUTED",
            "reason_code": "ROUTE_NOT_FOUND",
            "message": "The supplied endpoints do not yield a route in the source graph.",
            "origin": list(origin), "dest": list(dest),
            "routes": [], "comparison": [],
        }

    shortest_result = min(
        results, key=lambda item: (0 if abs(float(item.get("lambda_heat", 1))) < 1e-12 else 1,
                                   item.get("travel_minutes", float("inf")),
                                   item.get("exposure_rhes_minutes", float("inf"))))
    recommended_result = min(
        results, key=lambda item: (item.get("exposure_rhes_minutes", float("inf")),
                                   item.get("travel_minutes", float("inf")))
    )
    shortest = _route_record(shortest_result, "SHORTEST")
    recommended = _route_record(recommended_result, "HEATSHIELD_RECOMMENDED")
    routes = [shortest]
    if recommended_result is not shortest_result:
        routes.append(recommended)
    else:
        shortest["strategy"] = "SHORTEST"
        recommended = dict(shortest)
        recommended["route_id"] = "heatshield_recommended_route"
        recommended["strategy"] = "HEATSHIELD_RECOMMENDED"
        routes.append(recommended)
    for item in routes:
        item["comparison_vs_shortest"] = _comparison(item, shortest)

    return {
        "status": "COMPUTED",
        "reason_code": "ROUTE_PLAN_COMPUTED",
        "origin": list(origin),
        "dest": list(dest),
        "departure_utc": pd.Timestamp(departure).isoformat(),
        "selected_route_id": recommended["route_id"],
        "origin_node": shortest.get("origin_node"),
        "dest_node": shortest.get("dest_node"),
        "selection_rule": "minimum cumulative RHES-minutes over configured lambda grid",
        "routes": routes,
        "comparison": [
            {"route_id": item["route_id"], "strategy": item["strategy"],
             **item["comparison_vs_shortest"]}
            for item in routes
        ],
        "provenance": provenance or {
            "engine": "heatshield_v1.routing.pareto_routes",
            "source": "Frozen RHES road graph and time-dependent RHES field",
            "lambda_grid": sorted(set(lambdas)),
        },
        "computed_at_utc": pd.Timestamp.now(tz="UTC").isoformat(),
    }


def station_category(station) -> str:
    if str(station.source).startswith("SIMULATED"):
        return "SIMULATED"
    if station.coordinate_status in {"VERIFIED_LOCATION", "SERVICE_VERIFIED"} \
            and station.verified_coordinate:
        return station.coordinate_status
    if station.coordinate_status == "VERIFIED" and station.verified_coordinate:
        return "VERIFIED_LOCATION"
    if station.coordinate_status == "CANONICAL_LOCATION" and station.verified_coordinate:
        return "CANONICAL_LOCATION"
    if station.coordinate_status in {"PROBABLE", "CANONICAL"}:
        return "CANONICAL"
    return "UNRESOLVED"


def recommend_route_stations(
    graph,
    heat,
    repository: StationRepository,
    route_plan: dict,
    *,
    at_utc: Any,
    required_services: set[str] | None = None,
) -> dict:
    """Return only route-reachable verified/canonical station candidates."""
    if route_plan.get("status") != "COMPUTED":
        return {
            "status": "NOT_COMPUTED", "reason_code": "ROUTE_REQUIRED",
            "selected": None, "candidates": [], "rejected": [],
        }
    required_services = set(required_services or set())
    selected_route = next(
        (x for x in route_plan["routes"] if x["route_id"] == route_plan["selected_route_id"]),
        route_plan["routes"][0],
    )
    route_nodes = set()
    for edge_index in selected_route["geometry"].get("edge_index", []):
        try:
            edge = graph.edges[int(edge_index)]
            route_nodes.update((int(edge.u), int(edge.v)))
        except (IndexError, TypeError, ValueError):
            continue
    candidates, rejected = [], []
    for station in repository.stations:
        category = station_category(station)
        if category not in {
            "VERIFIED_LOCATION", "CANONICAL_LOCATION", "SERVICE_VERIFIED",
        }:
            rejected.append({"station_id": station.station_id,
                             "category": category,
                             "reason_code": f"{category}_EXCLUDED"})
            continue
        if station.lat is None or station.lon is None:
            rejected.append({"station_id": station.station_id,
                             "category": category,
                             "reason_code": "STATION_NOT_ROUTABLE"})
            continue
        if not (-90.0 <= float(station.lat) <= 90.0
                and -180.0 <= float(station.lon) <= 180.0):
            rejected.append({"station_id": station.station_id,
                             "category": category,
                             "reason_code": "STATION_INVALID_COORDINATES"})
            continue
        if station.graph_node is None:
            try:
                station.graph_node, station.snap_distance_m = graph.nearest_node(
                    float(station.lon), float(station.lat)
                )
            except (TypeError, ValueError, IndexError):
                station.graph_node = None
                station.snap_distance_m = None
        if station.graph_node is None:
            rejected.append({"station_id": station.station_id,
                             "category": category,
                             "reason_code": "STATION_SNAP_FAILED"})
            continue
        if required_services and not required_services.issubset(set(station.services)):
            rejected.append({"station_id": station.station_id,
                             "category": category,
                             "reason_code": "STATION_SERVICE_MISSING"})
            continue
        if route_nodes and int(station.graph_node) not in route_nodes:
            # A candidate can still be a small detour; compute it rather than
            # declaring it on-corridor from straight-line distance alone.
            pass
        distance_to_route = None
        if route_nodes:
            sx, sy = graph.node_xy[int(station.graph_node)]
            distance_to_route = min(
                float(np.hypot(sx - graph.node_xy[node][0], sy - graph.node_xy[node][1]))
                for node in route_nodes
            )
        if station.distance_from_route_m is not None:
            distance_to_route = float(station.distance_from_route_m)
        # The route endpoint nodes are carried by the underlying route result;
        # unlike the edge geometry, their direction is not ambiguous.
        origin_node = route_plan.get("origin_node")
        dest_node = route_plan.get("dest_node")
        if origin_node is None or dest_node is None:
            continue
        route_lambda = float(selected_route.get("lambda_heat", 0.0))
        leg_a = route(graph, heat, origin_node, int(station.graph_node), at_utc,
                      lambda_heat=route_lambda)
        leg_b = route(graph, heat, int(station.graph_node), dest_node, at_utc,
                      lambda_heat=route_lambda)
        if not leg_a.get("found") or not leg_b.get("found"):
            rejected.append({"station_id": station.station_id,
                             "category": category,
                             "reason_code": "STATION_UNREACHABLE"})
            continue
        route_time_delta = (leg_a["travel_minutes"] + leg_b["travel_minutes"]
                            - selected_route["duration_minutes"])
        detour = max(0.0, route_time_delta)
        candidates.append({
            "station": station.to_dict(),
            "category": category,
            "status": "ROUTE_REACHABLE",
            "verification_status": station.verification_status or category,
            "service_verification": station.service_verification or (
                "VERIFIED" if station.verified_services else "UNKNOWN"
            ),
            "distance_to_route_m": round(float(distance_to_route), 3)
            if distance_to_route is not None else None,
            "detour_minutes": round(float(detour), 3),
            "route_time_delta_minutes": round(float(route_time_delta), 3),
            "route_to_station": {
                "edge_index": leg_a.get("edge_index", []),
                "edge_ids": leg_a.get("edge_ids", []),
                "travel_minutes": leg_a.get("travel_minutes"),
            },
            "services": station.services,
        })
    # Corridor alignment is the primary product choice.  A shortest-route
    # detour can be negative when the selected HeatShield route is longer, so
    # sorting by that mixed-strategy delta could prefer a station that is far
    # from the route the user is looking at.  The snapshot's distance is a
    # measured route-segment distance, not a straight-line guess.
    candidates.sort(key=lambda item: (
        item["distance_to_route_m"] is None,
        item["distance_to_route_m"] if item["distance_to_route_m"] is not None else float("inf"),
        item["detour_minutes"], item["station"]["station_id"],
    ))
    if not candidates:
        return {
            "status": "NO_VERIFIED_OR_CANONICAL_STATION_FOUND",
            "reason_code": "NO_VERIFIED_OR_CANONICAL_STATION_FOUND",
            "selected": None, "candidates": [], "rejected": rejected,
            "human_verification_required": True,
        }
    return {
        "status": "COMPUTED", "reason_code": "STATION_SELECTED",
        "selected": candidates[0], "candidates": candidates, "rejected": rejected,
            "human_verification_required": any(
                item["station"].get("service_verification") not in {"VERIFIED", "SERVICE_VERIFIED"}
                for item in candidates[:1]
            ),
        }


def normalize_regulation(profile: RegulationProfile) -> list[dict]:
    """Adapt the existing rule model to the Stage07C normalized contract."""
    rows = []
    for rule in profile.rules:
        if not rule.verified or not profile.verified:
            authority = "UNVERIFIED"
        elif profile.profile_kind == "LEGAL_NORMATIVE":
            authority = "VERIFIED_NORMATIVE"
        elif profile.profile_kind == "OFFICIAL_OPERATIONAL":
            authority = "VERIFIED_OPERATIONAL"
        else:
            authority = "ADVISORY"
        rows.append({
            "rule_id": rule.rule_id,
            "title": rule.title,
            "source": rule.source or profile.source,
            "source_ref": rule.citation or profile.source_url,
            "source_type": profile.profile_kind,
            "effective_scope": rule.condition.get("scope", {}),
            "condition": rule.condition,
            "action": rule.constraint,
            "rule_type": rule.rule_type,
            "authority_status": authority,
            "verification_status": "VERIFIED" if rule.verified and profile.verified else "NOT_VERIFIED",
            "hard_constraint": bool(rule.hard_constraint),
            "display_only": not bool(rule.hard_constraint),
            "notes": rule.notes,
        })
    return rows


def build_regulation_plan(
    profile: RegulationProfile | None,
    *,
    context: dict[str, Any],
) -> dict:
    if profile is None:
        return {
            "status": "POLICY_NOT_VERIFIED",
            "reason_code": "REGULATION_PROFILE_NOT_SELECTED",
            "profile": None, "rules": [], "decision": None,
            "trigger_chain": [], "display_only_rules": [],
        }
    rules = normalize_regulation(profile)
    decision = RegulationEngine(profile, allow_simulated=False).evaluate(context)
    decision_payload = decision.to_dict()
    triggered = set(decision.rule_ids)
    effects = []
    for rule in rules:
        if rule["rule_id"] in triggered:
            effects.append({
                "rule_id": rule["rule_id"],
                "trigger": decision.reason_code,
                "planning_effect": "BLOCK_OR_DEFER" if rule["hard_constraint"] else "DISPLAY_GUIDANCE",
                "explanation": decision.message,
            })
    if decision.status in {"BLOCKED", "REQUIRES_STATION"}:
        status = decision.status
    elif decision.status == "REQUIRES_REST":
        status = "REQUIRES_REST"
    elif decision.status in {"UNRESOLVED_INPUT", "UNCONFIGURED"}:
        status = "POLICY_NOT_VERIFIED"
    else:
        status = "EVALUATED"
    return {
        "status": status,
        "reason_code": decision.reason_code,
        "profile": {
            "profile_id": profile.profile_id,
            "jurisdiction": profile.jurisdiction,
            "source": profile.source,
            "source_url": profile.source_url,
            "authority_status": profile.profile_kind,
            "verified": profile.verified,
        },
        "rules": rules,
        "decision": decision_payload,
        "trigger_chain": [
            "source",
            "normalized_condition",
            "evaluation",
            "trigger",
            "planning_effect",
            "explanation",
        ],
        "effects": effects,
        "display_only_rules": [r["rule_id"] for r in rules if r["display_only"]],
    }


def build_rest_plan(regulation_plan: dict, *, station_plan: dict) -> dict:
    decision = regulation_plan.get("decision") or {}
    decision_status = decision.get("status")
    rule_ids = decision.get("rule_ids") or []
    if decision_status == "REQUIRES_REST" and regulation_plan.get("status") == "REQUIRES_REST":
        # No numeric duration is accepted unless it is carried by an
        # authoritative rule.  Existing profiles intentionally leave this
        # unresolved, so this branch is only activated by a future validated
        # rule with an explicit duration.
        return {
            "status": "MANDATORY_REST_REQUIRES_CONFIGURED_DURATION",
            "rest_required": True,
            "rest_recommended": True,
            "recommended_duration_minutes": None,
            "time": None,
            "station": station_plan.get("selected"),
            "reason": decision.get("message"),
            "triggered_rules": rule_ids,
            "trigger_type": "MANDATORY",
        }
    if decision_status == "UNRESOLVED_INPUT" and regulation_plan.get("profile"):
        qualitative = any(
            rule.get("rule_type") == "QUALITATIVE_REQUIREMENT"
            and rule.get("display_only")
            for rule in regulation_plan.get("rules", [])
        )
        return {
            "status": "POLICY_NOT_VERIFIED",
            "rest_required": False,
            "rest_recommended": bool(qualitative),
            "recommended_duration_minutes": None,
            "time": None,
            "station": None,
            "reason": decision.get("message") or "Required policy input is unresolved.",
            "triggered_rules": rule_ids,
            "trigger_type": "RECOMMENDED" if qualitative else None,
        }
    return {
        "status": "POLICY_NOT_VERIFIED" if not regulation_plan.get("profile") else "NOT_TRIGGERED",
        "rest_required": False,
        "rest_recommended": False,
        "recommended_duration_minutes": None,
        "time": None,
        "station": None,
        "reason": "No authoritative rule triggered a rest transition.",
        "triggered_rules": rule_ids,
        "trigger_type": None,
    }
