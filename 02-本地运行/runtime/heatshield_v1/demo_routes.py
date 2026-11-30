"""Search for heat-aware route demo cases instead of picking them by eye.

v1 shipped `artifacts/v1/route_presets.json`, built by scanning 40 candidate
pairs. That is enough to prove the trade-off exists, but a demo needs the *best*
cases, and "best" has to be defined before the search or it is just a nicer word
for cherry-picking. This module fixes the definitions in `config.yaml`
(`v1_1.route_search`), samples from the real network, and writes whatever the
rules select - including when that is unimpressive.

What is fixed before the search
-------------------------------
* the OD separation window (500-3000 m, per the v1.1 spec);
* the departure hour every candidate is scored at;
* the three lambdas the front end displays (`shortest` 0.0, `balanced` 1.0,
  `exposure_first` 5.0) - the same three for every case, so no case is shown at
  a lambda chosen to flatter it. The *search* additionally sweeps a denser
  lambda set, but only to avoid missing a good case, never to display one;
* the case definitions in `select_cases`, and `demo_score`.

Sampling is uniform over pairs of nodes inside the largest connected component,
so every sampled pair is genuinely routable. No pair is discarded for having a
small saving - discarding those is how a search turns into a selection.

Boundary: RHES is a relative 0-100 indicator. Exposure here is
RHES x travel-minutes, a relative quantity. It is not WBGT and not a safety
threshold, and no route in this file is described as safe.
"""

from __future__ import annotations

import json
import time

import numpy as np
import pandas as pd

from .common import CFG, ensure_dirs, write_json
from .v11 import BOUNDARY_EN, BOUNDARY_ZH, v11_paths, write_demo_asset

RS = 42
# A displayed case is rejected above this, because a detour that costs more than
# the threshold is not a demo of anything a person would choose.
MAX_DISPLAY_TIME_CHANGE_PCT = 25.0


def _read_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _search_params(rc: dict, departure, lambdas) -> dict:
    """The parameters that decide what a row *means*.

    Only these invalidate a cached row set. The selection rules are deliberately
    absent: changing a rule must not force a re-search, which is the whole point
    of caching the rows.
    """
    return {
        "departure_utc": str(pd.Timestamp(departure).isoformat()),
        "search_lambdas": [float(x) for x in lambdas],
        "n_samples": int(rc["n_samples"]),
        "min_od_m": float(rc["min_od_m"]),
        "max_od_m": float(rc["max_od_m"]),
        "mean_rhes_ceiling": float(rc["mean_rhes_ceiling"]),
        "seed": RS,
    }


def _rc() -> dict:
    return CFG["v1_1"]["route_search"]


def sample_od_pairs(graph, n: int, min_m: float, max_m: float,
                    seed: int = RS) -> list[dict]:
    """Uniform pairs of graph nodes whose straight-line separation is in range.

    Both endpoints are nodes of the largest connected component, so a route
    between them exists by construction - connectivity is not a filter applied
    afterwards, it is the sampling frame.
    """
    from pyproj import Transformer

    big = graph.largest_component_node_ids()
    if len(big) < 2:
        return []
    xy = graph.node_xy[big]
    rng = np.random.default_rng(seed)
    tr = Transformer.from_crs(32651, 4326, always_xy=True)

    out, seen = [], set()
    # Draw in batches; rejection sampling on a distance window is cheap and
    # keeps the joint distribution uniform over qualifying pairs.
    for _ in range(n * 40):
        if len(out) >= n:
            break
        i, j = rng.integers(0, len(big), 2)
        if i == j:
            continue
        key = (int(min(big[i], big[j])), int(max(big[i], big[j])))
        if key in seen:
            continue
        d = float(np.hypot(*(xy[i] - xy[j])))
        if not (min_m <= d <= max_m):
            continue
        seen.add(key)
        o = tr.transform(float(xy[i][0]), float(xy[i][1]))
        t = tr.transform(float(xy[j][0]), float(xy[j][1]))
        out.append({"origin": [round(o[0], 6), round(o[1], 6)],
                    "dest": [round(t[0], 6), round(t[1], 6)],
                    "od_straight_m": round(d, 1),
                    "origin_node": int(big[i]), "dest_node": int(big[j])})
    return out


# Decimal places every stored routing metric is written at.
#
# This is not cosmetic. `app/backend/demo_api.py::live_route_case` recomputes a
# case and compares it to the stored one at 4 decimals. It used to round only
# the *fresh* side and then demand agreement within 1e-6 relative tolerance,
# which a stored value carrying full float precision can never meet: measured on
# these cases, `distance_km` 2.414248140493637 against a fresh 2.4142 is a 4.8e-5
# disagreement - entirely storage precision, no drift at all - and the badge
# whose whole job is to prove the cache is live read `identical: false` on all
# three cases, next to a difference table showing "2.4142 vs 2.4142".
# `demo_tasks` has always written its metrics rounded to 4; this side had not,
# and that was the whole asymmetry. The differ now rounds both sides, so it is
# robust to either convention - but the payload should still be written at the
# precision it is compared at, or the badge is only green by luck.
PAYLOAD_DP = 4


def stored_precision(d: dict) -> dict:
    """Round a payload dict's floats to `PAYLOAD_DP`.

    Applied both where the metrics are built and where a case is written, so a
    row replayed from `demo_route_search_rows.json` - measured back when the
    metrics were still raw - lands in the payload at the same precision as a
    freshly routed one. Ints (`n_edges`) and lists (`edge_index`) pass through
    untouched; only floats are measurements here.
    """
    return {k: (round(v, PAYLOAD_DP) if isinstance(v, float) else v)
            for k, v in d.items()}


def evaluate_pair(graph, heat, pair: dict, departure: str,
                  lambdas: list[float], display: dict) -> dict | None:
    """Route one OD pair at every lambda, then reduce to the three shown routes.

    Returns None when the pair produced no route at any lambda - reported as a
    count, never silently dropped into a denominator that then looks smaller.
    """
    from .routing import route

    o, d = tuple(pair["origin"]), tuple(pair["dest"])
    by_lambda, seen_edges = {}, {}
    for lam in lambdas:
        r = route(graph, heat, o, d, departure, lambda_heat=float(lam), cfg=CFG)
        if not r.get("found"):
            continue
        sig = tuple(r["edge_index"])
        by_lambda[float(lam)] = r
        seen_edges.setdefault(sig, float(lam))
    if 0.0 not in by_lambda:
        return None

    base = by_lambda[0.0]

    def metrics(r):
        return stored_precision({
            "lambda_heat": float(r["lambda_heat"]),
            "distance_m": float(r["distance_m"]),
            "distance_km": float(r["distance_km"]),
            "travel_minutes": float(r["travel_minutes"]),
            "cumulative_exposure_rhes_minutes": float(r["exposure_rhes_minutes"]),
            "max_rhes": float(r["max_rhes"]),
            "mean_rhes": float(r["mean_rhes"]),
            "n_edges": int(r["n_edges"]),
        })

    # The three displayed routes are looked up at their fixed lambdas; a lambda
    # that returned nothing for this pair falls back to the nearest one that
    # did, and the substitution is recorded rather than hidden.
    shown, substitutions = {}, {}
    for name, lam in display.items():
        lam = float(lam)
        if lam in by_lambda:
            shown[name] = metrics(by_lambda[lam])
            continue
        if by_lambda:
            near = min(by_lambda, key=lambda x: abs(x - lam))
            shown[name] = metrics(by_lambda[near])
            shown[name]["lambda_heat"] = lam
            substitutions[name] = {"requested_lambda": lam,
                                   "used_lambda": float(near)}

    # The heat-avoiding route is the best exposure among ALL swept lambdas, not
    # just the displayed ones - the search is allowed to look harder than the UI.
    best_lam = min(by_lambda, key=lambda x: by_lambda[x]["exposure_rhes_minutes"])
    best = by_lambda[best_lam]
    exp_red = 100.0 * (base["exposure_rhes_minutes"]
                       - best["exposure_rhes_minutes"]) / base["exposure_rhes_minutes"]
    time_chg = 100.0 * (best["travel_minutes"] - base["travel_minutes"]) / base["travel_minutes"]
    dist_chg = 100.0 * (best["distance_m"] - base["distance_m"]) / base["distance_m"]

    penalty = float(_rc()["demo_score_time_penalty"])
    return {
        "origin": pair["origin"], "dest": pair["dest"],
        "origin_node": pair["origin_node"], "dest_node": pair["dest_node"],
        "od_straight_m": pair["od_straight_m"],
        "departure_utc": departure,
        "shortest": metrics(base),
        "best_heat_lambda": float(best_lam),
        "best_heat": metrics(best),
        "displayed_routes": shown,
        "display_substitutions": substitutions,
        "exposure_reduction_pct": float(exp_red),
        "time_change_pct": float(time_chg),
        "distance_change_pct": float(dist_chg),
        "demo_score": float(exp_red - penalty * max(time_chg, 0.0)),
        "n_distinct_routes": len(seen_edges),
        "lambdas_that_routed": sorted(by_lambda),
        # edge_index lists let the map draw exactly what the router traversed.
        "route_edges": {
            "shortest": by_lambda[0.0]["edge_index"],
            "best_heat": best["edge_index"],
        },
    }


def select_cases(rows: list[dict]) -> dict[str, dict]:
    """The three demo cases, by pre-registered rules.

    B - the largest exposure reduction, still inside the time ceiling.
    A - the best `demo_score`: a small time cost for a real exposure cut.
    C - the steepest *visible* trade-off: most exposure reduction per unit of
        extra time, among cases that cost at least `case_c_min_time_change_pct`
        percent. A's rule excludes what C's rule requires, so they are different
        questions rather than two names for one.

    B is drawn first, because "strongest exposure reduction" is a claim about
    the whole sample and stops being true if another case has already taken the
    best pair. Drawing A first left B labelled `最大程度避热` while showing a
    *smaller* reduction than A - the label and the number disagreed, which is
    the one thing a selection rule must not do.

    Each case is a distinct OD pair. If one pair would win two categories, the
    next-best qualifying pair is taken for the later one, so the demo never
    shows the same pair three times under three headings. At the top of this
    distribution the three winners are close together; the report says so rather
    than implying the labels mark three very different outcomes.
    """
    rc = _rc()
    ceiling = float(rc["max_time_change_pct"])
    a_cap = float(rc["case_a_max_time_change_pct"])
    c_floor = float(rc["case_c_min_time_change_pct"])

    usable = [r for r in rows if r["time_change_pct"] <= ceiling
              and r["exposure_reduction_pct"] > 0]

    def take(cands, key, used):
        for r in sorted(cands, key=key, reverse=True):
            k = (tuple(r["origin"]), tuple(r["dest"]))
            if k not in used:
                return r
        return None

    used, out = set(), {}

    # Which cases had already claimed a pair when this one was drawn. Recorded on
    # the returned row because the rule text has to state the exclusion: the OD
    # pair that wins "max demo_score under the 5% cap" on the *whole* sample is
    # case B's pair, so a rule string that omits "excluding the pairs already
    # taken" describes a different pair from the one in its own payload. A reader
    # with `demo_route_search.csv` open computes the score, finds B's pair on top,
    # and concludes the payload does not follow its stated rule.
    def take(cands, key, used, prior=()):
        for r in sorted(cands, key=key, reverse=True):
            k = (tuple(r["origin"]), tuple(r["dest"]))
            if k not in used:
                return dict(r, excluded_prior_cases=list(prior))
        return None

    b = take(usable, lambda r: r["exposure_reduction_pct"], used)
    if b:
        used.add((tuple(b["origin"]), tuple(b["dest"])))
        out["case_b"] = b

    a = take([r for r in usable if r["time_change_pct"] <= a_cap],
             lambda r: r["demo_score"], used, prior=[k for k in ("case_b",) if k in out])
    if a:
        used.add((tuple(a["origin"]), tuple(a["dest"])))
        out["case_a"] = a

    steep = [r for r in usable if r["time_change_pct"] >= c_floor]
    c = take(steep, lambda r: r["exposure_reduction_pct"] / max(r["time_change_pct"], 1e-9),
             used, prior=[k for k in ("case_b", "case_a") if k in out])
    # `steep` can be empty on a network where no pair both saves exposure and
    # costs 5 % of the time. Falling back keeps the slot filled, and the reason
    # is recorded so the report can say which rule actually produced the case.
    if c is None:
        c = take(usable, lambda r: r["demo_score"], used,
                 prior=[k for k in ("case_b", "case_a") if k in out])
        if c:
            c = dict(c, rule_fallback="no pair met the case C time floor")
    if c:
        used.add((tuple(c["origin"]), tuple(c["dest"])))
        out["case_c"] = c
    return out


# Diagnostic OD bands. These are NOT the demo set - the demo keeps to the
# spec's 500-3000 m. They exist so the report can answer "why are the savings
# small?" with a measurement instead of an assertion: exposure is RHES x
# travel-minutes, so the room a detour has to pay for itself grows with trip
# length, and the top band is there to show the trend continuing.
DIAGNOSTIC_BANDS_M = [(500, 1000), (1000, 2000), (2000, 3000),
                      (3000, 5000), (5000, 8000)]


def scan_bands(graph, heat, departure: str, per_band: int = 150,
               seed: int = RS + 7) -> list[dict]:
    """Median/p90 exposure saving per OD distance band, same routers as the demo.

    Three lambdas only (shortest, balanced, exposure-first) - enough for a
    trend, and this runs on top of the main search rather than replacing it.
    """
    out = []
    for lo, hi in DIAGNOSTIC_BANDS_M:
        pairs = sample_od_pairs(graph, per_band, float(lo), float(hi), seed=seed)
        if not pairs:
            out.append({"band_m": [lo, hi], "n": 0})
            continue
        rows = [r for r in (evaluate_pair(graph, heat, p, departure,
                                          [0.0, 1.0, 5.0], {"shortest": 0.0})
                            for p in pairs) if r is not None]
        st = reduction_stats(rows)
        out.append({"band_m": [lo, hi], "n": st["n"],
                    "median_pct": st["median_pct"], "p90_pct": st["p90_pct"],
                    "max_pct": st["max_pct"],
                    "median_time_change_pct": st["median_time_change_pct"],
                    "median_route_minutes": float(np.median(
                        [r["shortest"]["travel_minutes"] for r in rows]))
                    if rows else float("nan")})
        print(f"    band {lo:5d}-{hi:5d} m: n={st['n']:4d} "
              f"median={st['median_pct']:+.2f}%  max={st['max_pct']:+.2f}%",
              flush=True)
    return out


def tail_note(stats: dict | None) -> str:
    """Where this case sits in the sample, in the payload, next to its number.

    A case's headline is a tail value. Without this sentence the payload shows a
    double-digit saving with nothing saying that most pairs save nothing, which
    is the reading §10/§22 forbid. The numbers come from `reduction_stats` over
    the same 600 rows this case was drawn from.
    """
    if not stats or not stats.get("n"):
        return ""
    return (f"This pair is in the tail of that sample, not a typical one: over "
            f"the {int(stats['n'])} sampled pairs the median exposure reduction "
            f"is {float(stats['median_pct']):+.2f}% and only "
            f"{int(stats['n_above_5pct'])} of {int(stats['n'])} exceed 5%. "
            f"The three demo cases are drawn from those pairs.")


def _route_payload(row: dict, case_id: str, label: str, rule: str,
                   stats: dict | None = None) -> dict:
    """The JSON the front end loads for one case.

    `stats` is the distribution this case was drawn from. It is carried into the
    payload's own `note` on purpose: the payload previously described only how
    the pair was *sampled* ("from a uniform sample of routable node pairs"),
    never where its number sits in that sample, so a reader who opened only
    `case_a.json` saw +9.97% with nothing to say that it is one of seven pairs
    out of 600. `test_demo_routes.py` asserts the note names the distribution.
    """
    disp = row["displayed_routes"]
    return {
        "case_id": case_id,
        "label": label,
        "selection_rule": rule,
        "origin": row["origin"], "dest": row["dest"],
        "od_straight_m": row["od_straight_m"],
        "departure_utc": row["departure_utc"],
        # Every metric here goes through `stored_precision`, because `row` may
        # have come from the reused search file - measured before the metrics
        # were rounded - and the live/cached differ compares at that precision.
        "routes": {
            "shortest": {**stored_precision(disp["shortest"]),
                         "edge_index": row["route_edges"]["shortest"]},
            "balanced": stored_precision(dict(disp.get("balanced", disp["shortest"]))),
            "exposure_first": stored_precision(
                dict(disp.get("exposure_first", disp["shortest"]))),
        },
        "best_heat": {**stored_precision(row["best_heat"]),
                      "edge_index": row["route_edges"]["best_heat"]},
        "headline": {
            "exposure_reduction_pct": round(row["exposure_reduction_pct"], 3),
            "time_change_pct": round(row["time_change_pct"], 3),
            "distance_change_pct": round(row["distance_change_pct"], 3),
            "baseline_exposure": round(row["shortest"]["cumulative_exposure_rhes_minutes"], 1),
            "heat_aware_exposure": round(row["best_heat"]["cumulative_exposure_rhes_minutes"], 1),
        },
        "display_substitutions": row.get("display_substitutions", {}),
        "n_distinct_routes_found": row["n_distinct_routes"],
        "note": (
            "Computed by the shipped router on the real road network at the "
            "stated departure time. The origin/destination pair was selected by "
            "the rule in `selection_rule`, from a uniform sample of routable "
            "node pairs; the percentages are that pair's computed outcome - "
            "produced by the router, not observed on the street. "
            + tail_note(stats)
        ),
        "sampled_distribution": stats or {},
    }


ROWS_FILE = "demo_route_search_rows.json"


def main(verbose: bool = True, reuse: bool = False) -> dict:
    """Search 600 OD pairs and write the three demo cases.

    `reuse` reloads the per-pair rows from the last run instead of re-routing
    them. The full search costs ~7 minutes, and the *selection rule* is the part
    most likely to change (a label that turned out to disagree with its number,
    say). Re-running the router to re-apply a rule would make the rule look
    expensive to correct, and a selection rule nobody wants to touch is how a
    mislabelled case survives. The rows are pure measurements, so replaying them
    through a changed rule is exact, not an approximation.

    `reuse` is refused when the cached rows were measured under different search
    parameters - the departure hour, the lambda grid or the sampling bounds -
    because those change what the rows mean.
    """
    from .heat_engine import HeatEngine
    from .routing import HeatLookup, RoadGraph

    p = ensure_dirs()
    v = v11_paths()
    rc = _rc()
    t0 = time.time()

    departure = rc["demo_departure_utc"]
    lambdas = [float(x) for x in rc["search_lambdas"]]
    display = {k: float(x) for k, x in rc["display"].items()}

    rows_path = v["artifacts_dir"] / ROWS_FILE
    cached = None
    if reuse and rows_path.exists():
        cached = _read_json(rows_path)
        if cached.get("search_params") != _search_params(rc, departure, lambdas):
            print("[routes] cached rows were computed under different search "
                  "parameters - re-running the search", flush=True)
            cached = None

    if cached is not None:
        rows, unroutable = cached["rows"], int(cached.get("n_unroutable", 0))
        print(f"[routes] reused {len(rows)} rows from {ROWS_FILE} "
              f"(computed {cached.get('computed_at', 'unknown')})", flush=True)
    else:
        graph = RoadGraph()
        heat = HeatLookup(HeatEngine())
        print(f"[routes] graph ready ({time.time()-t0:.1f}s) "
              f"{graph.stats()['n_edges']} edges", flush=True)

        pairs = sample_od_pairs(graph, int(rc["n_samples"]),
                                float(rc["min_od_m"]), float(rc["max_od_m"]))
        print(f"[routes] sampled {len(pairs)} OD pairs in "
              f"[{rc['min_od_m']:.0f}, {rc['max_od_m']:.0f}] m", flush=True)

        rows, unroutable = [], 0
        for k, pair in enumerate(pairs, 1):
            r = evaluate_pair(graph, heat, pair, departure, lambdas, display)
            if r is None:
                unroutable += 1
            else:
                rows.append(r)
            if verbose and k % 100 == 0:
                print(f"    {k}/{len(pairs)} evaluated, {len(rows)} routable "
                      f"({time.time()-t0:.0f}s)", flush=True)

        write_json(rows_path, {
            # Not `measured_at`: the value is when the search ran, and there is
            # nothing measured about it. The name asserted an instrument.
            "computed_at": pd.Timestamp.utcnow().isoformat(),
            "search_params": _search_params(rc, departure, lambdas),
            "n_unroutable": unroutable,
            "rows": rows,
        })

    stats = reduction_stats(rows)
    cases = select_cases(rows)
    print(f"[routes] {len(rows)} routable / {unroutable + len(rows)} sampled; "
          f"median saving {stats['median_pct']:.2f}%, max {stats['max_pct']:.2f}%",
          flush=True)

    if cached is not None:
        bands = cached["bands"]
        print("[routes] diagnostic OD bands (reused):", flush=True)
        # `scan_bands` keys the interval as `band_m: [lo, hi]`; this printer read
        # `b['lo_m']` / `b['hi_m']`, which no band has ever carried. The `reuse`
        # path therefore raised KeyError on its first line of output - it had
        # never been run with a cached file, which is also why the rule-only
        # regeneration it exists for kept going through the 7-minute search.
        for b in bands:
            lo, hi = b["band_m"]
            print(f"    band {lo:5.0f}-{hi:5.0f} m: n={b['n']:4d} "
                  f"median={b['median_pct']:+.2f}%  max={b['max_pct']:+.2f}%",
                  flush=True)
    else:
        print("[routes] diagnostic OD bands (not the demo set):", flush=True)
        bands = scan_bands(graph, heat, departure)
        cached_bands = bands
        blob = _read_json(rows_path)
        blob["bands"] = cached_bands
        write_json(rows_path, blob)

    # Built from what `select_cases` actually did, not typed out beside it. The
    # exclusion clause is generated from each row's own `excluded_prior_cases`,
    # so a rule that stops matching its payload has to stop matching the code
    # that produced the payload first.
    RULE_TEXT = {
        "case_a": "max demo_score among pairs whose time change is "
                  f"<= {rc['case_a_max_time_change_pct']:.0f}%",
        "case_b": "max exposure_reduction_pct inside the "
                  f"{rc['max_time_change_pct']:.0f}% time ceiling",
        "case_c": "max exposure_reduction_pct per unit of time change, among "
                  f"pairs costing >= {rc['case_c_min_time_change_pct']:.0f}% "
                  "extra time",
    }
    QUALIFIER = {"case_a": " (best balanced)",
                 "case_b": " (strongest exposure reduction)",
                 "case_c": " (clearest trade-off)"}

    def _rule(cid: str, row: dict) -> str:
        prior = list(row.get("excluded_prior_cases") or [])
        base = RULE_TEXT[cid]
        if prior:
            base += ", excluding the pair already taken by " + " and ".join(prior)
        return base + QUALIFIER[cid]

    rules = {cid: _rule(cid, row) for cid, row in cases.items()}
    labels = {"case_a": "Case A — Best Balanced",
              "case_b": "Case B — Strongest Exposure Reduction",
              "case_c": "Case C — Clearest Trade-off"}
    written = []
    for cid, row in cases.items():
        payload = _route_payload(row, cid, labels[cid], rules[cid], stats=stats)
        out = v["demo_routes_dir"] / {"case_a": "case_a.json",
                                      "case_b": "case_b.json",
                                      "case_c": "case_c.json"}[cid]
        write_demo_asset(out, payload)
        written.append(str(out.relative_to(v["demo_routes_dir"].parents[1])))
        print(f"  [case] {out.name}: exposure {row['exposure_reduction_pct']:+.2f}% "
              f"time {row['time_change_pct']:+.2f}%", flush=True)

    summary = {
        "created_utc": pd.Timestamp.now("UTC").isoformat(),
        "departure_utc": departure,
        "n_sampled": unroutable + len(rows), "n_routable": len(rows),
        "n_unroutable": unroutable,
        "od_window_m": [float(rc["min_od_m"]), float(rc["max_od_m"])],
        "display_lambdas": display,
        "search_lambdas": lambdas,
        "reduction_stats": stats,
        "n_meeting_spec": stats["n_above_5pct_under_10pct"],
        "diagnostic_bands": bands,
        "cases": {k: {"rule": rules[k],
                      "exposure_reduction_pct": round(vv["exposure_reduction_pct"], 3),
                      "time_change_pct": round(vv["time_change_pct"], 3),
                      "origin": vv["origin"], "dest": vv["dest"],
                      "od_straight_m": vv["od_straight_m"]}
                  for k, vv in cases.items()},
        "scientific_boundary": BOUNDARY_EN,
        "scientific_boundary_zh": BOUNDARY_ZH,
    }
    write_json(v["artifacts_dir"] / "demo_route_search.json", summary)
    # The CSV carries the endpoints' coordinates as well as their node ids. With
    # node ids alone the shipped table could not be joined to a case payload -
    # the payloads key their endpoints by lon/lat - so a reader who wanted to
    # check that a case really is the winner of its stated rule had no way to
    # find the case's row. `demo_route_search.json` recorded the coordinates, but
    # the CSV is the file someone actually opens to recompute.
    pd.DataFrame([{**{k: vv for k, vv in r.items()
                      if not isinstance(vv, (dict, list))},
                   "origin_lon": r["origin"][0], "origin_lat": r["origin"][1],
                   "dest_lon": r["dest"][0], "dest_lat": r["dest"][1]}
                  for r in rows]).to_csv(
        v["artifacts_dir"] / "demo_route_search.csv", index=False)
    print(f"[routes] wrote {len(written)} cases + demo_route_search.csv "
          f"({time.time()-t0:.0f}s)", flush=True)
    return {"summary": summary, "rows": rows, "cases": cases, "stats": stats}


def reduction_stats(rows: list[dict]) -> dict:
    """What the sample actually produced. Reported as-is, however small."""
    if not rows:
        return {"n": 0, "median_pct": float("nan"), "p90_pct": float("nan"),
                "max_pct": float("nan"), "n_positive": 0,
                "n_above_5pct": 0, "n_above_5pct_under_10pct": 0,
                "median_time_change_pct": float("nan")}
    e = np.array([r["exposure_reduction_pct"] for r in rows], dtype=float)
    t = np.array([r["time_change_pct"] for r in rows], dtype=float)
    return {
        "n": int(len(rows)),
        "median_pct": float(np.median(e)),
        "p90_pct": float(np.percentile(e, 90)),
        "max_pct": float(e.max()),
        "min_pct": float(e.min()),
        "n_positive": int((e > 0).sum()),
        "n_above_5pct": int((e > 5).sum()),
        # The spec's target shape: exposure down more than 5 % for under 10 %
        # more time. Counted here so the report can state how often it occurs
        # rather than implying it is typical.
        "n_above_5pct_under_10pct": int(((e > 5) & (t < 10)).sum()),
        "median_time_change_pct": float(np.median(t)),
    }


if __name__ == "__main__":
    main()
