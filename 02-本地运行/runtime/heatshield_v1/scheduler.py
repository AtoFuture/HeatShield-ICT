"""Multi-task heat-aware scheduling.

Objective (all coefficients in config.yaml, none hard-coded):

    J = alpha * (total_travel_minutes + total_waiting_minutes)
      + beta  * cumulative_exposure            (travel + wait + service)
      + gamma * total_lateness_minutes
      + delta * uncompleted_priority_penalty

Service time counts. A worker standing at a task point is exposed for the whole
`service_minutes`; only counting walking would systematically understate
exposure for exactly the tasks that take longest.

Four solvers are implemented so the comparison in the report is between real
algorithms, not between a real one and a straw man:

    nearest_neighbour      greedy by travel time
    tsp_distance           OR-Tools ordering on distance alone
    heatshield_balanced    best of {OR-Tools, nearest-neighbour} ordering
                           + time-dependent heat refinement
                           + local search on the full objective
    heatshield_exposure    same, but the heat term dominates

That first claim was false for as long as it stood here. `tsp_distance` fell
back to nearest-neighbour on every run — so the "distance-only TSP" baseline was
a second copy of the greedy row, and the heat-aware methods were measured
against it. See `_order_with_provenance` and the note in `ortools_order`.

Rest stops: the v0 project has no real Hangzhou rest-station data, so nothing is
invented. Optional `rest_points.geojson` is honoured if the user supplies it;
otherwise the only available option is SIMULATED cooling candidates, which are
labelled as such everywhere they surface.
"""

from __future__ import annotations

import math

import copy
import time as _time

import numpy as np
import pandas as pd

from .common import CFG, ensure_dirs, paths, write_json
from .routing import BUCKET_NS, HeatLookup, RoadGraph, route, route_many

# ------------------------------------------------------- optimality disclosure
#
# §十八: return `FEASIBLE_NOT_PROVEN_OPTIMAL` rather than letting a heuristic be
# read as a solved optimisation problem. There is exactly one value, because
# there is exactly one true statement about these four methods: none of them
# proves that its sequence minimises J.
#
#   nearest_neighbour      constructive greedy. No search at all.
#   tsp_distance           OR-Tools GUIDED_LOCAL_SEARCH on the arc costs. A
#                          metaheuristic: it stops on `ortools_solution_limit`
#                          and returns the best tour it happens to hold. On the
#                          6-task demo set it is *beaten* by the greedy sweep,
#                          which is the clearest possible evidence that its
#                          result is not an optimum of anything this table
#                          measures.
#   heatshield_balanced    first-improvement descent over relocate/swap/2-opt
#   heatshield_exposure    from a seed. First improvement, so it stops at the
#                          first local optimum the move order reaches.
#
# The `tsp_distance` row is the one that reads as "the optimum" — it is the
# baseline every percentage is measured against, and a reader who takes its name
# at face value will take the denominator's optimality on faith. It is not
# optimal, and the comparison table says so in its own column.
OPTIMALITY_FEASIBLE = "FEASIBLE_NOT_PROVEN_OPTIMAL"

# Ordered most-specific first: the heat-aware methods run an OR-Tools seed
# *through* a local search, so `"ortools seed + local_search"` matches two of
# these and the description that belongs on the result is the search that
# produced the final sequence, not the one that produced its starting point.
_ENGINE_NOTES = (
    (("local_search",),
     "热感知方法是在一个种子序列上的首次改进下降（relocate / swap / 2-opt），"
     "停在该移动顺序遇到的第一个局部最优；OR-Tools 或最近邻只提供了起点。"),
    (("ortools", "tsp_distance"),
     "OR-Tools 那一行跑的是 GUIDED_LOCAL_SEARCH 元启发式，按解数量上限"
     "（ortools_solution_limit）停止并返回当时最好的序列，不是分支定界的证明。"),
    (("nearest_neighbour",),
     "最近邻是构造式贪心，没有任何搜索过程。"),
)


def _optimality_note(engine: str, timed_out: bool) -> str:
    """Why this result is not a proven optimum, named for this row's method.

    Per-engine rather than one generic sentence: a reader asking "then which
    part of this is the heuristic?" should get an answer about the row in front
    of them, not a disclaimer about the software in general.
    """
    why = "本系统没有实现任何可证明全局最优的求解器。"
    for keys, text in _ENGINE_NOTES:
        if any(k in engine for k in keys):
            why = text
            break
    note = (f"{OPTIMALITY_FEASIBLE} —— {why}"
            # 「」 rather than markdown emphasis: this string is rendered as
            # text in the web UI, where `**…**` shows up as literal asterisks.
            f"所以这是高质量的「可行解」，不是已证明的全局最优解。")
    if timed_out:
        note += " 本次求解还触发了墙钟上限，搜索被提前截断，结果只代表截断那一刻的最好序列。"
    return note


def solve_budget_seconds(n_tasks: int, cfg: dict | None = None) -> float:
    """The wall-clock safety net for solving `n_tasks` tasks, read from config.

    Scale-aware because the work is: the heat-aware methods price O(n²)
    candidates per pass, so 15 tasks is ~250x the wall time of 6, not 2.5x. A
    single number large enough for 15 would leave a 6-task request able to hang
    for four minutes before anyone found out, which is the failure mode a
    timeout exists to prevent.
    """
    spec = (cfg or CFG)["scheduler"].get("solve_timeout_seconds") or {}
    budget = float(spec.get("default", 60))
    for n, secs in sorted((spec.get("by_task_count") or {}).items(),
                          key=lambda kv: int(kv[0])):
        if n_tasks >= int(n):
            budget = float(secs)
    return budget


# ----------------------------------------------------------------- primitives


def haversine_m(lon1, lat1, lon2, lat2) -> float:
    r = 6371008.8
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dp = p2 - p1
    dl = np.radians(lon2 - lon1)
    a = np.sin(dp / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dl / 2) ** 2
    return float(2 * r * np.arcsin(np.sqrt(a)))


# A rest stop travels through `simulate` exactly like a task — it has a node, a
# service time and a road to price — but it is not work, so it must not reach
# `completed`/`n_completed`, which count inspection tasks. Before this marker
# existed, `insert_rest_stops` handed `simulate` bare stop dicts with no
# `task_id` at all and the rest-policy experiment died with `KeyError`.
_STOP_KINDS = ("rest_point", "simulated_cooling_point")


def _is_rest_stop(task: dict) -> bool:
    return task.get("kind") in _STOP_KINDS


class Solver:
    """Multi-task scheduler over the road graph.

    Builds a route sequence for a list of tasks and prices it with `simulate`.
    Every leg is priced at the RHES field of its *actual* departure bucket, so
    the schedule is time-dependent: inserting a task changes when the following
    legs start, which changes their exposure.

    Everything here is a **simulated** plan over synthetic task lists. The
    objective is a weighted sum of travel minutes, modelled RHES-minutes,
    lateness and uncompleted priority — a scheduling cost, not a safety limit.
    """

    def __init__(self, cfg: dict | None = None, graph: RoadGraph | None = None,
                 heat: HeatLookup | None = None):
        self.cfg = cfg or CFG
        self.graph = graph
        self.heat = heat
        self._route_cache: dict[tuple, dict] = {}
        self._bucket_proto_cache: dict[tuple, tuple[dict, int]] = {}
        self._bucket_min_rhes: dict[tuple, float] = {}
        self._cache_hits = 0
        self._cache_miss = 0
        # A schedule request gets a fresh memo table.  The process cache remains
        # a bounded-by-use warm cache, but every key is namespaced by the
        # routing/RHES snapshot supplied by the caller so a refreshed snapshot
        # can never reuse an old leg accidentally.
        self._request_route_cache: dict[tuple, dict] | None = None
        self._request_cache_namespace: tuple = ("runtime-data-v1", "default")
        self._request_cache_hits = 0
        self._request_cache_misses = 0
        # Distance from the last scenario depot to the road node it was resolved
        # to. Set by `_depot_node`; initialised so reading it is never an
        # AttributeError and a stale value is never mistaken for a fresh one.
        self.depot_snap_m: float = 0.0
        # Wall-clock deadline for the *current* solve, and whether it fired.
        # Set by `solve`, read by `local_search` once per pass and by `solve`
        # when it writes the result. Instance state rather than a fourth return
        # value because `local_search`'s 3-tuple is consumed in three places
        # (including `compare`), and threading one boolean through all of them
        # buys nothing a per-solve field does not.
        self._deadline: float | None = None
        self._timed_out = False

    # ------------------------------------------------------------------ routing
    @staticmethod
    def _dep_key(departure) -> int:
        """Exact departure instant, in ns, as a cache key.

        This was `bucket_key(departure, 15)` — the 15-minute bucket — on the
        theory that the heat field is bucketed so two departures in one bucket
        cost the same. They do not: a leg is priced edge by edge at
        `departure + cumulative travel`, so a 7-minute leg leaving at 02:00
        stays inside bucket 0200 while the same leg leaving at 02:09 crosses
        into 0215 and genuinely costs more. Measured on a 5.58 km leg: 4 589.13
        against 4 615.51 RHES·min, 26.4 apart, with an **identical** 105-edge
        path and identical distance — the difference is entirely *when*.

        So the key said "same bucket, same answer" about a value that depends
        on the exact minute, and the answer became whichever departure was
        asked for first. In the pipeline that is invisible (one Solver, one
        pass), but the API keeps its Solver for the life of the process, so
        `/api/schedule/compare` returned 24 703.5 or 24 703.4 RHES·min for the
        same scenario depending on which requests the server had served before
        it. A fresh process returned the other one.
        """
        t = pd.Timestamp(departure)
        if t.tzinfo is None:
            t = t.tz_localize("UTC")
        else:
            t = t.tz_convert("UTC")
        return t.value

    def begin_request_cache(self, namespace, *, cancelled=None) -> None:
        """Start request-local route memoization with an explicit data scope."""
        self._request_cancelled = cancelled
        self._request_route_cache = {}
        self._request_cache_namespace = tuple(namespace)
        self._request_cache_hits = 0
        self._request_cache_misses = 0

    def end_request_cache(self) -> dict:
        """Return request-local cache counters and release its references."""
        result = {
            "hits": int(self._request_cache_hits),
            "misses": int(self._request_cache_misses),
            "lookups": int(self._request_cache_hits + self._request_cache_misses),
            "namespace": list(self._request_cache_namespace),
        }
        self._request_cancelled = None
        self._request_route_cache = None
        self._request_cache_namespace = ("runtime-data-v1", "default")
        self._request_cache_hits = 0
        self._request_cache_misses = 0
        return result

    def _route_cache_key(self, src_node, dst_node, departure,
                         lambda_heat) -> tuple:
        """Key all route reuse by snapshot, mode, exact time and lambda."""
        return (
            self._request_cache_namespace,
            "time-dependent-road-v1",
            int(src_node),
            int(dst_node),
            self._dep_key(departure),
            round(float(lambda_heat), 4),
        )

    def _check_cancelled(self) -> None:
        # Finish the current routing call, then unwind normally so the request
        # cache and solver lock are released. Never publish a truncated solution.
        cancelled = getattr(self, "_request_cancelled", None)
        if cancelled is not None and cancelled():
            from concurrent.futures import CancelledError
            raise CancelledError()

    def _leg(self, src_node, dst_node, departure, lambda_heat) -> dict:
        self._check_cancelled()
        dep_ns = self._dep_key(departure)
        lam_r = round(float(lambda_heat), 4)
        key = (
            self._request_cache_namespace,
            "time-dependent-road-v1",
            int(src_node),
            int(dst_node),
            dep_ns,
            lam_r,
        )
        if self._request_route_cache is not None:
            hit = self._request_route_cache.get(key)
            if hit is not None:
                self._cache_hits += 1
                self._request_cache_hits += 1
                return hit
        hit = self._route_cache.get(key)
        if hit is not None:
            self._cache_hits += 1
            if self._request_route_cache is not None:
                self._request_route_cache[key] = hit
                self._request_cache_hits += 1
            return hit

        # Exact bucket-interval reuse:
        # First, for lambda_heat == 0.0 edge costs are strictly time-invariant,
        # AND if the path stays inside bucket b its exposure is also bucket-constant!
        b = dep_ns // BUCKET_NS
        b_end = (b + 1) * BUCKET_NS
        bkey = (
            self._request_cache_namespace,
            "bucket-proto-v1",
            int(src_node),
            int(dst_node),
            int(b),
            lam_r,
        )
        proto_entry = (self._bucket_proto_cache.get(bkey)
                       if self._bucket_proto_cache is not None else None)
        if proto_entry is not None:
            proto, dur_ns = proto_entry
            min_rhes_key = (self._request_cache_namespace, int(b))
            min_rhes_b = self._bucket_min_rhes.get(min_rhes_key)
            if min_rhes_b is None:
                rmap = self.heat.rhes_map(pd.Timestamp(int(b) * BUCKET_NS, tz="UTC"))
                finite_vals = [float(v) for v in rmap.values() if np.isfinite(v)]
                min_rhes_b = min(finite_vals) if finite_vals else 0.0
                self._bucket_min_rhes[min_rhes_key] = min_rhes_b
            min_mult = 1.0 + lam_r * max(min_rhes_b, 0.0) / 100.0
            if dep_ns + dur_ns <= b_end and (
                lam_r == 0.0 or proto["objective"] <= ((b_end - dep_ns) / 60e9) * min_mult
            ):
                t_dep = pd.Timestamp(departure)
                tz = t_dep.tzinfo or "UTC"
                if t_dep.tzinfo is None:
                    t_dep = t_dep.tz_localize("UTC")
                t_arr = pd.Timestamp(dep_ns + dur_ns, tz="UTC").tz_convert(tz)
                reused = {
                    **proto,
                    "departure_utc": t_dep.isoformat(),
                    "arrival_utc": t_arr.isoformat(),
                }
                self._cache_hits += 1
                self._route_cache[key] = reused
                if self._request_route_cache is not None:
                    self._request_route_cache[key] = reused
                    self._request_cache_hits += 1
                return reused

        self._cache_miss += 1
        if self._request_route_cache is not None:
            self._request_cache_misses += 1
        r = route(self.graph, self.heat, src_node, dst_node, departure,
                  lambda_heat=lambda_heat, cfg=self.cfg)
        self._check_cancelled()
        self._store_leg_result(src_node, dst_node, dep_ns, lam_r, r)
        return r

    def _store_leg_result(self, src_node: int, dst_node: int, dep_ns: int,
                          lam_r: float, r: dict) -> None:
        if not r.get("found"):
            return
        key = (
            self._request_cache_namespace,
            "time-dependent-road-v1",
            int(src_node),
            int(dst_node),
            dep_ns,
            lam_r,
        )
        self._route_cache[key] = r
        if self._request_route_cache is not None:
            self._request_route_cache[key] = r
        if self._bucket_proto_cache is not None:
            b = dep_ns // BUCKET_NS
            b_end = (b + 1) * BUCKET_NS
            arr_ns = pd.Timestamp(r["arrival_utc"]).tz_convert("UTC").value
            dur_ns = arr_ns - dep_ns
            if dep_ns + dur_ns <= b_end:
                bkey = (
                    self._request_cache_namespace,
                    "bucket-proto-v1",
                    int(src_node),
                    int(dst_node),
                    int(b),
                    lam_r,
                )
                if bkey not in self._bucket_proto_cache:
                    self._bucket_proto_cache[bkey] = (r, dur_ns)
                rev_bkey = (
                    self._request_cache_namespace,
                    "bucket-proto-v1",
                    int(dst_node),
                    int(src_node),
                    int(b),
                    lam_r,
                )
                if rev_bkey not in self._bucket_proto_cache:
                    rev_r = {
                        **r,
                        "origin_node": int(dst_node),
                        "dest_node": int(src_node),
                        "snap_distance_origin_m": r.get("snap_distance_dest_m", 0.0),
                        "snap_distance_dest_m": r.get("snap_distance_origin_m", 0.0),
                        "edge_ids": list(reversed(r["edge_ids"])),
                        "edge_index": list(reversed(r["edge_index"])),
                        "edge_rhes": list(reversed(r["edge_rhes"])),
                        "edge_minutes": list(reversed(r["edge_minutes"])),
                        "edge_length_m": list(reversed(r["edge_length_m"])),
                    }
                    self._bucket_proto_cache[rev_bkey] = (rev_r, dur_ns)

    # --------------------------------------------------------------- simulation
    def _stationary_exposure(self, road_id, start, end) -> float:
        """Integrate RHES·minutes over [start, end) at existing field boundaries.

        Use the same 15-minute fields as routing. In particular, a long service
        cannot inherit the arrival field after that field's validity has ended.
        Missing road scores retain the legacy lookup convention (zero); callers
        prepare real work on the scored graph, and rest facilities are separate
        experimental inputs rather than claimed measured cooling benefits.
        """
        cursor, finish = _as_utc(start), _as_utc(end)
        exposure = 0.0
        while cursor < finish:
            boundary = pd.Timestamp((cursor.value // BUCKET_NS + 1) * BUCKET_NS, tz="UTC")
            stop = min(boundary, finish)
            h = self.heat.rhes_map(cursor).get(road_id, np.nan)
            h_eff = float(h) if np.isfinite(h) else 0.0
            exposure += h_eff * ((stop - cursor).total_seconds() / 60.0)
            cursor = stop
        return float(exposure)

    @staticmethod
    def _service_start(task, arrival, anchor):
        earliest = _parse_hhmm(task.get("earliest"), anchor) if task.get("earliest") else None
        return _as_utc(max(arrival, earliest) if earliest is not None else arrival)

    def simulate(self, sequence: list[dict], depot, start_time, lambda_heat: float,
                 include_rest: bool = False, budget: float | None = None) -> dict:
        """Walk the sequence in order, pricing every leg at its actual entry time.

        `budget` is a search accelerator, not a scheduling parameter. Every term
        of the objective — travel minutes, exposure, lateness, uncompleted
        priority — only ever grows along the walk, so the running partial sum is
        a valid lower bound on the final objective. When it exceeds `budget` the
        walk stops and returns `{"pruned": True, "objective": inf}` **without the
        rest of the result shape**. Callers that pass `budget` may only read
        `objective`; every other caller passes nothing and gets the full result
        exactly as before.
        """
        sc = self.cfg["scheduler"]
        obj = sc["objectives"]
        t = pd.Timestamp(start_time)
        if t.tzinfo is None:
            t = t.tz_localize("UTC")
        # Windows are resolved against the PLAN START, not against the running
        # arrival time. Anchoring on the arrival was a real bug: `_parse_hhmm`
        # rolls a clock time forward one day when it sits more than 12 h before
        # its anchor, so a deadline that had already passed got moved to
        # tomorrow and reported as met. A deadline that is impossible must stay
        # impossible and show up as lateness.
        anchor = t

        a_t, b_e = float(obj["alpha_travel"]), float(obj["beta_exposure"])
        g_l, d_u = float(obj["gamma_lateness"]), float(obj["delta_uncompleted"])
        # The partial sum is only a lower bound if no coefficient is negative.
        can_prune = budget is not None and min(a_t, b_e, g_l, d_u) >= 0.0

        cur = self._depot_node(depot)[0]
        travel_min = 0.0
        travel_expo = 0.0
        service_expo = 0.0
        waiting_min = 0.0
        waiting_expo = 0.0
        service_min = 0.0
        lateness = 0.0
        uncompleted_priority = 0.0
        legs, timeline = [], []
        completed = []

        speed_ms = float((self.cfg.get("routing") or {}).get("walking_speed_ms", 1.3))
        inv_spd_min = 1.0 / (max(speed_ms, 1e-6) * 60.0)
        node_x = self.graph._node_x if self.graph is not None else None
        node_y = self.graph._node_y if self.graph is not None else None

        for seq_idx, task in enumerate(sequence):
            dst = task["node"]
            if can_prune and node_x is not None:
                # Exact admissible pre-routing bound: straight-line walking time for each
                # remaining leg in sequence[seq_idx:], avoiding expensive A* misses on doomed tours.
                lb_travel = 0.0
                prev_n = cur
                for rem_t in sequence[seq_idx:]:
                    rn = rem_t["node"]
                    lb_travel += math.hypot(node_x[prev_n] - node_x[rn], node_y[prev_n] - node_y[rn]) * inv_spd_min
                    prev_n = rn
                if (a_t * (travel_min + waiting_min + lb_travel)
                        + b_e * (travel_expo + service_expo + waiting_expo)
                        + g_l * lateness + d_u * uncompleted_priority) > budget:
                    return _PRUNED
            leg = self._leg(cur, dst, t, lambda_heat)
            if not leg.get("found"):
                uncompleted_priority += float(task.get("priority", 1))
                if can_prune and d_u * uncompleted_priority > budget:
                    return _PRUNED
                timeline.append({**task, "status": "unreachable"})
                continue
            arrive = pd.Timestamp(leg["arrival_utc"])
            travel_min += leg["travel_minutes"]
            travel_expo += leg["exposure_rhes_minutes"]
            svc = float(task.get("service_minutes", 0.0))
            service_start = self._service_start(task, arrive, anchor)
            step_waiting = (service_start - arrive).total_seconds() / 60.0
            finish = service_start + pd.Timedelta(minutes=svc)
            step_waiting_expo = self._stationary_exposure(task.get("road_id"), arrive, service_start)
            step_service_expo = self._stationary_exposure(task.get("road_id"), service_start, finish)
            waiting_min += step_waiting
            waiting_expo += step_waiting_expo
            service_min += svc
            h = self.heat.rhes_map(arrive).get(task.get("road_id"), np.nan)
            h_eff = float(h) if np.isfinite(h) else 0.0
            service_expo += step_service_expo

            late = 0.0
            latest = task.get("latest")
            if latest:
                lt = _parse_hhmm(latest, anchor)
                # Legacy scenarios use latest arrival. DailyTaskPlan explicitly
                # supplies latest_finish, which must include service duration.
                window_event = finish if task.get("latest_is_finish") else service_start
                if lt is not None and window_event > lt:
                    late = (window_event - lt).total_seconds() / 60.0
            lateness += late

            if can_prune and (a_t * (travel_min + waiting_min)
                              + b_e * (travel_expo + service_expo + waiting_expo)
                              + g_l * lateness + d_u * uncompleted_priority) > budget:
                return _PRUNED

            t = finish
            legs.append(leg)
            is_stop = _is_rest_stop(task)
            if not is_stop:
                completed.append(task["task_id"])
            timeline.append({
                "task_id": task["task_id"], "status": "done",
                "arrival_utc": arrive.isoformat(),
                "service_start_utc": service_start.isoformat(),
                "departure_utc": t.isoformat(),
                "service_minutes": svc, "travel_minutes": leg["travel_minutes"],
                "waiting_minutes": step_waiting,
                "waiting_exposure": step_waiting_expo,
                "travel_exposure": leg["exposure_rhes_minutes"],
                "service_exposure": step_service_expo,
                "rhes_at_arrival": round(h_eff, 1),
                "lateness_minutes": float(late),
                "distance_m": leg["distance_m"],
                "road_id": task.get("road_id"),
                **({"kind": task["kind"], "simulated": task.get("simulated")}
                   if is_stop else {}),
            })
            cur = dst

        total_expo = travel_expo + service_expo + waiting_expo
        J = (obj["alpha_travel"] * (travel_min + waiting_min)
             + obj["beta_exposure"] * total_expo
             + obj["gamma_lateness"] * lateness
             + obj["delta_uncompleted"] * uncompleted_priority)
        return {
            "sequence": [t_["task_id"] for t_ in sequence],
            "completed": completed,
            # Stops are never "uncompleted work" — they are not work at all.
            "uncompleted": [t["task_id"] for t in sequence
                            if t["task_id"] not in completed and not _is_rest_stop(t)],
            "n_completed": len(completed),
            "total_travel_minutes": float(travel_min),
            "total_service_minutes": float(service_min),
            "total_waiting_minutes": float(waiting_min),
            "total_elapsed_minutes": float((t - anchor).total_seconds() / 60.0),
            "total_lateness_minutes": float(lateness),
            "travel_exposure": float(travel_expo),
            "service_exposure": float(service_expo),
            "waiting_exposure": float(waiting_expo),
            "total_exposure": float(total_expo),
            "on_time_completed": sum(1 for event in timeline if event.get("task_id") in completed
                                     and event.get("lateness_minutes", 0) <= 0),
            "window_violations": sum(1 for event in timeline if event.get("task_id") in completed
                                     and event.get("lateness_minutes", 0) > 0),
            "time_accounting": "wait-service-integral-v2",
            "total_distance_km": float(sum(l["distance_m"] for l in legs) / 1000.0),
            "max_segment_rhes": float(max([l["max_rhes"] for l in legs], default=np.nan)),
            "average_rhes": float(np.nanmean([l["mean_rhes"] for l in legs])) if legs else float("nan"),
            "objective": float(J),
            "start_utc": pd.Timestamp(start_time).isoformat(),
            "end_utc": t.isoformat(),
            "timeline": timeline,
            "legs": [{"from": l["origin_node"], "to": l["dest_node"],
                      "distance_km": l["distance_km"], "minutes": l["travel_minutes"],
                      "exposure": l["exposure_rhes_minutes"],
                      "edge_ids": l["edge_ids"], "edge_index": l["edge_index"]}
                     for l in legs],
        }

    # --------------------------------------------------------------- solvers
    def nearest_neighbour(self, tasks, depot, start_time, lambda_heat) -> list[dict]:
        remaining = list(tasks)
        out = []
        cur = self._depot_node(depot)[0]
        t = pd.Timestamp(start_time)
        if t.tzinfo is None:
            t = t.tz_localize("UTC")
        while remaining:
            best, best_leg = None, None
            for task in remaining:
                leg = self._leg(cur, task["node"], t, lambda_heat)
                if not leg.get("found"):
                    continue
                if best_leg is None or leg["objective"] < best_leg["objective"]:
                    best, best_leg = task, leg
            if best is None:
                out.extend(remaining)
                break
            out.append(best)
            remaining.remove(best)
            t = self._service_start(best, pd.Timestamp(best_leg["arrival_utc"]), _as_utc(start_time)) + pd.Timedelta(
                minutes=float(best.get("service_minutes", 0.0)))
            cur = best["node"]
        return out

    def _depot_node(self, depot) -> tuple[int, float]:
        """Resolve a scenario depot to a graph node, and record the snap distance.

        There used to be two answers to "where does the crew start". `simulate`
        snapped the depot to its nearest node unconditionally; `ortools_order`
        built its seed matrix by handing the raw coordinate to `route()`, which
        enforces `snap_tolerance_m` (60 m) and returns `found: False` beyond it.
        A depot 97 m from a road - the 6-task demo set's, whose depot is the
        centroid of six scattered tasks - was therefore routable in the objective
        and unreachable in the seed: every depot arc priced at the 1e6 sentinel,
        OR-Tools could serve no task at all, and it returned an empty order that
        `solve` read as "OR-Tools is unavailable". The row named `tsp_distance`
        was nearest-neighbour, and the heat-aware methods were seeded from it.

        The rule now lives here and both callers use it, so the seed and the
        objective cannot describe different instances.
        """
        if isinstance(depot, (int, np.integer)):
            self.depot_snap_m = 0.0
            return int(depot), 0.0
        node, d = self.graph.nearest_node(*depot)
        self.depot_snap_m = float(d)
        return int(node), float(d)

    def distance_matrix_minutes(self, points: list, lambda_heat: float = 0.0,
                                departure=None, *, return_objectives: bool = False):
        """Pairwise travel minutes (and optionally heat-weighted objectives)."""
        n = len(points)
        m = np.zeros((n, n))
        obj_m = np.zeros((n, n))
        dep = departure or pd.Timestamp("2026-07-20T02:00:00", tz="UTC")
        dep_ns = self._dep_key(dep)
        lam_r = round(float(lambda_heat), 4)
        all_int = all(isinstance(p, (int, np.integer)) for p in points)

        for i in range(n):
            if all_int:
                self._check_cancelled()
                src = int(points[i])
                missing_j: list[int] = []
                for j in range(n):
                    if i == j:
                        continue
                    dst = int(points[j])
                    key = (
                        self._request_cache_namespace,
                        "time-dependent-road-v1",
                        src, dst, dep_ns, lam_r,
                    )
                    hit = (self._request_route_cache.get(key)
                           if self._request_route_cache is not None else None)
                    if hit is None:
                        hit = self._route_cache.get(key)
                    if hit is not None:
                        self._cache_hits += 1
                        if self._request_route_cache is not None:
                            self._request_route_cache[key] = hit
                            self._request_cache_hits += 1
                        m[i, j] = hit["travel_minutes"]
                        obj_m[i, j] = hit["objective"]
                    else:
                        missing_j.append(j)
                if missing_j:
                    target_nodes = [int(points[j]) for j in missing_j]
                    batch = route_many(
                        self.graph, self.heat, src, target_nodes, dep,
                        lambda_heat=lambda_heat, cfg=self.cfg,
                    )
                    self._check_cancelled()
                    self._cache_miss += len(missing_j)
                    if self._request_route_cache is not None:
                        self._request_cache_misses += len(missing_j)
                    for j in missing_j:
                        leg = batch.get(int(points[j])) or {"found": False}
                        if leg.get("found"):
                            self._store_leg_result(src, int(points[j]), dep_ns, lam_r, leg)
                            m[i, j] = leg["travel_minutes"]
                            obj_m[i, j] = leg["objective"]
                        else:
                            m[i, j] = 1e6
                            obj_m[i, j] = 1e6
                continue

            for j in range(n):
                if i == j:
                    continue
                leg = self._leg(points[i], points[j], dep, lambda_heat)
                if leg.get("found"):
                    m[i, j] = leg["travel_minutes"]
                    obj_m[i, j] = leg["objective"]
                else:
                    m[i, j] = 1e6
                    obj_m[i, j] = 1e6
        return (m, obj_m) if return_objectives else m

    def _routing_params(self):
        """The OR-Tools stopping rule. Counted in solutions, not in seconds.

        This was `time_limit.FromSeconds(2)` — a WALL-CLOCK budget, so the tour
        depended on what else the machine was doing. On the 15-task demo the
        drift ran to about one percentage point, the same size as the effect the
        row exists to show, and `/live` — the endpoint whose entire job is to
        demonstrate that the precomputed payload is a real solve and not a
        recording — disagreed with the payload on 8 fields. Two clicks on the
        same scenario could give two answers, which is the one thing a
        reproducibility demo cannot do.

        The replacement is `solution_limit`: stop after N solutions have been
        found. That counts work, not seconds, so identical input gives an
        identical tour on an idle machine and on a loaded one.

        N = 2000 is a 10x margin over measured convergence, not a tuned value.
        Probing the three demo sizes at 200 / 1000 / 5000 / 20000 found the
        search returning the *same tour* as the 2-second wall clock from 200
        solutions onward and never improving on it — at 6, 10 and 15 tasks — so
        the budget is set well past the point where more search buys anything,
        and the wall clock at 15 tasks falls from ~7 s to ~0.7 s.

        Not `max_deterministic_time`: the installed OR-Tools (9.15) does not
        expose that field, and reaching for it would have raised on every solve.
        Exposed as a method so a test can assert the stopping rule itself rather
        than infer it from a result — the failure only appears under load, which
        is exactly why the previous check passed while the defect was live.
        """
        from ortools.constraint_solver import routing_enums_pb2, pywrapcp

        sch = self.cfg["scheduler"]
        params = pywrapcp.DefaultRoutingSearchParameters()
        params.first_solution_strategy = (
            routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC)
        params.local_search_metaheuristic = (
            routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH)
        params.solution_limit = int(sch.get("ortools_solution_limit", 2000))
        return params

    def ortools_order(self, tasks, depot, start_time, lambda_heat) -> list[dict] | None:
        """OR-Tools TSP with time windows, service times and optional disjunctions."""
        try:
            from ortools.constraint_solver import routing_enums_pb2, pywrapcp
        except Exception:
            return None

        n = len(tasks)
        if n == 0:
            return []
        # The depot is resolved to a node exactly as `simulate` resolves it, so
        # the seed optimises the same instance the objective scores.
        points = [self._depot_node(depot)[0]] + [t["node"] for t in tasks]
        mat, obj_mat = self.distance_matrix_minutes(
            points, lambda_heat=lambda_heat, departure=start_time, return_objectives=True)
        scale = 100
        alpha = float(self.cfg["scheduler"]["objectives"]["alpha_travel"])
        # Open tour modelling: `simulate` ends at the last task without returning
        # to the depot (`OPEN_TOUR_ENDS_AT_LAST_TASK`). Adding a zero-cost sink
        # node ensures OR-Tools optimises the open path rather than a closed loop.
        sink = len(points)
        n_nodes = len(points) + 1
        cost_source = obj_mat if lambda_heat > 0 else mat
        padded_cost = np.zeros((n_nodes, n_nodes), dtype=float)
        padded_cost[:sink, :sink] = alpha * cost_source
        padded_cost[sink, :sink] = 1e6
        padded_travel = np.zeros((n_nodes, n_nodes), dtype=float)
        padded_travel[:sink, :sink] = mat
        padded_travel[sink, :sink] = 1e6

        int_mat = np.rint(padded_cost * scale).astype(int).tolist()
        travel_mat = np.rint(padded_travel * scale).astype(int).tolist()

        manager = pywrapcp.RoutingIndexManager(n_nodes, 1, [0], [sink])
        routing = pywrapcp.RoutingModel(manager)

        def cb(fr, to):
            return int_mat[manager.IndexToNode(fr)][manager.IndexToNode(to)]

        transit = routing.RegisterTransitCallback(cb)
        routing.SetArcCostEvaluatorOfAllVehicles(transit)

        # Time dimension: service time + time windows. Anchored to the depot start.
        def time_cb(fr, to):
            node = manager.IndexToNode(fr)
            svc = 0 if (node == 0 or node == sink) else int(tasks[node - 1].get("service_minutes", 0) * scale)
            return int(travel_mat[node][manager.IndexToNode(to)] + svc)

        tcb = routing.RegisterTransitCallback(time_cb)
        routing.AddDimension(tcb, 24 * 60 * scale, 24 * 60 * scale, True, "Time")
        dim = routing.GetDimensionOrDie("Time")
        for i, task in enumerate(tasks, start=1):
            idx = manager.NodeToIndex(i)
            e, l = _window_minutes(task, start_time)
            # Only `earliest` becomes a HARD bound here. A `latest` is left soft
            # on purpose: OR-Tools does not see gamma_lateness, so a hard upper
            # bound would delete a task the objective would rather serve late,
            # and `simulate` would never get the chance to price it. Lateness is
            # accounted downstream; this heuristic only needs a feasible start.
            #
            # That is what this comment has said all along, and what `SetRange(e,
            # hi)` did not do — it pinned the upper bound too, so `latest` was
            # hard. While the disjunction price was broken the seed never ran and
            # the difference was invisible; once OR-Tools actually solved, it
            # dropped 2 of scenario B's 10 tasks as infeasible. A dropped task is
            # not a different order, it is a different amount of *work*, so the
            # four methods would have been compared on 8 tasks against 10 —
            # and nearest-neighbour, which serves everything late, would have
            # looked worst for doing the most. Only the lower bound is set.
            if e is not None:
                dim.CumulVar(idx).SetMin(int(e * scale))
            # Every task is droppable at a price, on the same grid as the arc
            # costs above. That is what `uncompleted` means in `simulate`, and a
            # task that cannot be reached has to be droppable whether or not it
            # also has a window. This call used to sit under the `if e is None`
            # guard above, which made a task *without* a window compulsory while
            # one *with* a window was optional — two answers to the same
            # question, and an infeasible solve (which returns None and degrades
            # the entire comparison) in exactly the case disjunctions exist to
            # prevent.
            routing.AddDisjunction([idx], int(self.cfg["scheduler"]["objectives"]["delta_uncompleted"]
                                              * float(task.get("priority", 1)) * scale))

        sol = routing.SolveWithParameters(self._routing_params())
        if sol is None:
            return None
        order, idx = [], routing.Start(0)
        while not routing.IsEnd(idx):
            node = manager.IndexToNode(idx)
            if 0 < node < sink:
                order.append(tasks[node - 1])
            idx = sol.Value(routing.NextVar(idx))
        return order

    def local_search(self, sequence, depot, start_time, lambda_heat, base=None,
                     iterations=None) -> tuple[list[dict], dict, int]:
        """First-improvement descent over relocate / swap / 2-opt on the full objective.

        First improvement, not steepest descent: the move loop breaks on the
        first candidate that beats the incumbent. That is what the break below
        does, and the docstring used to claim otherwise.

        Each candidate is priced with `budget=best_J`, so a move that already
        looks worse after one leg is abandoned instead of being routed to the
        end. The bound is exact — see `simulate`.
        """
        sc = self.cfg["scheduler"]
        iters = iterations or int(sc["local_search_iterations"])
        cur = list(sequence)
        cur_res = base or self.simulate(cur, depot, start_time, lambda_heat)
        best_J = cur_res["objective"]
        # Candidates *priced*, not moves accepted: each one costs a `simulate`
        # (with pruning), so this is the search's work counter. It used to be
        # called `n_moves`, which reads as accepted moves and is a different
        # number — a 10-task solve prices ~438 candidates in <=40 accepted
        # steps, since `local_search_iterations` bounds the *passes*.
        n_candidates = 0
        for _ in range(iters):
            self._check_cancelled()
            # Checked once per pass, not per candidate. A pass is the unit the
            # iteration count already bounds, and testing the clock inside the
            # move loop would make the accepted-move sequence depend on
            # scheduling noise — the same defect `_routing_params` documents for
            # the OR-Tools wall-clock budget. This only ever stops the search
            # *early and visibly*; within the budget the descent is bit-identical
            # to what it was before the deadline existed.
            if self._deadline is not None and _time.time() > self._deadline:
                self._timed_out = True
                break
            improved = False
            for move in _neighbourhood(cur):
                cand = _apply(cur, move)
                res = self.simulate(cand, depot, start_time, lambda_heat, budget=best_J)
                n_candidates += 1
                if res["objective"] < best_J - 1e-9:
                    cur, cur_res, best_J = cand, res, res["objective"]
                    improved = True
                    break
            if not improved:
                break
        return cur, cur_res, n_candidates

    # --------------------------------------------------------------- rest policy
    def insert_rest_stops(self, sequence, depot, start_time, lambda_heat) -> tuple[list, list]:
        """Insert cooling stops once continuous exposure exceeds the configured cap.

        EXPERIMENTAL and off by default. `max_continuous_exposure` is a modelling
        parameter, NOT a medical or occupational limit, and this code does not
        know any such limit.

        Stop locations: real rest points are used only if the user supplies
        `rest_points.geojson`. Otherwise the stop is placed on the lowest-RHES
        road segment within reach, and is returned with `simulated: true` so no
        surface can present it as a real facility.
        """
        rp = self.cfg["scheduler"]["rest_policy"]
        cap = rp.get("max_continuous_exposure") or float(rp.get("default_demo_exposure_cap", 7500.0))
        if not cap or not sequence:
            return sequence, []

        stops, out = [], []
        since_rest = 0.0
        cur = self._depot_node(depot)[0]
        t = pd.Timestamp(start_time)
        if t.tzinfo is None:
            t = t.tz_localize("UTC")

        for task in sequence:
            leg = self._leg(cur, task["node"], t, lambda_heat)
            if leg.get("found"):
                since_rest += leg["exposure_rhes_minutes"]
                t = pd.Timestamp(leg["arrival_utc"])
            if since_rest >= cap:
                stop = self._cool_stop(task, t)
                if stop is not None:
                    leg2 = self._leg(cur, stop["node"], t, lambda_heat)
                    if leg2.get("found"):
                        # One object, appended to both lists. These used to be
                        # two different dicts — `stops` got the enriched copy and
                        # `out` got the bare one — so the sequence handed back to
                        # `simulate` had no `task_id` on its stops and the
                        # rest-policy experiment died there.
                        stop = stop | {
                            "task_id": f"rest-{len(stops) + 1}",
                            "after_task": task["task_id"],
                            "exposure_since_last_rest": round(since_rest, 1),
                            "arrival_utc": leg2["arrival_utc"],
                            "travel_minutes": round(leg2["travel_minutes"], 2),
                        }
                        stops.append(stop)
                        out.append(stop)
                        t = (pd.Timestamp(leg2["arrival_utc"])
                             + pd.Timedelta(minutes=float(stop["service_minutes"])))
                        cur = stop["node"]
                        since_rest = 0.0
            out.append(task)
            svc = float(task.get("service_minutes", 0.0))
            h = self.heat.rhes_map(t).get(task["road_id"], np.nan)
            since_rest += (float(h) if np.isfinite(h) else 0.0) * svc
            t = t + pd.Timedelta(minutes=svc)
            cur = task["node"]
        return out, stops

    def _cool_stop(self, task, t) -> dict | None:
        """Lowest-RHES reachable segment near the task. Clearly labelled simulated."""
        rp = self.cfg["scheduler"]["rest_policy"]
        real = rp.get("rest_points_path")
        if real:
            try:
                import geopandas as gpd
                g = gpd.read_file(real)
                if g.crs is not None and g.crs.to_epsg() == 4326:
                    g = g.to_crs(4326)
                cen = g.geometry.centroid
                d = np.hypot(cen.x - task["lon"], cen.y - task["lat"])
                i = int(np.argmin(d))
                lon, lat = float(cen.x.iloc[i]), float(cen.y.iloc[i])
                node, _ = self.graph.nearest_node(lon, lat)
                return {"kind": "rest_point", "simulated": False, "node": node,
                        "lon": lon, "lat": lat, "service_minutes": 15.0,
                        "name": str(g.iloc[i].get("name", "rest point"))}
            except Exception:
                pass  # fall through to the simulated candidate
        if not rp.get("simulated_cooling_points", True):
            return None

        m = self.heat.rhes_map(t)
        rid = str(task.get("road_id"))
        # Cheapest 3% of roads by RHES, then the one nearest the current task.
        vals = [(k, v) for k, v in m.items() if np.isfinite(v)]
        if not vals:
            return None
        vals.sort(key=lambda kv: kv[1])
        cheap = {k for k, _ in vals[:max(1, len(vals) // 33)]}
        roads = self.graph.roads
        sub = roads[roads.road_id.astype(str).isin(cheap)]
        if sub.empty:
            return None
        cen = sub.geometry.centroid
        from pyproj import Transformer
        tr = Transformer.from_crs(4326, 32651, always_xy=True)
        tr_inv = Transformer.from_crs(32651, 4326, always_xy=True)
        x, y = tr.transform(task["lon"], task["lat"])
        i = int(np.argmin(np.hypot(cen.x.to_numpy() - x, cen.y.to_numpy() - y)))
        row = sub.iloc[i]
        cx, cy = float(cen.x.iloc[i]), float(cen.y.iloc[i])
        lon, lat = tr_inv.transform(cx, cy)
        node, _ = self.graph.nearest_node(lon, lat)
        road_name = str(row.get("road_name") or "").strip() if hasattr(row, "get") else ""
        label_suffix = f" · {road_name}" if road_name and road_name != "nan" else ""
        return {
            "kind": "simulated_cooling_point", "simulated": True, "node": node,
            "lon": float(lon), "lat": float(lat), "service_minutes": 15.0,
            "road_id": str(row.road_id),
            "rhes_here": round(float(m.get(str(row.road_id), np.nan)), 1)
            if np.isfinite(m.get(str(row.road_id), np.nan)) else None,
            "label": f"模拟降温点（非真实驿站）{label_suffix}",
        }

    # ------------------------------------------------------------------ public
    def solve(self, tasks: list[dict], depot, start_time, method: str = "heatshield_balanced",
              lambda_heat: float | None = None, preset: str | None = None,
              include_rest: bool = False, deadline_seconds: float | None = None,
              n_workers: int = 1) -> dict:
        if int(n_workers or 1) > 1:
            return self._solve_multi_worker(
                tasks, depot, start_time, method=method, lambda_heat=lambda_heat,
                include_rest=include_rest, deadline_seconds=deadline_seconds,
                n_workers=int(n_workers),
            )
        lam = {"nearest_neighbour": 0.0, "tsp_distance": 0.0,
               "heatshield_balanced": 1.0, "heatshield_exposure": 5.0}.get(method, 1.0) \
            if lambda_heat is None else lambda_heat
        t0 = _time.time()
        # Safety net, not a stopping rule. The search's real bounds are counted
        # in work (`local_search_iterations` passes, `ortools_solution_limit`
        # solutions) precisely so that identical input gives an identical tour;
        # a wall-clock budget would give that up. So the deadline is set well
        # above the measured worst case per size and is expected never to fire
        # on this hardware — see `solve_timeout_seconds` in config.yaml for the
        # measurements. When it does fire the result says so, rather than
        # returning a truncated search dressed as a finished one.
        self._deadline = None if deadline_seconds is None else t0 + float(deadline_seconds)
        self._timed_out = False
        hits0, misses0 = self._cache_hits, self._cache_miss
        prepared = self._prepare(tasks)
        locked, pending = self._split_locked_completed(prepared)
        rolling_meta = None
        eff_tasks = prepared
        eff_depot = depot
        eff_start = start_time
        if locked and pending:
            locked_sim = self.simulate(locked, depot, start_time, lam)
            eff_tasks = pending
            eff_depot = (float(locked[-1]["lon"]), float(locked[-1]["lat"]))
            eff_start = locked_sim.get("end_utc") or start_time
            rolling_meta = {
                "enabled": True,
                "locked_completed_count": len(locked),
                "reoptimized_pending_count": len(pending),
                "locked_task_ids": [str(t["task_id"]) for t in locked],
            }
        elif locked and not pending:
            res = self.simulate(locked, depot, start_time, lam)
            res["method"] = method
            res["order_engine"] = "rolling_horizon_all_completed"
            res["optimality"] = OPTIMALITY_FEASIBLE
            res["timed_out"] = False
            res["optimality_note"] = _optimality_note("nearest_neighbour", False)
            res["depot_snap_m"] = float(self.depot_snap_m)
            res["lambda_heat"] = lam
            res["solve_seconds"] = _time.time() - t0
            res["route_cache"] = {"hits": 0, "misses": 0, "lifetime_hits": self._cache_hits, "lifetime_misses": self._cache_miss}
            res["n_workers"] = 1
            res["rolling_horizon"] = {
                "enabled": True,
                "locked_completed_count": len(locked),
                "reoptimized_pending_count": 0,
                "locked_task_ids": [str(t["task_id"]) for t in locked],
            }
            return res

        if method == "nearest_neighbour":
            res_seq = self.nearest_neighbour(eff_tasks, eff_depot, eff_start, lam)
            engine = "nearest_neighbour"
            res = self.simulate(res_seq, eff_depot, eff_start, lam)
        elif method == "tsp_distance":
            res_seq, engine = _order_with_provenance(
                self.ortools_order(eff_tasks, eff_depot, eff_start, 0.0),
                self.nearest_neighbour(eff_tasks, eff_depot, eff_start, 0.0))
            res = self.simulate(res_seq, eff_depot, eff_start, lam)
        elif method in ("heatshield_balanced", "heatshield_exposure"):
            ot = self.ortools_order(eff_tasks, eff_depot, eff_start, lam)
            nn = self.nearest_neighbour(eff_tasks, eff_depot, eff_start, lam)
            cand = []
            if ot:
                cand.append(("ortools", ot, self.simulate(ot, eff_depot, eff_start, lam)))
                nn_name = "nearest_neighbour"
            elif ot is None:
                nn_name = "nearest_neighbour (OR-Tools unavailable)"
            else:
                nn_name = "nearest_neighbour (OR-Tools dropped every task)"
            cand.append((nn_name, nn, self.simulate(nn, eff_depot, eff_start, lam)))
            seed, init, res0 = min(cand, key=lambda c: c[2]["objective"])
            engine = f"{seed} seed + local_search"
            res_seq, res, _ = self.local_search(init, eff_depot, eff_start, lam, base=res0)
        else:
            raise ValueError(
                f"unknown scheduling method {method!r}; expected one of "
                f"nearest_neighbour, tsp_distance, heatshield_balanced, "
                f"heatshield_exposure")
        if rolling_meta is not None:
            res_seq = list(locked) + list(res_seq)
            res = self.simulate(res_seq, depot, start_time, lam)
            engine = f"rolling_horizon({len(locked)} locked) + {engine}"
        if include_rest:
            # Re-simulate with the stops in place, so the reported totals include them.
            with_stops, stops = self.insert_rest_stops(res_seq, depot, start_time, lam)
            if stops:
                res = self.simulate(with_stops, depot, start_time, lam)
            res["rest_stops"] = stops
            res["rest_policy_note"] = (
                "Rest stops are EXPERIMENTAL and OFF by default. "
                "`max_continuous_exposure` is a modelling parameter, not a medical "
                "or occupational exposure limit, and this system does not know any "
                "such limit. Simulated stops are not real facilities."
            )

        res["method"] = method
        # Which algorithm actually produced the sequence above. Recorded, not
        # inferred: see `_order_with_provenance`.
        res["order_engine"] = engine
        # Whether the sequence above is *proven* to minimise the objective. It
        # is not, and no method here can be: nearest-neighbour is a constructive
        # greedy, the two heat-aware methods are first-improvement descents on
        # top of a seed, and `tsp_distance` is OR-Tools' GUIDED_LOCAL_SEARCH —
        # a metaheuristic that returns its best tour when the solution counter
        # runs out, not a branch-and-bound proof. The field is written as a
        # constant rather than derived per branch on purpose: a derivation would
        # invite a future branch to return `PROVEN_OPTIMAL` on the strength of
        # "the solver stopped", which is exactly the inference the demo must not
        # make. §十八: 不要把启发式解说成数学上已证明的全局最优解。
        res["optimality"] = OPTIMALITY_FEASIBLE
        res["timed_out"] = bool(self._timed_out)
        res["optimality_note"] = _optimality_note(engine, self._timed_out)
        # How far the scenario's depot had to move to reach the network. A depot
        # the router would refuse is still usable here, and 97 m is not 5 km -
        # but which one it is has to be visible to whoever reads the result.
        res["depot_snap_m"] = float(self.depot_snap_m)
        res["lambda_heat"] = lam
        res["solve_seconds"] = _time.time() - t0
        # The *delta* for this solve, not the process's running total.
        #
        # These counters live on the Solver and never reset, and the Solver is
        # kept for the life of the API process. Reporting the raw counters under
        # a per-response key therefore meant `/api/schedule` returned a number
        # that described every request the server had ever served — the same
        # defect as §10.8 one layer up: a field that reads as "about this
        # answer" but is actually about the process's history. Two identical
        # requests got different `route_cache` values, and neither of them was
        # about the request.
        res["route_cache"] = {"hits": self._cache_hits - hits0,
                              "misses": self._cache_miss - misses0,
                              "lifetime_hits": self._cache_hits,
                              "lifetime_misses": self._cache_miss}
        res["n_workers"] = 1
        if rolling_meta is not None:
            res["rolling_horizon"] = rolling_meta
        return res

    @staticmethod
    def _split_locked_completed(tasks: list[dict]) -> tuple[list[dict], list[dict]]:
        locked: list[tuple[int, str, dict]] = []
        pending: list[dict] = []
        for idx, t in enumerate(tasks):
            cons = t.get("constraints") or {}
            status = str(t.get("execution_status") or cons.get("execution_status") or "").upper()
            if status == "COMPLETED":
                order = int(cons.get("completed_order") or (idx + 1))
                locked.append((order, str(t.get("task_id") or ""), t))
            else:
                pending.append(t)
        locked.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in locked], pending

    def _solve_multi_worker(self, tasks: list[dict], depot, start_time, *,
                            method: str, lambda_heat: float | None,
                            include_rest: bool, deadline_seconds: float | None,
                            n_workers: int) -> dict:
        """Multi-worker fair heat-exposure VRPTW (Min-Max Peak Exposure + Efficiency)."""
        if method not in ("nearest_neighbour", "tsp_distance",
                          "heatshield_balanced", "heatshield_exposure"):
            raise ValueError(
                f"unknown scheduling method {method!r}; expected one of "
                f"nearest_neighbour, tsp_distance, heatshield_balanced, "
                f"heatshield_exposure")
        lam = {"nearest_neighbour": 0.0, "tsp_distance": 0.0,
               "heatshield_balanced": 1.0, "heatshield_exposure": 5.0}[method] \
            if lambda_heat is None else float(lambda_heat)
        m_workers = max(2, min(int(n_workers), 4))
        t0 = _time.time()
        self._deadline = None if deadline_seconds is None else t0 + float(deadline_seconds)
        self._timed_out = False
        hits0, misses0 = self._cache_hits, self._cache_miss
        prepared = self._prepare(tasks)
        locked, pending = self._split_locked_completed(prepared)
        locked_prefixes: list[list[dict]] = [[] for _ in range(m_workers)]
        for idx_lk, lk_task in enumerate(locked):
            cons = lk_task.get("constraints") or {}
            raw_wid = cons.get("completed_worker_id") or lk_task.get("worker_id")
            wid = int(raw_wid) if raw_wid is not None and 1 <= int(raw_wid) <= m_workers else ((idx_lk % m_workers) + 1)
            locked_prefixes[wid - 1].append(lk_task)
        locked_counts = [len(p) for p in locked_prefixes]
        has_locked = bool(locked)

        if has_locked:
            nn_routes = self._multi_nearest_neighbour(
                pending, depot, start_time, lam, m_workers, locked_prefixes=locked_prefixes)
            if method in ("nearest_neighbour", "tsp_distance"):
                routes = nn_routes
                engine = f"rolling_horizon({len(locked)} locked) + multi_nearest_neighbour({m_workers})"
            else:
                fair_w = 0.09 if method == "heatshield_balanced" else 0.22
                best_eval = self._evaluate_team(nn_routes, depot, start_time, lam, fair_w)
                routes, best_eval = self._multi_local_search(
                    nn_routes, depot, start_time, lam, fair_w,
                    base_eval=best_eval, locked_counts=locked_counts)
                engine = f"rolling_horizon({len(locked)} locked) + minmax_fair_local_search({m_workers})"
        elif method == "nearest_neighbour":
            routes = self._multi_nearest_neighbour(prepared, depot, start_time, lam, m_workers)
            engine = f"multi_nearest_neighbour({m_workers})"
        elif method == "tsp_distance":
            ot_routes = self._ortools_multi_order(prepared, depot, start_time, 0.0, m_workers, fair_heat=False)
            if ot_routes:
                routes, engine = ot_routes, f"ortools_vrptw_distance({m_workers})"
            else:
                routes = self._multi_nearest_neighbour(prepared, depot, start_time, 0.0, m_workers)
                engine = f"multi_nearest_neighbour({m_workers}, OR-Tools fallback)"
        else:
            fair_w = 0.09 if method == "heatshield_balanced" else 0.22
            nn_routes = self._multi_nearest_neighbour(prepared, depot, start_time, lam, m_workers)
            ot_routes = self._ortools_multi_order(prepared, depot, start_time, lam, m_workers, fair_heat=True)
            candidates = [("multi_nn", nn_routes, self._evaluate_team(nn_routes, depot, start_time, lam, fair_w))]
            if ot_routes:
                candidates.append(("ortools_vrptw", ot_routes, self._evaluate_team(ot_routes, depot, start_time, lam, fair_w)))
            seed_name, best_routes, best_eval = min(candidates, key=lambda c: c[2]["team_objective"])
            routes, best_eval = self._multi_local_search(
                best_routes, depot, start_time, lam, fair_w, base_eval=best_eval)
            engine = f"{seed_name}({m_workers}) + minmax_fair_local_search"

        worker_sims = []
        all_stops = []
        for w_idx, seq in enumerate(routes, start=1):
            if include_rest and seq:
                seq_stops, stops = self.insert_rest_stops(seq, depot, start_time, lam)
                sim = self.simulate(seq_stops if stops else seq, depot, start_time, lam)
                sim["rest_stops"] = stops
                for s in stops:
                    all_stops.append({**s, "worker_id": w_idx})
            else:
                sim = self.simulate(seq, depot, start_time, lam)
                sim["rest_stops"] = []
            worker_sims.append((w_idx, seq, sim))

        fair_w_report = (0.09 if method == "heatshield_balanced"
                         else 0.22 if method == "heatshield_exposure" else 0.0)
        res = self._aggregate_team_result(
            worker_sims, prepared, start_time, lam, fair_w_report)
        if include_rest:
            res["rest_stops"] = all_stops
        res["method"] = method
        res["order_engine"] = engine
        res["optimality"] = OPTIMALITY_FEASIBLE
        res["timed_out"] = bool(self._timed_out)
        res["optimality_note"] = _optimality_note("local_search" if "local_search" in engine else engine, self._timed_out)
        res["depot_snap_m"] = float(self.depot_snap_m)
        res["lambda_heat"] = lam
        res["solve_seconds"] = _time.time() - t0
        res["route_cache"] = {"hits": self._cache_hits - hits0,
                              "misses": self._cache_miss - misses0,
                              "lifetime_hits": self._cache_hits,
                              "lifetime_misses": self._cache_miss}
        if has_locked:
            res["rolling_horizon"] = {
                "enabled": True,
                "locked_completed_count": len(locked),
                "reoptimized_pending_count": len(pending),
                "locked_task_ids": [str(t["task_id"]) for t in locked],
            }
        return res

    def _multi_nearest_neighbour(self, tasks: list[dict], depot, start_time,
                                 lambda_heat: float, m_workers: int,
                                 *, locked_prefixes: list[list[dict]] | None = None) -> list[list[dict]]:
        remaining = list(tasks)
        depot_node = self._depot_node(depot)[0]
        t0 = _as_utc(start_time)
        routes: list[list[dict]] = [list(locked_prefixes[w]) if locked_prefixes else [] for w in range(m_workers)]
        cur_nodes = [depot_node] * m_workers
        cur_times = [t0] * m_workers
        if locked_prefixes:
            for w in range(m_workers):
                for lk_task in routes[w]:
                    leg = self._leg(cur_nodes[w], lk_task["node"], cur_times[w], lambda_heat)
                    if leg.get("found"):
                        arr = pd.Timestamp(leg["arrival_utc"])
                        svc_start = self._service_start(lk_task, arr, t0)
                        cur_times[w] = svc_start + pd.Timedelta(minutes=float(lk_task.get("service_minutes", 0.0)))
                        cur_nodes[w] = lk_task["node"]
        while remaining:
            # Pick worker that finishes earliest; break ties by worker index.
            w = min(range(m_workers), key=lambda k: (cur_times[k].value, k))
            best, best_leg = None, None
            leg_map = self._batch_legs(
                cur_nodes[w], [int(t["node"]) for t in remaining], cur_times[w], lambda_heat)
            for task in remaining:
                leg = leg_map.get(int(task["node"])) or {"found": False}
                if not leg.get("found"):
                    continue
                if best_leg is None or leg["objective"] < best_leg["objective"]:
                    best, best_leg = task, leg
            if best is None:
                # Assign unreachable tasks round-robin so uncompleted accounting remains exact.
                for idx_rem, rem_task in enumerate(remaining):
                    routes[(w + idx_rem) % m_workers].append(rem_task)
                break
            routes[w].append(best)
            remaining.remove(best)
            arr = pd.Timestamp(best_leg["arrival_utc"])
            svc_start = self._service_start(best, arr, t0)
            cur_times[w] = svc_start + pd.Timedelta(minutes=float(best.get("service_minutes", 0.0)))
            cur_nodes[w] = best["node"]
        return routes

    def _batch_legs(self, src_node: int, dst_nodes: list[int], departure, lambda_heat: float) -> dict[int, dict]:
        """Fetch legs from `src_node` to `dst_nodes`, batching cache misses via `route_many`."""
        self._check_cancelled()
        out: dict[int, dict] = {}
        missing: list[int] = []
        dep_ns = self._dep_key(departure)
        lam_r = round(float(lambda_heat), 4)
        for d in dict.fromkeys(int(x) for x in dst_nodes):
            key = (
                self._request_cache_namespace,
                "time-dependent-road-v1",
                int(src_node),
                d,
                dep_ns,
                lam_r,
            )
            hit = (self._request_route_cache.get(key) if self._request_route_cache is not None else None) or self._route_cache.get(key)
            if hit is not None:
                self._cache_hits += 1
                if self._request_route_cache is not None:
                    self._request_route_cache[key] = hit
                    self._request_cache_hits += 1
                out[d] = hit
            else:
                missing.append(d)
        if missing and self.graph is not None and len(missing) >= 2:
            batch = route_many(
                self.graph, self.heat, int(src_node), missing, departure,
                lambda_heat=lambda_heat, cfg=self.cfg,
            )
            self._check_cancelled()
            self._cache_miss += len(missing)
            if self._request_route_cache is not None:
                self._request_cache_misses += len(missing)
            for d in missing:
                leg = batch.get(d) or {"found": False}
                if leg.get("found"):
                    self._store_leg_result(int(src_node), d, dep_ns, lam_r, leg)
                out[d] = leg
        else:
            for d in missing:
                out[d] = self._leg(int(src_node), d, departure, lambda_heat)
        return out

    def _ortools_multi_order(self, tasks: list[dict], depot, start_time,
                             lambda_heat: float, m_workers: int, *,
                             fair_heat: bool = True) -> list[list[dict]] | None:
        try:
            from ortools.constraint_solver import pywrapcp
        except Exception:
            return None
        if not tasks:
            return [[] for _ in range(m_workers)]
        points = [self._depot_node(depot)[0]] + [t["node"] for t in tasks]
        n = len(points)
        sink = n
        n_nodes = n + 1
        dep = _as_utc(start_time)
        mat = np.zeros((n_nodes, n_nodes), dtype=float)
        obj_mat = np.zeros((n_nodes, n_nodes), dtype=float)
        expo_mat = np.zeros((n_nodes, n_nodes), dtype=float)
        for i in range(n):
            targets = [int(points[j]) for j in range(n) if j != i]
            row_legs = self._batch_legs(int(points[i]), targets, dep, lambda_heat)
            for j in range(n):
                if i == j:
                    continue
                leg = row_legs.get(int(points[j])) or {"found": False}
                if leg.get("found"):
                    mat[i, j] = leg["travel_minutes"]
                    obj_mat[i, j] = leg["objective"]
                    expo_mat[i, j] = leg["exposure_rhes_minutes"]
                else:
                    mat[i, j] = obj_mat[i, j] = expo_mat[i, j] = 1e6
        mat[sink, :sink] = obj_mat[sink, :sink] = expo_mat[sink, :sink] = 1e6

        svc_exposures = [0.0]
        for task in tasks:
            svc_min = float(task.get("service_minutes", 0.0))
            svc_exposures.append(
                self._stationary_exposure(task.get("road_id"), dep, dep + pd.Timedelta(minutes=svc_min))
            )
        svc_exposures.append(0.0)

        scale = 100
        alpha = float(self.cfg["scheduler"]["objectives"]["alpha_travel"])
        cost_src = obj_mat if lambda_heat > 0 else mat
        int_cost = np.rint(alpha * cost_src * scale).astype(int).tolist()
        int_travel = np.rint(mat * scale).astype(int).tolist()
        int_expo = np.rint(expo_mat).astype(int).tolist()
        int_svc_expo = [int(round(x)) for x in svc_exposures]

        manager = pywrapcp.RoutingIndexManager(
            n_nodes, m_workers, [0] * m_workers, [sink] * m_workers)
        routing = pywrapcp.RoutingModel(manager)

        def cost_cb(fr, to):
            return int_cost[manager.IndexToNode(fr)][manager.IndexToNode(to)]

        routing.SetArcCostEvaluatorOfAllVehicles(routing.RegisterTransitCallback(cost_cb))

        def time_cb(fr, to):
            node = manager.IndexToNode(fr)
            svc = 0 if (node == 0 or node == sink) else int(tasks[node - 1].get("service_minutes", 0) * scale)
            return int(int_travel[node][manager.IndexToNode(to)] + svc)

        tcb = routing.RegisterTransitCallback(time_cb)
        routing.AddDimension(tcb, 24 * 60 * scale, 24 * 60 * scale, True, "Time")
        time_dim = routing.GetDimensionOrDie("Time")
        time_dim.SetGlobalSpanCostCoefficient(50 if fair_heat else 120)

        if fair_heat:
            def expo_cb(fr, to):
                u = manager.IndexToNode(fr)
                v = manager.IndexToNode(to)
                return int(int_expo[u][v] + int_svc_expo[v])

            ecb = routing.RegisterTransitCallback(expo_cb)
            routing.AddDimension(ecb, 0, 500_000, True, "Exposure")
            expo_dim = routing.GetDimensionOrDie("Exposure")
            expo_dim.SetGlobalSpanCostCoefficient(25 if lambda_heat <= 1.5 else 60)

        for i, task in enumerate(tasks, start=1):
            idx = manager.NodeToIndex(i)
            e, _ = _window_minutes(task, start_time)
            if e is not None:
                time_dim.CumulVar(idx).SetMin(int(e * scale))
            routing.AddDisjunction(
                [idx],
                int(self.cfg["scheduler"]["objectives"]["delta_uncompleted"]
                    * float(task.get("priority", 1)) * scale * 2),
            )

        sol = routing.SolveWithParameters(self._routing_params())
        if sol is None:
            return None
        routes: list[list[dict]] = []
        for v in range(m_workers):
            order, idx = [], routing.Start(v)
            while not routing.IsEnd(idx):
                node = manager.IndexToNode(idx)
                if 0 < node < sink:
                    order.append(tasks[node - 1])
                idx = sol.Value(routing.NextVar(idx))
            routes.append(order)
        if sum(len(r) for r in routes) == 0:
            return None
        return routes

    def _evaluate_team(self, routes: list[list[dict]], depot, start_time,
                       lam: float, fair_w: float, *,
                       prev_sims: list[dict] | None = None,
                       changed: set[int] | None = None,
                       budget: float | None = None) -> dict:
        m = len(routes)
        sims: list[dict | None] = [None] * m
        acc_J = 0.0
        acc_max_expo = 0.0
        if prev_sims is not None and changed is not None:
            for w in range(m):
                if w not in changed:
                    sw = prev_sims[w]
                    sims[w] = sw
                    acc_J += float(sw["objective"])
                    if float(sw["total_exposure"]) > acc_max_expo:
                        acc_max_expo = float(sw["total_exposure"])
        to_run = sorted([w for w in range(m) if sims[w] is None], key=lambda w: len(routes[w]), reverse=True)
        for w in to_run:
            w_budget = None
            if budget is not None and fair_w >= 0.0:
                w_budget = budget - acc_J - fair_w * acc_max_expo
                if w_budget <= 0.0:
                    return {"pruned": True, "sims": [], "team_objective": float("inf"), "max_worker_exposure": float("inf")}
            sw = self.simulate(routes[w], depot, start_time, lam, budget=w_budget)
            if sw.get("pruned"):
                return {"pruned": True, "sims": [], "team_objective": float("inf"), "max_worker_exposure": float("inf")}
            sims[w] = sw
            acc_J += float(sw["objective"])
            if float(sw["total_exposure"]) > acc_max_expo:
                acc_max_expo = float(sw["total_exposure"])
            if budget is not None and fair_w >= 0.0 and (acc_J + fair_w * acc_max_expo) >= budget:
                return {"pruned": True, "sims": [], "team_objective": float("inf"), "max_worker_exposure": float("inf")}

        full_sims = [s for s in sims if s is not None]
        obj_cfg = self.cfg["scheduler"]["objectives"]
        total_travel_wait = sum(s["total_travel_minutes"] + s["total_waiting_minutes"] for s in full_sims)
        total_expo = sum(s["total_exposure"] for s in full_sims)
        max_expo = max((s["total_exposure"] for s in full_sims), default=0.0)
        total_late = sum(s["total_lateness_minutes"] for s in full_sims)
        completed_ids = {cid for s in full_sims for cid in s["completed"]}
        uncomp_prio = sum(
            float(t.get("priority", 1.0))
            for seq in routes for t in seq if t["task_id"] not in completed_ids
        )
        team_J = (
            float(obj_cfg["alpha_travel"]) * total_travel_wait
            + float(obj_cfg["beta_exposure"]) * total_expo
            + float(fair_w) * max_expo
            + float(obj_cfg["gamma_lateness"]) * total_late
            + float(obj_cfg["delta_uncompleted"]) * uncomp_prio
        )
        return {"sims": full_sims, "team_objective": float(team_J), "max_worker_exposure": float(max_expo)}

    def _multi_local_search(self, routes: list[list[dict]], depot, start_time,
                            lam: float, fair_w: float, *, base_eval: dict | None = None,
                            locked_counts: list[int] | None = None) -> tuple[list[list[dict]], dict]:
        cur = [list(r) for r in routes]
        cur_eval = base_eval or self._evaluate_team(cur, depot, start_time, lam, fair_w)
        best_J = cur_eval["team_objective"]
        m_workers = len(cur)
        lk = [int(x) for x in locked_counts] if locked_counts else [0] * m_workers
        total_tasks = sum(len(r) for r in cur)
        max_passes = min(10 if total_tasks >= 9 else 25, int(self.cfg["scheduler"].get("local_search_iterations", 40)))

        for _ in range(max_passes):
            self._check_cancelled()
            if self._deadline is not None and _time.time() > self._deadline:
                self._timed_out = True
                break
            improved = False
            order_w = sorted(range(m_workers),
                             key=lambda w: cur_eval["sims"][w]["total_exposure"],
                             reverse=True)
            # 1) Cross-worker relocate (never move or insert before locked prefix)
            for w_from in order_w:
                if improved:
                    break
                for i in range(lk[w_from], len(cur[w_from])):
                    if improved:
                        break
                    for w_to in range(m_workers):
                        if w_to == w_from:
                            continue
                        for j in range(lk[w_to], len(cur[w_to]) + 1):
                            cand = [list(r) for r in cur]
                            item = cand[w_from].pop(i)
                            cand[w_to].insert(j, item)
                            ev = self._evaluate_team(
                                cand, depot, start_time, lam, fair_w,
                                prev_sims=cur_eval["sims"], changed={w_from, w_to}, budget=best_J,
                            )
                            if ev["team_objective"] < best_J - 1e-9:
                                cur, cur_eval, best_J = cand, ev, ev["team_objective"]
                                improved = True
                                break
                        if improved:
                            break
            if improved:
                continue
            # 2) Cross-worker swap (only unlocked suffix)
            for w1_idx in range(m_workers):
                if improved:
                    break
                w1 = order_w[w1_idx]
                for w2_idx in range(w1_idx + 1, m_workers):
                    if improved:
                        break
                    w2 = order_w[w2_idx]
                    for i in range(lk[w1], len(cur[w1])):
                        if improved:
                            break
                        for j in range(lk[w2], len(cur[w2])):
                            cand = [list(r) for r in cur]
                            cand[w1][i], cand[w2][j] = cand[w2][j], cand[w1][i]
                            ev = self._evaluate_team(
                                cand, depot, start_time, lam, fair_w,
                                prev_sims=cur_eval["sims"], changed={w1, w2}, budget=best_J,
                            )
                            if ev["team_objective"] < best_J - 1e-9:
                                cur, cur_eval, best_J = cand, ev, ev["team_objective"]
                                improved = True
                                break
            if improved:
                continue
            # 3) Intra-worker ordering refinement (relocate / swap / 2-opt on unlocked suffix)
            for w in range(m_workers):
                prefix = cur[w][:lk[w]]
                suffix = cur[w][lk[w]:]
                if len(suffix) < 2:
                    continue
                for move in _neighbourhood(suffix):
                    cand = [list(r) for r in cur]
                    cand[w] = prefix + _apply(suffix, move)
                    ev = self._evaluate_team(
                        cand, depot, start_time, lam, fair_w,
                        prev_sims=cur_eval["sims"], changed={w}, budget=best_J,
                    )
                    if ev["team_objective"] < best_J - 1e-9:
                        cur, cur_eval, best_J = cand, ev, ev["team_objective"]
                        improved = True
                        break
                if improved:
                    break
            if not improved:
                break
        return cur, cur_eval

    def _aggregate_team_result(self, worker_sims: list[tuple[int, list[dict], dict]],
                               all_tasks: list[dict], start_time, lam: float,
                               fair_w: float) -> dict:
        obj_cfg = self.cfg["scheduler"]["objectives"]
        worker_plans = []
        combined_seq = []
        combined_completed = []
        combined_timeline = []
        combined_legs = []

        for w_id, seq, sim in worker_sims:
            label = f"{w_id}号队员"
            w_seq_ids = [t["task_id"] for t in seq if not _is_rest_stop(t)]
            combined_seq.extend(w_seq_ids)
            combined_completed.extend(sim["completed"])
            w_timeline = [{**ev, "worker_id": w_id, "worker_label": label} for ev in sim["timeline"]]
            w_legs = [{**lg, "worker_id": w_id, "worker_label": label} for lg in sim["legs"]]
            combined_timeline.extend(w_timeline)
            combined_legs.extend(w_legs)
            worker_plans.append({
                "worker_id": w_id,
                "worker_label": label,
                "sequence": w_seq_ids,
                "completed": list(sim["completed"]),
                "n_completed": int(sim["n_completed"]),
                "distance_km": round(float(sim["total_distance_km"]), 3),
                "travel_minutes": round(float(sim["total_travel_minutes"]), 2),
                "service_minutes": round(float(sim["total_service_minutes"]), 2),
                "waiting_minutes": round(float(sim["total_waiting_minutes"]), 2),
                "elapsed_minutes": round(float(sim["total_elapsed_minutes"]), 2),
                "lateness_minutes": round(float(sim["total_lateness_minutes"]), 2),
                "travel_exposure": round(float(sim["travel_exposure"]), 2),
                "service_exposure": round(float(sim["service_exposure"]), 2),
                "total_exposure": round(float(sim["total_exposure"]), 2),
                "rest_periods": len(sim.get("rest_stops", [])),
                "timeline": w_timeline,
                "legs": w_legs,
            })

        combined_timeline.sort(key=lambda e: (str(e.get("service_start_utc") or e.get("arrival_utc") or ""), int(e.get("worker_id", 1))))
        sims = [s for _, _, s in worker_sims]
        exposures = [float(s["total_exposure"]) for s in sims]
        elapseds = [float(s["total_elapsed_minutes"]) for s in sims]
        max_expo = max(exposures, default=0.0)
        min_expo = min(exposures, default=0.0)
        mean_expo = (sum(exposures) / len(exposures)) if exposures else 0.0
        imbalance_pct = ((max_expo - min_expo) / max(mean_expo, 1e-6) * 100.0) if mean_expo > 0 else 0.0

        total_travel = float(sum(s["total_travel_minutes"] for s in sims))
        total_service = float(sum(s["total_service_minutes"] for s in sims))
        total_wait = float(sum(s["total_waiting_minutes"] for s in sims))
        total_late = float(sum(s["total_lateness_minutes"] for s in sims))
        travel_expo = float(sum(s["travel_exposure"] for s in sims))
        service_expo = float(sum(s["service_exposure"] for s in sims))
        wait_expo = float(sum(s["waiting_exposure"] for s in sims))
        total_expo = travel_expo + service_expo + wait_expo
        completed_set = set(combined_completed)
        uncompleted = [t["task_id"] for t in all_tasks if t["task_id"] not in completed_set and not _is_rest_stop(t)]
        uncomp_prio = sum(float(t.get("priority", 1.0)) for t in all_tasks if t["task_id"] in uncompleted)
        J = (
            float(obj_cfg["alpha_travel"]) * (total_travel + total_wait)
            + float(obj_cfg["beta_exposure"]) * total_expo
            + float(fair_w) * max_expo
            + float(obj_cfg["gamma_lateness"]) * total_late
            + float(obj_cfg["delta_uncompleted"]) * uncomp_prio
        )
        end_stamps = [pd.Timestamp(s["end_utc"]) for s in sims if s.get("end_utc")]
        max_end = max(end_stamps).isoformat() if end_stamps else pd.Timestamp(start_time).isoformat()
        seg_peaks = [s["max_segment_rhes"] for s in sims if np.isfinite(s["max_segment_rhes"])]
        seg_means = [s["average_rhes"] for s in sims if np.isfinite(s["average_rhes"])]

        return {
            "n_workers": len(worker_sims),
            "worker_plans": worker_plans,
            "max_worker_exposure": round(max_expo, 2),
            "min_worker_exposure": round(min_expo, 2),
            "exposure_imbalance_pct": round(imbalance_pct, 2),
            "makespan_minutes": round(max(elapseds, default=0.0), 2),
            "sequence": combined_seq,
            "completed": combined_completed,
            "uncompleted": uncompleted,
            "n_completed": len(combined_completed),
            "total_travel_minutes": total_travel,
            "total_service_minutes": total_service,
            "total_waiting_minutes": total_wait,
            # For multi-worker dispatch, shift makespan determines when the crew finishes,
            # while cumulative work minutes stay visible in travel/service breakdowns.
            "total_elapsed_minutes": float(max(elapseds, default=0.0)),
            "cumulative_crew_minutes": float(sum(elapseds)),
            "total_lateness_minutes": total_late,
            "travel_exposure": travel_expo,
            "service_exposure": service_expo,
            "waiting_exposure": wait_expo,
            "total_exposure": total_expo,
            "on_time_completed": sum(int(s["on_time_completed"]) for s in sims),
            "window_violations": sum(int(s["window_violations"]) for s in sims),
            "time_accounting": "wait-service-integral-v2-team",
            "total_distance_km": float(sum(s["total_distance_km"] for s in sims)),
            "max_segment_rhes": float(max(seg_peaks)) if seg_peaks else float("nan"),
            "average_rhes": float(np.mean(seg_means)) if seg_means else float("nan"),
            "objective": float(J),
            "start_utc": pd.Timestamp(start_time).isoformat(),
            "end_utc": max_end,
            "timeline": combined_timeline,
            "legs": combined_legs,
        }

    def _prepare(self, tasks: list[dict]) -> list[dict]:
        out = []
        for t in tasks:
            t = dict(t)
            if "node" not in t:
                node, d = self.graph.nearest_node(t["lon"], t["lat"])
                t["node"] = node
                t["snap_distance_m"] = d
            if "road_id" not in t:
                t["road_id"] = self._nearest_road(t.get("lon"), t.get("lat"))
            elif self.graph is not None and (t.get("constraints") or {}).get("road_id"):
                # A scenario's declared road must be an actual nearby scored
                # road, rather than an arbitrary low-heat id supplied by a client.
                from pyproj import Transformer
                from shapely.geometry import Point
                if not hasattr(self, "_service_road_geometries"):
                    self._service_road_geometries = dict(zip(self.graph.roads.road_id.astype(str), self.graph.roads.geometry))
                    self._service_to_xy = Transformer.from_crs(4326, self.graph.roads.crs, always_xy=True)
                geometry = self._service_road_geometries.get(str(t["road_id"]))
                point = Point(*self._service_to_xy.transform(float(t["lon"]), float(t["lat"])))
                if geometry is None or geometry.distance(point) > float(self.cfg["routing"]["snap_tolerance_m"]):
                    raise ValueError(f"task {t['task_id']} declared road is unknown or too far from its location")
            out.append(t)
        return out

    def _nearest_road(self, lon, lat):
        x, y = self.graph._tr_to_32651.transform(lon, lat)
        d = np.hypot(self.graph._road_cx - x, self.graph._road_cy - y)
        return str(self.graph._road_ids[int(np.argmin(d))])


def _neighbourhood(seq: list) -> list:
    """Relocate, swap and 2-opt moves."""
    n = len(seq)
    moves = []
    for i in range(n):
        for j in range(n):
            if i != j:
                moves.append(("relocate", i, j))
    for i in range(n):
        for j in range(i + 1, n):
            moves.append(("swap", i, j))
    for i in range(n):
        for j in range(i + 2, n + 1):
            moves.append(("2opt", i, j))
    return moves


def _apply(seq: list, move) -> list:
    kind, i, j = move
    s = list(seq)
    if kind == "relocate":
        item = s.pop(i)
        s.insert(j, item)
    elif kind == "swap":
        s[i], s[j] = s[j], s[i]
    elif kind == "2opt":
        s[i:j] = list(reversed(s[i:j]))
    return s


# Returned by `simulate(..., budget=...)` when the partial objective already
# exceeds the incumbent. Carries no timeline, no legs and no sequence: it exists
# only to be rejected. See the `simulate` docstring.
_PRUNED: dict = {"pruned": True, "objective": float("inf"), "n_completed": 0,
                 "timeline": [], "legs": [], "sequence": []}


def _as_utc(ts) -> pd.Timestamp:
    t = pd.Timestamp(ts)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _parse_hhmm(hhmm: str, anchor: pd.Timestamp):
    """Interpret 'HH:MM' as a wall-clock time in Asia/Shanghai, anchored on a plan.

    `anchor` must be the START of the plan, never a running arrival time. The
    roll-forward rule below exists so a night shift starting 22:00 can carry a
    deadline of '02:00' meaning the next morning. Applied to a running arrival
    it does the opposite of what a deadline is for: a window that closed long
    ago gets pushed a day ahead and silently reads as met.

    Returns `None` for a malformed string rather than raising.
    """
    try:
        h, m = str(hhmm).split(":")[:2]
        hh, mm = int(h), int(m)
    except (ValueError, TypeError):
        return None
    local = _as_utc(anchor).tz_convert("Asia/Shanghai")
    out = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if out < local - pd.Timedelta(hours=12):
        out += pd.Timedelta(days=1)
    return out


def _window_minutes(task, start_dt):
    """(earliest, latest) as minutes relative to the plan start.

    Shares `_parse_hhmm` with `simulate` on purpose: if the construction
    heuristic and the lateness accounting disagreed about which day 'HH:MM'
    means, a plan could be built to a window that the pricing then reports as
    violated — or the reverse.
    """
    e = task.get("earliest")
    l = task.get("latest")
    if not e and not l:
        return None, None
    base = _as_utc(start_dt)
    em = lm = None
    if e:
        te = _parse_hhmm(e, base)
        em = None if te is None else (te - base).total_seconds() / 60.0
    if l:
        tl = _parse_hhmm(l, base)
        lm = None if tl is None else (tl - base).total_seconds() / 60.0
    return em, lm


def _order_with_provenance(order, fallback) -> tuple[list, str]:
    """(sequence, engine) — never let a fallback pass for the thing it replaced.

    `ortools_order` returns None when OR-Tools is unavailable and [] when it ran
    and dropped every task. Both are falsy, so `order or fallback` collapsed
    three distinct outcomes into one and the caller could not tell which it had.
    That is how a nearest-neighbour sequence came to be published under the name
    `tsp_distance`. The ordering is the same either way; the *claim* is not.
    """
    if order:
        return order, "ortools"
    if order is None:
        return fallback, "nearest_neighbour (OR-Tools unavailable)"
    return fallback, "nearest_neighbour (OR-Tools dropped every task)"


def load_scenario(path) -> dict:
    import json
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def compare(scenario: dict, solver: Solver, methods=None,
            deadline_seconds: float | None = None) -> pd.DataFrame:
    tasks = scenario["tasks"]
    depot = scenario.get("depot") or scenario.get("depot_lonlat")
    depot = tuple(depot) if isinstance(depot, (list, tuple)) else depot
    start = scenario["start_utc"]
    rows = []
    for m in (methods or ["nearest_neighbour", "tsp_distance",
                          "heatshield_balanced", "heatshield_exposure"]):
        # The same budget for each of the four, which is how a comparison table
        # should be run — a method given more time than its neighbours is not
        # being compared, it is being favoured. Each row gets a fresh budget
        # rather than sharing one deadline, so a slow first row cannot silently
        # truncate the three after it.
        r = solver.solve(tasks, depot, start, method=m,
                         deadline_seconds=deadline_seconds)
        rows.append({
            "method": m,
            "completed": r["n_completed"],
            "distance_km": round(r["total_distance_km"], 3),
            "travel_minutes": round(r["total_travel_minutes"], 2),
            "service_minutes": round(r["total_service_minutes"], 2),
            "lateness_minutes": round(r["total_lateness_minutes"], 2),
            "travel_exposure": round(r["travel_exposure"], 1),
            "service_exposure": round(r["service_exposure"], 1),
            "total_exposure": round(r["total_exposure"], 1),
            "max_segment_rhes": round(float(r["max_segment_rhes"]), 1),
            "average_rhes": round(float(r["average_rhes"]), 2),
            "objective": round(r["objective"], 2),
            "solve_seconds": round(r["solve_seconds"], 2),
            # Travels with the table so that the row's name and the algorithm
            # that produced it can be checked against each other by the reader,
            # not just by whoever ran the pipeline.
            "order_engine": r.get("order_engine", ""),
            # The heat weight each row actually ran at. Without it, two rows
            # that coincide look like one computation printed twice; with it,
            # the reader can see they are different objectives (1.0 vs 5.0)
            # that happened to land on the same tour for this instance. The
            # 6-task demo set does exactly that, and the table should say so
            # rather than leave it to be inferred from identical columns.
            "lambda_heat": float(r.get("lambda_heat", 0.0)),
            # §十八. Present on every row, including the baseline, because the
            # baseline is the row a reader is most likely to take as "the
            # optimum" — it is what every percentage is divided by.
            "optimality": r.get("optimality", OPTIMALITY_FEASIBLE),
            "timed_out": bool(r.get("timed_out", False)),
        })
    df = pd.DataFrame(rows)

    # The baseline is the shortest tour any *distance-only* method found, not
    # whichever row happens to be named `tsp_distance`.
    #
    # It was `df[df.method == "tsp_distance"]` unconditionally. On the 6-task
    # demo set OR-Tools returns a 12.944 km tour and nearest-neighbour returns
    # 9.527 km - and both serve all six tasks with zero lateness, so the
    # difference is not the time windows, it is that OR-Tools solved this
    # instance worse than a greedy sweep. Quoting the heat-aware methods against
    # OR-Tools' tour read as a 16.31% exposure saving; against the better tour
    # the same runs give 0.008%. The comparison was not flattering the result,
    # it was manufacturing it, and the mechanism was a baseline that did not
    # deserve to be called the distance optimum.
    #
    # `tsp_distance` still *is* OR-Tools - `test_all_four_methods_run` asserts
    # that, and it is right to: a method must be the algorithm it is named
    # after. What changes is which row the deltas are measured from. The
    # baseline is now the least favourable of the distance-only tours, and it
    # travels in the table as `baseline_method` so the reader can see which one
    # it was rather than inferring it from a column header.
    dist_only = df[df.method.isin(("nearest_neighbour", "tsp_distance"))]
    if dist_only.empty:
        dist_only = df
    b = dist_only.sort_values("distance_km").iloc[0]
    df["baseline_method"] = b.method
    # Deltas against that baseline. Reported as computed.
    df["exposure_reduction_pct"] = (1 - df.total_exposure / b.total_exposure) * 100
    df["distance_change_pct"] = (df.distance_km / b.distance_km - 1) * 100
    df["time_change_pct"] = (df.travel_minutes / b.travel_minutes - 1) * 100
    # Rows that agree numerically while running different heat weights. Not a
    # defect - two objectives can share an optimum - but it is the difference
    # between "the search collapsed" and "the search converged", and only the
    # heat weights tell them apart. Recorded as a column so the reader is not
    # left comparing identical numbers and guessing.
    df["coincides_with"] = [
        ",".join(sorted(
            other.method for _, other in df.iterrows()
            if other.method != row.method
            and float(other.lambda_heat) != float(row.lambda_heat)
            and abs(float(other.total_exposure) - float(row.total_exposure)) < 1e-9
            and abs(float(other.travel_minutes) - float(row.travel_minutes)) < 1e-9))
        for _, row in df.iterrows()]
    return df
