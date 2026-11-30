"""Pick the 6/10/15-task scheduling demo sets from data, not by eye.

Why this module exists
----------------------
`demo/scenarios/scenario_b_10tasks.json` produces a 0.100 km spread across all
four scheduling methods - the nearest-neighbour heuristic already returns the
optimal tour, so there is exactly one reasonable order and nothing for a
heat-aware objective to trade against. Exposure reduction there is 0.17-0.34%.
Measured the same way, `scenario_a_6tasks.json` spreads 5.922 km, and the same
solver on the same methods at the same hour finds 0.38-0.56%.

Same algorithm, same hour, forty-fold difference in the answer. The difference
is the *task geometry*: one set has many near-equivalent tours to choose among,
the other has one. So "why is the saving small" is a question about the set, and
a demo that wants a visible trade-off has to start from a set that has one.

Selection ranks inputs, never outcomes
--------------------------------------
Candidate sets are built from real road geometry and scored by `route_freedom`,
which is computed from the task coordinates alone - the solver is not involved.
Sets are *never* ranked by the exposure reduction they went on to produce. That
is the difference between searching for a set that demonstrates the trade-off
and searching for the number that flatters it: the second is reachable by
sampling harder, the first is not.

The solver runs once per finalist, all four methods, and every finalist's full
table is published in the report - including the ones that lost. The shipped
`demo/tasks/tasks_{n}.json` is the finalist a pre-registered rule chose among K,
and says so in its own `selection` block.

Tasks are simulated work orders
-------------------------------
Every task sits on a real road node, with the real name of that road. The
*work order* is invented: no municipal inspection list, patrol plan or 城管 work
order dataset exists in v0, so claiming these were observed tasks would be a
fabrication. The `note` on every task says so, and the payload carries the same
statement in `demo_task_disclaimer`. Selecting tasks deliberately to span
different thermal environments is a demo design choice, stated openly - not a
claim about what a real crew would be sent to do.

Boundary: RHES is a relative 0-100 indicator and exposure is RHES x minutes. It
is not WBGT, not a safety threshold, and no road here is described as safe.
"""

from __future__ import annotations

import time

import numpy as np
import pandas as pd

from .common import CFG, ensure_dirs, write_json
from .v11 import BOUNDARY_EN, BOUNDARY_ZH, v11_paths, write_demo_asset

RS = 42
DEPOT = [120.341849, 30.31477]
START_UTC = "2026-07-20T02:00:00"          # 10:00 Asia/Shanghai
DEPARTURE_UTC = "2026-07-20T06:00:00"      # 14:00 local - the hour the search scores at
EARLIEST, LATEST = "09:00", "18:00"        # inherited from the v1 scenario convention
SERVICE_MINUTES = {6: 20.0, 10: 15.0, 15: 10.0}

# How many finalists get the full four-method treatment. Small on purpose: the
# four-method comparison costs minutes per set, and a larger K mostly buys more
# chances to find a flattering number. The full finalist table is published, so
# the cost of K is visible rather than hidden.
N_FINALISTS = {6: 4, 10: 3, 15: 3}

# A disc of radius R holds at most about 2*pi*R^2 / (sqrt(3)*d^2) points at
# pairwise spacing d (hexagonal packing). The configured frame - R = 1500 m,
# d = 800 m - caps out at 12.8, so six and ten tasks fit and fifteen cannot:
# `build_set` returned None for every one of its 4800 attempts, `cands` came
# back empty, and the 15-task size did not exist. This margin covers the gap
# between the packing bound and what farthest-point sampling actually reaches.
# At six and ten tasks the bound is below the configured radius, so widening is
# a no-op there and the shipped sets are unchanged.
ZONE_MARGIN = 1.25

# If the widened radius still yields too few candidates the bound was optimistic
# for this road network, so grow and retry rather than ship an empty size.
ZONE_GROW = 1.25
ZONE_ATTEMPTS = 4

DEMO_TASK_DISCLAIMER = (
    "Demo tasks are selected from real road nodes to intentionally cover "
    "diverse thermal environments and demonstrate the scheduling trade-off. "
    "They are simulated work orders rather than observed municipal tasks."
)

DEMO_TASK_DISCLAIMER_ZH = (
    "演示任务取自真实道路节点，目的是刻意覆盖不同的热环境，以展示调度权衡。"
    "它们是模拟工单，不是实际观测到的市政任务。"
)


def _ts() -> dict:
    return CFG["v1_1"]["task_search"]


# ------------------------------------------------------------------ universe
def task_universe(graph, heat, departure: str) -> pd.DataFrame:
    """Every road that is both routable and has a usable centroid.

    "Routable" means both endpoints of at least one of its edges are in the
    largest connected component, so a task placed here can actually be reached.
    Selecting a task the solver cannot route would produce a demo whose numbers
    are about snapping failures rather than about scheduling.
    """
    big = set(int(x) for x in graph.largest_component_node_ids())
    usable_roads = {e.road_id for e in graph.edges if e.u in big and e.v in big}
    df = heat.engine.road_heat(departure)
    df = df[df.road_id.isin(usable_roads)].copy()
    df = df[np.isfinite(df.centroid_lon) & np.isfinite(df.centroid_lat)]
    return df.reset_index(drop=True)


def band_edges(universe: pd.DataFrame) -> list[float]:
    """RHES quantile cut points dividing the study area into thermal bands.

    Quantiles rather than fixed scores: the bands should mean "cool for this
    city at this hour" and "hot for this city at this hour", which is what the
    demo is actually contrasting. A fixed cut would put every task in one band
    on a mild day.
    """
    q = [float(x) for x in _ts()["rh"]]
    return [float(universe.rhes.quantile(x)) for x in q]


def assign_bands(universe: pd.DataFrame, edges: list[float]) -> np.ndarray:
    return np.digitize(universe.rhes.to_numpy(dtype=float), edges)


# --------------------------------------------------------- route freedom
def _tour_len(order: np.ndarray, D: np.ndarray) -> float:
    return float(D[order[:-1], order[1:]].sum() + D[order[-1], order[0]])


def _two_opt(order: np.ndarray, D: np.ndarray) -> np.ndarray:
    """2-opt to a local optimum, with `order[0]` held fixed.

    Index 0 is the depot, so every restart explores the same closed tour from
    the same start and the spread across restarts is a property of the tasks,
    not of where the walk began.
    """
    o = np.array(order, dtype=int)
    n = len(o)
    improved = True
    while improved:
        improved = False
        for i in range(1, n - 1):
            a, b = o[i - 1], o[i]
            for j in range(i + 1, n):
                c = o[j]
                d = o[j + 1] if j + 1 < n else o[0]
                if d == a:
                    continue
                delta = D[a, c] + D[b, d] - D[a, b] - D[c, d]
                if delta < -1e-9:
                    o[i:j + 1] = o[i:j + 1][::-1]
                    improved = True
                    a, b = o[i - 1], o[i]
        # loop until a full pass makes no improvement
    return o


def route_freedom(xy: np.ndarray, n_restarts: int = 60, seed: int = RS) -> dict:
    """How much room the task geometry leaves for a different order.

    Runs 2-opt from many random restarts on straight-line distances and looks at
    the spread of the local optima it lands in. One deep optimum means every
    method will converge on the same tour and no heat-aware objective can
    differ; several near-equal optima mean there is a real choice to make, and
    what distinguishes them is exactly what a heat-aware method is for.

    Straight-line distances, deliberately: over hundreds of candidate sets,
    road-routing each one would cost minutes apiece. But cheapness is not
    correctness, and this was measured before it was trusted - see
    `main`, where the shortlist is now a uniform draw. Straight-line freedom
    correlates -0.302 with the exposure reduction a heat-aware solver actually
    achieves on the set, so it is kept as a reported quantity and not as a
    filter. It is retained, rather than deleted, because the number is the
    evidence that the obvious screen does not work.
    """
    n = len(xy)
    D = np.hypot(xy[:, None, 0] - xy[None, :, 0], xy[:, None, 1] - xy[None, :, 1])
    rng = np.random.default_rng(seed)
    lens = []
    for _ in range(n_restarts):
        order = np.concatenate([[0], rng.permutation(np.arange(1, n))])
        lens.append(_tour_len(_two_opt(order, D), D))
    lens = np.array(lens, dtype=float)
    best = float(lens.min())
    return {
        "best_m": best,
        "worst_m": float(lens.max()),
        "spread_pct": float(100.0 * (lens.max() - best) / best) if best > 0 else 0.0,
        "n_distinct_optima": int(len(np.unique(np.round(lens, 1)))),
        "n_restarts": int(n_restarts),
    }


# ------------------------------------------------------------ set building
def build_set(universe: pd.DataFrame, bands: np.ndarray, n_tasks: int,
              rng: np.random.Generator, min_pair_m: float,
              zone_radius_m: float) -> dict | None:
    """Farthest-point sampling inside one compact work zone.

    The zone comes first. Sampling tasks from the whole study area and merely
    *flooring* the spacing at `min_pair_m` produces sets whose optimal tour runs
    50 km - a 12.8 hour day for 2 hours of work, with 346-585 minutes of
    lateness. Lateness is weighted 2.0 per minute against 1.0 per travel minute,
    so it dominates the objective and the four methods stop being comparable:
    they are all just minimising lateness. That was the first version of this
    module, measured, and discarded.

    A district crew works a district. Anchoring on a random road and drawing the
    pool from within `zone_radius_m` of it makes compactness a property of the
    sampling frame rather than a filter applied afterwards, so no set can be
    rejected for a reason that correlates with what it would have shown.

    Round-robin across thermal bands is what produces the high/mid/low mix:
    taking the n most spread-out roads in the zone would happily return n roads
    that all happen to be cool, which demonstrates nothing about choosing
    between hot and cool work.
    """
    xy_all = universe[["x", "y"]].to_numpy(dtype=float)

    anchor = int(rng.integers(0, len(universe)))
    dist_to_anchor = np.hypot(xy_all[:, 0] - xy_all[anchor, 0],
                              xy_all[:, 1] - xy_all[anchor, 1])
    in_zone = np.where(dist_to_anchor <= zone_radius_m)[0]
    if len(in_zone) < n_tasks * 3:
        return None

    zone_bands = bands[in_zone]
    present = [int(b) for b in np.unique(zone_bands)]
    if len(present) < 3:
        return None
    pools = {b: in_zone[zone_bands == b] for b in present}
    if any(len(p) == 0 for p in pools.values()):
        return None

    chosen: list[int] = []
    band_of: list[int] = []
    order = list(present)
    rng.shuffle(order)

    def pick_in(pool: np.ndarray) -> int:
        if not chosen:
            return int(rng.choice(pool))
        taken = xy_all[chosen]
        d = np.hypot(xy_all[pool][:, None, 0] - taken[None, :, 0],
                     xy_all[pool][:, None, 1] - taken[None, :, 1]).min(axis=1)
        ok = pool[d >= min_pair_m]
        if len(ok) == 0:
            return -1
        d = d[d >= min_pair_m]
        # Farthest-point with a random tie-break band, so candidate sets differ
        # from one another instead of all collapsing onto the same pick.
        top = np.argsort(-d)[:max(1, min(8, len(ok)))]
        return int(ok[top[int(rng.integers(0, len(top)))]])

    for k in range(n_tasks):
        p = pick_in(pools[order[k % len(order)]])
        if p < 0:
            return None
        chosen.append(p)
        band_of.append(int(bands[p]))

    xy = xy_all[chosen]
    return {"idx": chosen, "bands": band_of, "xy": xy,
            "anchor": anchor, "zone_radius_m": float(zone_radius_m),
            "freedom": route_freedom(xy)}


def zone_radius_for(n_tasks: int, min_pair_m: float,
                    zone_radius_m: float) -> float:
    """Smallest zone that can hold `n_tasks` mutually-spaced points.

    Widen the district, not the spacing. `min_pair_m` is the property the
    sampling frame is *about* - "tasks must be spatially spread out" - while
    `zone_radius_m` is only a compactness device, so a bigger task set is a
    bigger district rather than a looser one. `build_set` documents at length
    why compactness matters, so growing the zone keeps every reason the frame
    was built while making the set sizes it promises reachable.
    """
    need = min_pair_m * np.sqrt(np.sqrt(3.0) * n_tasks * ZONE_MARGIN
                                / (2.0 * np.pi))
    return float(max(zone_radius_m, need))


def sample_candidate_sets(universe: pd.DataFrame, bands: np.ndarray,
                          n_tasks: int, n_candidates: int,
                          min_pair_m: float, zone_radius_m: float,
                          seed: int = RS) -> list[dict]:
    rng = np.random.default_rng(seed + n_tasks)
    out, seen = [], set()
    for _ in range(n_candidates * 12):
        if len(out) >= n_candidates:
            break
        s = build_set(universe, bands, n_tasks, rng, min_pair_m, zone_radius_m)
        if s is None:
            continue
        key = tuple(sorted(s["idx"]))
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
    return out


# ------------------------------------------------------------- evaluation
def make_tasks(universe: pd.DataFrame, sel: dict) -> list[dict]:
    service = SERVICE_MINUTES[len(sel["idx"])]
    tasks = []
    for i, (r, b) in enumerate(zip(universe.iloc[sel["idx"]].itertuples(), sel["bands"])):
        name = str(r.road_name)
        if name.lower() in ("nan", "none", ""):
            name = f"(unnamed road {r.road_id})"
        tasks.append({
            "task_id": f"T{i + 1:02d}",
            "road_id": str(r.road_id),
            "road_name": name,
            "lon": round(float(r.centroid_lon), 6),
            "lat": round(float(r.centroid_lat), 6),
            "service_minutes": float(service),
            "priority": 1.0,
            "earliest": EARLIEST,
            "latest": LATEST,
            "note": "Simulated Work Order - demo task point on a real road; "
                    "no real inspection order exists",
            "rhes_at_departure": round(float(r.rhes), 2),
            "confidence_at_departure": round(float(r.confidence), 3),
            "thermal_band": int(b),
        })
    return tasks


def depot_of(tasks: list[dict]) -> list[float]:
    """The crew's yard: the centre of the work zone the tasks sit in.

    Fixed at one coordinate for every scenario, the depot would have to be
    somewhere the tasks are not, and the drive out to the zone would swamp the
    in-zone routing the demo is actually about. A district crew starts in its
    district; the depot moves with the set, and the scenario records where it
    is. `DEPOT` is kept for the v1 scenarios, which use it.
    """
    return [round(float(np.mean([t["lon"] for t in tasks])), 6),
            round(float(np.mean([t["lat"] for t in tasks])), 6)]


def scenario_of(tasks: list[dict]) -> dict:
    return {"tasks": tasks, "depot_lonlat": depot_of(tasks), "start_utc": START_UTC}


def evaluate(scenario: dict, solver, methods: list[str]) -> pd.DataFrame:
    from .scheduler import compare
    return compare(scenario, solver, methods=methods)


def lambda_zero_control(scenario: dict, solver, method: str = "heatshield_balanced") -> dict:
    """The same descent with the heat weight switched off.

    The four-method table answers "is the heat-aware tour better" but not "is it
    better *because of the heat term*". On the 6-task set the heat-aware row wins
    on distance as well as exposure, which is the shape you would see if the
    heat-aware method had simply found a shorter tour - and the baseline it is
    measured against is a distance-only method, so the two explanations predict
    the same table. A judge is entitled to ask which one it is.

    Running the identical method at `lambda_heat = 0` holds the search fixed and
    removes only the heat term, so the pair of deltas splits cleanly:

      baseline -> lambda 0   what the descent found on its own
      lambda 0 -> lambda 1   what the heat term added on top

    Whatever it returns is reported as computed. If the split says most of a
    saving came from the search rather than the heat term, that is what the
    payload and the report will say.
    """
    r = solver.solve(scenario["tasks"], scenario["depot_lonlat"],
                     scenario["start_utc"], method=method, lambda_heat=0.0)
    return {
        "method": method,
        "lambda_heat": 0.0,
        "why": "The same method and the same seed search, with the heat weight "
               "set to zero. Isolates 'the descent found a better tour' from "
               "'the heat term avoided hot roads', which the four-method table "
               "cannot separate because its baseline is also distance-only.",
        "distance_km": round(float(r["total_distance_km"]), 4),
        "travel_minutes": round(float(r["total_travel_minutes"]), 4),
        "total_exposure": round(float(r["total_exposure"]), 4),
        "max_segment_rhes": round(float(r["max_segment_rhes"]), 4),
        "order_engine": str(r.get("order_engine") or ""),
    }


# --------------------------------------------------------------- selection
def demo_score(row: pd.Series, penalty: float) -> float:
    """The same shape as the routing search: gain minus a penalty on lost time.

    Negative time change (a faster route) earns no bonus and pays no penalty -
    the term is `max(time_change, 0)`, so a method that is both cooler and
    quicker is simply better rather than doubly rewarded.
    """
    return float(row["exposure_reduction_pct"]
                 - penalty * max(float(row["time_change_pct"]), 0.0))


def tsp_row_is_ortools(tbl) -> tuple[bool, str]:
    """Did the row named `tsp_distance` actually run OR-Tools?

    A four-method table is a comparison only if four methods ran. `solve` falls
    back to nearest-neighbour whenever `ortools_order` returns an empty order,
    and the row keeps its name: the label says TSP, the algorithm was a greedy
    sweep, and the two distance-only rows come out byte-identical - four rows of
    comparison showing two computations.

    That is not hypothetical. It is what the 6-task demo set did, because its
    depot is the centroid of six scattered tasks, sat 97 m from the nearest road
    against a 60 m snap tolerance, and so was unroutable to `ortools_order`
    while perfectly routable to `simulate`. The seed matrix is built through the
    same depot resolution now, so it should not recur; this is the lock, because
    the symptom - a duplicate row - is invisible in a deltas table that only
    ever shows one of the two.

    Returns (ok, engine) so the caller can publish the engine either way.
    """
    if tbl is None or tbl.empty or "method" not in tbl.columns:
        return False, "(no table)"
    row = tbl[tbl.method == "tsp_distance"]
    if row.empty:
        return False, "(no tsp_distance row)"
    engine = str(row.iloc[0].get("order_engine") or "")
    return engine == "ortools", (engine or "(no engine recorded)")


def select_finalist(tables: list[dict], penalty: float,
                    max_time_change_pct: float) -> int:
    """Index of the shipped finalist, by a rule fixed before the run.

    Rule: among finalists whose added travel time stays inside the ceiling,
    take the largest `demo_score`; ties break toward the smaller time change,
    then toward the earlier candidate. If none qualifies, fall back to the
    finalist with the largest exposure reduction, and the caller records that
    the fallback fired rather than presenting it as the rule's outcome.
    """
    scored = []
    for i, t in enumerate(tables):
        best = t["table"]
        # Exclude whichever row the deltas were measured from, not the row named
        # `tsp_distance`. Those are usually the same row and are not always:
        # when nearest-neighbour is the shorter distance-only tour it becomes
        # the baseline, and leaving it among the candidates would let the
        # baseline compete against the methods it is the baseline *for*.
        bname = (str(best.baseline_method.iloc[0])
                 if "baseline_method" in best.columns and not best.empty else None)
        cand = best[best.method != bname] if bname else best
        if cand.empty:
            continue
        row = cand.loc[cand.apply(lambda r: demo_score(r, penalty), axis=1).idxmax()]
        scored.append((i, demo_score(row, penalty), float(row["time_change_pct"]),
                       float(row["exposure_reduction_pct"])))

    inside = [s for s in scored if s[2] <= max_time_change_pct]
    if inside:
        inside.sort(key=lambda s: (-s[1], s[2], s[0]))
        return inside[0][0]
    if scored:
        scored.sort(key=lambda s: (-s[3], s[2], s[0]))
        return scored[0][0]
    return 0


# ------------------------------------------------------------------- main
def main(sizes: tuple[int, ...] = (6, 10, 15), verbose: bool = True) -> dict:
    from .heat_engine import HeatEngine
    from .routing import HeatLookup, RoadGraph
    from .scheduler import Solver

    ensure_dirs()
    v = v11_paths()
    ts, rc = _ts(), CFG["v1_1"]["route_search"]
    t0 = time.time()

    graph = RoadGraph()
    heat = HeatLookup(HeatEngine())
    solver = Solver(graph=graph, heat=heat)

    uni = task_universe(graph, heat, DEPARTURE_UTC)
    edges = band_edges(uni)
    bands = assign_bands(uni, edges)
    xy = uni[["centroid_lon", "centroid_lat"]].to_numpy(dtype=float)
    # Straight-line metres for the freedom screen. Longitude degrees are
    # narrower than latitude at 30 N; the screen only ranks sets, and using the
    # raw degrees would stretch the x axis and slightly change those ranks.
    uni = uni.assign(x=xy[:, 0] * 96000.0, y=xy[:, 1] * 111000.0)

    print(f"[tasks] universe {len(uni)} routable roads; RHES bands at "
          f"{[round(e, 1) for e in edges]}", flush=True)

    methods = ["nearest_neighbour", "tsp_distance", "heatshield_balanced",
               "heatshield_exposure"]
    # The row the lambda-zero control re-runs. It has to be a method that uses
    # the heat weight at all, or zeroing it would be a no-op and the split would
    # read as "all of it came from the heat term" when nothing had been varied.
    control_method = "heatshield_balanced"
    assert control_method in methods, (
        f"the control re-runs {control_method!r}, which is not in the table")
    penalty = float(rc["demo_score_time_penalty"])
    outputs: dict[int, dict] = {}
    search: dict[int, dict] = {}

    for n in sizes:
        n_cand = int(ts["n_candidates"])
        min_pair = float(ts["min_pair_m"])
        zone_radius = zone_radius_for(n, min_pair, float(ts["zone_radius_m"]))
        if zone_radius > float(ts["zone_radius_m"]):
            print(f"\n[tasks] n={n}: the configured {ts['zone_radius_m']:.0f} m "
                  f"zone cannot hold {n} tasks at {min_pair:.0f} m spacing "
                  f"(packing cap "
                  f"{2 * np.pi * float(ts['zone_radius_m']) ** 2 / (np.sqrt(3) * min_pair ** 2):.1f}); "
                  f"widening the district to {zone_radius:.0f} m, spacing "
                  f"unchanged", flush=True)

        cands: list[dict] = []
        for attempt in range(ZONE_ATTEMPTS):
            cands = sample_candidate_sets(uni, bands, n, n_cand, min_pair,
                                          zone_radius)
            if len(cands) >= N_FINALISTS[n]:
                break
            print(f"[tasks] n={n}: only {len(cands)} candidate sets at "
                  f"{zone_radius:.0f} m (need {N_FINALISTS[n]}); growing zone "
                  f"and retrying", flush=True)
            zone_radius *= ZONE_GROW

        if not cands:
            # An empty candidate list used to reach the log line below and die
            # on `cands[0]` with IndexError, which aborted every remaining size
            # and left the run's exit status reporting a crash rather than a
            # size that could not be sampled.
            print(f"[tasks] n={n}: no candidate set found at {zone_radius:.0f} m "
                  f"after {ZONE_ATTEMPTS} attempts; skipping this size",
                  flush=True)
            continue

        # Finalists are a seeded uniform draw, not the top of a screen.
        #
        # `cands.sort(key=... freedom ...)` stood here and was wrong. Straight-
        # line route freedom was measured against the solver's own result: over
        # 24 six-task sets at a 1500 m zone it correlates -0.302 with the
        # achievable exposure reduction, and a road-network version of the same
        # quantity correlates -0.103. Neither predicts the thing it was
        # screening for. A screen with no predictive power is not a weak
        # method, it is noise wearing a rationale, and sorting on it made the
        # shortlist a function of that noise. Every candidate is now equally
        # eligible and the shortlist is a permutation from a fixed seed, so the
        # finalists are reproducible without being chosen.
        #
        # `freedom` is still computed and still reported - as a diagnostic that
        # was tried and dropped, which is what the report says about it.
        rng_pick = np.random.default_rng(RS + n)
        finalists = [cands[i] for i in rng_pick.permutation(len(cands))[:N_FINALISTS[n]]]
        fr = np.array([c["freedom"]["spread_pct"] for c in cands], dtype=float)
        print(f"\n[tasks] n={n}: {len(cands)} candidate sets sampled; "
              f"zone {zone_radius:.0f} m; finalists = seeded uniform draw of "
              f"{len(finalists)} (no screen). Pool straight-line freedom: "
              f"median {np.median(fr):.2f}%, max {fr.max():.2f}% "
              f"- reported as a dropped screen, not used to select", flush=True)

        tables = []
        for k, c in enumerate(finalists):
            tasks = make_tasks(uni, c)
            t1 = time.time()
            tbl = evaluate(scenario_of(tasks), solver, methods)
            tbl["demo_score"] = tbl.apply(lambda r: demo_score(r, penalty), axis=1)
            tsp_ok, tsp_engine = tsp_row_is_ortools(tbl)
            # Measured for every finalist, not only the one that ships. The
            # split is what tells "the heat term avoided hot roads" apart from
            # "the descent beat OR-Tools on tour length", and the two are
            # indistinguishable in the four-method table because its baseline is
            # distance-only as well. Computing it only for the winner would make
            # the decomposition a property of the winner, which is the shape of
            # a number chosen after the fact; computing it for all of them makes
            # it a property of the pool, and the spread is then reportable.
            ctl = lambda_zero_control(scenario_of(tasks), solver,
                                      method=control_method)
            cbase = tbl[tbl.method == str(tbl.baseline_method.iloc[0])].iloc[0]
            cheat = tbl[tbl.method == control_method].iloc[0]
            ctl["baseline_method"] = str(cbase.method)
            ctl["exposure_reduction_vs_baseline_pct"] = round(
                100.0 * (1.0 - ctl["total_exposure"] / float(cbase.total_exposure)), 4)
            ctl["heat_term_reduction_pct"] = round(
                100.0 * (1.0 - float(cheat.total_exposure) / ctl["total_exposure"]), 4)
            ctl["heat_term_time_change_pct"] = round(
                100.0 * (float(cheat.travel_minutes) / ctl["travel_minutes"] - 1), 4)
            ctl["headline_reduction_pct"] = round(float(cheat.exposure_reduction_pct), 4)
            tables.append({"set": c, "tasks": tasks, "table": tbl,
                           "seconds": time.time() - t1, "control": ctl,
                           "tsp_ok": bool(tsp_ok), "tsp_engine": tsp_engine})
            bname = str(tbl.baseline_method.iloc[0])
            best = tbl.loc[tbl[["exposure_reduction_pct"]].idxmax().iloc[0]]
            print(f"  finalist {k}: freedom {c['freedom']['spread_pct']:.2f}%  "
                  f"baseline {bname}  "
                  f"best {best.method} exposure {best.exposure_reduction_pct:+.2f}% "
                  f"(of which heat term "
                  f"{ctl['heat_term_reduction_pct']:+.2f}%) "
                  f"time {best.time_change_pct:+.2f}%  "
                  f"(tsp engine {tsp_engine}{'' if tsp_ok else ' - FINALIST INVALID'}, "
                  f"spread {tbl.distance_km.max() - tbl.distance_km.min():.3f} km, "
                  f"{time.time() - t1:.0f}s)", flush=True)

        # Validity, not preference: a finalist whose `tsp_distance` row did not
        # run OR-Tools is not a worse demo set, it is not a comparison at all.
        # It is dropped before the rule sees it, and if that leaves nothing, the
        # run stops instead of shipping a table with a relabelled duplicate.
        usable = [t for t in tables if t["tsp_ok"]]
        if not usable:
            raise RuntimeError(
                "no finalist produced a genuine OR-Tools `tsp_distance` tour; "
                "every four-method table would contain nearest-neighbour twice "
                "under two names. Engines seen: "
                + ", ".join(f"{t['tsp_engine']!r}" for t in tables))
        pos = select_finalist(usable, penalty, float(rc["max_time_change_pct"]))
        chosen = usable[pos]
        pick = tables.index(chosen)
        ctbl = chosen["table"]
        cb = str(ctbl.baseline_method.iloc[0])
        fell_back = not any(
            float(r["time_change_pct"]) <= float(rc["max_time_change_pct"])
            for r in ctbl[ctbl.method != cb].to_dict("records"))
        print(f"  -> shipped finalist {pick} "
              f"({'pre-registered rule' if not fell_back else 'RULE FELL BACK'})",
              flush=True)

        payload = payload_of(n, chosen, tables, pick,
                             float(rc["max_time_change_pct"]), fell_back,
                             solver=solver, control_method=control_method)
        out = v["demo_tasks_dir"] / f"tasks_{n}.json"
        write_demo_asset(out, payload)
        outputs[n] = payload
        print(f"  wrote {out.name}", flush=True)

        # Every finalist, not just the shipped one. The shipped payload points a
        # reader at this file to check that the task set was not chosen by
        # looking at the answer, and until now nothing wrote it: the pointer
        # resolved to a missing file, which is worse than no pointer, because it
        # reads as evidence that is merely elsewhere.
        #
        # The spread is the point. `select_finalist` takes the best of
        # `N_FINALISTS[n]` draws, so the shipped number is the best of several
        # and a reader cannot tell how selective that was from the winner alone.
        search[n] = {
            "n_tasks": n,
            "zone_radius_m": float(zone_radius),
            "n_candidate_sets_sampled": len(cands),
            "n_finalists": len(tables),
            "shipped_index": int(pick),
            "rule_fell_back": bool(fell_back),
            "selection_rule": payload["selection"]["rule"],
            "selection_screen": payload["selection"]["screen"],
            "selection_does_not_use_the_lambda_zero_split": (
                "The `lambda_zero_control` block on each finalist separates the "
                "four-method table's saving into 'the descent found a better "
                "tour' and 'the heat term avoided hot roads'. That split was "
                "measured AFTER the selection rule was written and is NOT part "
                "of it. Re-ranking the finalists on it now would be choosing the "
                "set that best flatters the heat term, which is the failure the "
                "rule exists to prevent. The split is reported for every "
                "finalist so the reader can see what the rule passed over."),
            "lambda_zero_split_range_pct": [
                round(float(min(t["control"]["heat_term_reduction_pct"]
                                for t in tables)), 4),
                round(float(max(t["control"]["heat_term_reduction_pct"]
                                for t in tables)), 4)],
            "pool_straight_freedom_median_pct": float(np.median(fr)),
            "without_the_rule": (
                "The best exposure reduction any finalist reached, ignoring the "
                "travel-time ceiling. Shipped only if the ceiling excluded all "
                "of them."),
            "finalists": [
                {
                    "index": k,
                    "shipped": k == pick,
                    "tsp_distance_engine": str(t.get("tsp_engine") or ""),
                    "valid": bool(t.get("tsp_ok")),
                    "candidate_idx": [int(i) for i in t["set"]["idx"]],
                    "road_names": [str(x["road_name"]) for x in t["tasks"]],
                    "thermal_bands": [int(x["thermal_band"]) for x in t["tasks"]],
                    "rhes_at_departure": [round(float(x["rhes_at_departure"]), 3)
                                          for x in t["tasks"]],
                    "route_freedom_pct": float(t["set"]["freedom"]["spread_pct"]),
                    "solve_seconds": round(float(t["seconds"]), 2),
                    # The lambda-zero split, for every finalist. The selection
                    # rule does NOT use it - see `select_finalist` and the
                    # report: it was left pre-registered after this measurement
                    # showed the headline number is mostly not the heat term.
                    # Recorded here so the spread across the pool is visible and
                    # so "we did not pick the set that flatters the heat term"
                    # is checkable rather than asserted.
                    "lambda_zero_control": t["control"],
                    "comparison": [
                        {kk: (round(float(vv), 4)
                              if isinstance(vv, (int, float, np.floating)) else vv)
                         for kk, vv in rr.items()}
                        for rr in t["table"].to_dict("records")],
                }
                for k, t in enumerate(tables)
            ],
        }

    search_out = v["artifacts_dir"] / "demo_task_search.json"
    write_json(search_out, search)
    print(f"\n[tasks] wrote {search_out.name} "
          f"({sum(len(s['finalists']) for s in search.values())} finalists)", flush=True)
    print(f"[tasks] done ({time.time() - t0:.0f}s)", flush=True)
    return outputs


def lambda_zero_reading(control: dict, comp: list[dict],
                        control_method: str) -> dict:
    """The prose and the two flags that describe the heat-weight-off control.

    Split out of `payload_of` so the wording can be regenerated from a payload
    that is already on disk, without re-running the ten-minute solver search. The
    first version of this text was written inline and shipped inside the three
    payload files; correcting a single word would otherwise have meant re-running
    every finalist. `scripts/v1_1/find_demo_task_sets.py` is the only other
    caller, and it goes through `payload_of`, so the two paths cannot drift.

    `comp` is the payload's own `comparison` list (the four method rows), which
    is what makes the on-disk regeneration exact: every number here is recomputed
    from the same records the reader sees, not from a saved intermediate.
    """
    base = next(r for r in comp if r["method"] == control["baseline_method"])
    heat = next(r for r in comp if r["method"] == control_method)

    # Which row is being split, and whether it is also the table's best row, is a
    # fact the reader would otherwise have to reconstruct by cross-reading the
    # two tables - and the answer differs per set (n=10's table winner is
    # heatshield_exposure at +4.30% while the split runs on heatshield_balanced
    # at +4.29%). One clause removes the chance that the number under the word
    # "best" is not the best number.
    # NaN sorts unpredictably in `max`, and the baseline row's own
    # `exposure_reduction_pct` is NaN by construction (it is what the others are
    # measured against), so a NaN that survives the filter must not be allowed
    # to become "the best row" and put a `nan%` into the prose.
    def _key(r: dict) -> float:
        v = r.get("exposure_reduction_pct")
        return float(v) if isinstance(v, (int, float)) and v == v else float("-inf")

    others = [r for r in comp if r["method"] != control["baseline_method"]]
    best = max(others, key=_key, default=heat)
    is_best = bool(best["method"] == control_method)

    # Every number the prose quotes (the two step shares, the headline) is
    # recomputed here from `comp`, so the sentence cannot describe a payload
    # other than the one it is stored in -- and the sentence says which total
    # each share is a share *of*, because they are not shares of the same one:
    # the search's share is of the baseline row, the heat term's is of the
    # control. Adding them is the natural misreading and it is off by ~0.02 pp.
    return {
        "split_is_table_best": is_best,
        "table_best_method": str(best["method"]),
        "reading": (
            "Two computed steps. First the same method with the heat weight at "
            "zero: that is what the search found without looking at heat. Then "
            "the heat weight switched back on: that is what the heat term added. "
            f"The table shows {control_method} at "
            f"{float(control['total_reduction_pct']):+.2f}% against "
            f"{base['method']}. Turning the heat weight off, the same search "
            f"already reaches "
            f"{float(control['exposure_reduction_vs_baseline_pct']):+.2f}% of "
            f"{base['method']}; turning it back on takes a further "
            f"{float(control['heat_term_reduction_pct']):+.2f}% off that "
            "control's own remaining exposure. Those two shares are of "
            "different totals - one of the baseline row, one of the control - "
            "so they compose rather than add, and adding them overshoots the "
            "headline. "
            + ("This is the table's best row." if is_best else
               f"This is NOT the table's best row - {best['method']} scores "
               f"{float(best['exposure_reduction_pct']):+.2f}% - but it is the "
               "only method with a heat-weight-off twin, so it is the only row "
               "the split can be computed on.")),
    }


def payload_of(n: int, chosen: dict, tables: list[dict], pick: int,
               ceiling: float, fell_back: bool, solver=None,
               control_method: str = "heatshield_balanced") -> dict:
    """The demo task payload, plus the full finalist table it was drawn from."""
    # `ts` used to arrive as a parameter; it was dropped from the signature while
    # `zone_radius_m` below kept reading it, so every call raised NameError and
    # `demo/tasks/` stayed empty — the API route that serves these files was
    # answering 404 for a payload that had never once been written. Read from
    # config here instead, which is where every other caller of `_ts()` gets it.
    ts = _ts()
    tbl = chosen["table"]
    service = float(chosen["tasks"][0]["service_minutes"])
    comp = []
    for r in tbl.to_dict("records"):
        comp.append({k: (round(float(v), 4) if isinstance(v, (int, float, np.floating))
                         else v) for k, v in r.items()})

    # The decomposition. Run once, here, so the two shares are measured for the
    # shipped set rather than reasoned about, and reported whether or not they
    # flatter the method.
    control = dict(chosen.get("control") or {})
    base = next(r for r in comp
                if r["method"] == str(tbl.baseline_method.iloc[0]))
    heat = next(r for r in comp if r["method"] == control_method)
    total_reduction = float(heat["exposure_reduction_pct"])

    def _share(a: float, b: float) -> float:
        return round(100.0 * (1.0 - b / a), 4) if a else 0.0

    control["baseline_method"] = str(base["method"])
    control["exposure_reduction_vs_baseline_pct"] = _share(
        float(base["total_exposure"]), float(control["total_exposure"]))
    control["time_change_vs_baseline_pct"] = round(
        100.0 * (float(control["travel_minutes"]) / float(base["travel_minutes"]) - 1), 4)
    control["heat_term_reduction_pct"] = _share(
        float(control["total_exposure"]), float(heat["total_exposure"]))
    control["heat_term_time_change_pct"] = round(
        100.0 * (float(heat["travel_minutes"]) / float(control["travel_minutes"]) - 1), 4)
    # The three shares have two different denominators, and that is not a
    # detail: `exposure_reduction_vs_baseline_pct` and `total_reduction_pct`
    # are shares of the *baseline* row's exposure, while
    # `heat_term_reduction_pct` is a share of the *control's* own exposure --
    # the second step is measured on what the first step left. So the two steps
    # compose multiplicatively
    # (`1 - total/100 == (1 - search/100) * (1 - heat/100)`), and adding them
    # overshoots the headline by ~0.02 pp on the shipped sets. The prose in
    # `lambda_zero_reading` names which denominator each number is a share of,
    # because a reader who adds them will otherwise find the total off.
    control["total_reduction_pct"] = round(total_reduction, 4)
    # Everything the split's own prose asserts is built here, from `comp`.
    control.update(lambda_zero_reading(control, comp, control_method))

    return {
        "scenario_id": f"tasks_{n}",
        "name": f"HeatShield demo - {n} tasks",
        "n_tasks": n,
        "depot_lonlat": depot_of(chosen["tasks"]),
        "depot_note": "Synthetic depot at the centre of the work zone. Chosen so the "
                      "in-zone routing is what the comparison measures, not the drive "
                      "out to the zone.",
        "zone_radius_m": float((chosen.get("set") or {}).get(
            "zone_radius_m", ts["zone_radius_m"])),
        "zone_radius_configured_m": float(ts["zone_radius_m"]),
        "start_utc": START_UTC,
        "start_local": "2026-07-20 10:00 (Asia/Shanghai)",
        "scored_at_utc": DEPARTURE_UTC,
        "service_minutes": service,
        "tasks": chosen["tasks"],
        "comparison": comp,
        "selection": {
            "rule": "among finalists whose added travel time is <= "
                    f"{ceiling:.0f}%, take the largest demo_score = "
                    "exposure_reduction_pct - 0.7 * max(time_change_pct, 0)",
            "shipped_index": int(pick),
            "n_finalists": len(tables),
            "rule_fell_back": bool(fell_back),
            "validity_gate": {
                "requirement": "the `tsp_distance` row must have been produced "
                               "by OR-Tools (`order_engine == 'ortools'`)",
                "why": "Otherwise `solve` fell back to nearest-neighbour and the "
                       "row keeps the TSP name, so the four-method table would "
                       "show two computations as four rows. A finalist that "
                       "fails this is not a worse demo, it is not a comparison.",
                "shipped_engine": str(chosen.get("tsp_engine") or ""),
                "invalid_finalists": [
                    {"index": k, "engine": str(t.get("tsp_engine") or "")}
                    for k, t in enumerate(tables) if not t.get("tsp_ok")],
            },
            "screen": "none - finalists are a uniform draw from the candidate "
                      "pool, seeded at RS+n so the shortlist is reproducible "
                      "without being selected",
            "screen_dropped": {
                "name": "route_freedom",
                "why": "Measured against the solver's own result before being "
                       "trusted. Straight-line route freedom correlates -0.302 "
                       "with the achievable exposure reduction over 24 six-task "
                       "sets at a 1500 m zone; the road-network version of the "
                       "same quantity correlates -0.103. Neither predicts what "
                       "it was screening for, so sorting finalists by it made "
                       "the shortlist a function of noise. Recorded here rather "
                       "than deleted, because the pool's freedom spread is "
                       "still reported below.",
                "pool_straight_freedom_median_pct": float(
                    np.median([t["set"]["freedom"]["spread_pct"] for t in tables])),
            },
            "note": "The task set was not chosen for the exposure reduction it "
                    "produced. Every candidate in the pool was equally eligible "
                    "for the shortlist; only the choice *within* the shortlist "
                    "uses the solver's result, and that rule is fixed above and "
                    "applied to all three set sizes. Every finalist's full table "
                    "is in artifacts/v1_1/demo_task_search.json.",
        },
        "route_freedom": chosen["set"]["freedom"],
        "lambda_zero_control": control,
        "thermal_span": {
            "bands_present": sorted({t["thermal_band"] for t in chosen["tasks"]}),
            "rhes_min": min(t["rhes_at_departure"] for t in chosen["tasks"]),
            "rhes_max": max(t["rhes_at_departure"] for t in chosen["tasks"]),
        },
        "demo_task_disclaimer": DEMO_TASK_DISCLAIMER,
        "demo_task_disclaimer_zh": DEMO_TASK_DISCLAIMER_ZH,
        "disclaimer": "Simulated work orders on real road nodes. No real "
                      "municipal inspection order, patrol plan or crew schedule "
                      "exists in this project.",
        "scientific_boundary": BOUNDARY_EN,
        "scientific_boundary_zh": BOUNDARY_ZH,
    }
