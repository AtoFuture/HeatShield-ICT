"""Heat-aware time-dependent routing on the road segment graph.

Cost model (documented, no hidden terms):

    travel_minutes(e)   = length_m(e) / walking_speed / 60
    exposure(e, t)      = integral RHES(e, s) ds over traversal  [RHES-minutes]
    normalised_exposure = exposure / 100
    edge_cost(e, t)     = travel_minutes(e) + lambda_heat * normalised_exposure(e, t)

`lambda_heat = 0` reproduces the shortest-time route exactly, so the baseline is
not a separate code path that could drift from the heat-aware one.

Each edge is split at the existing 15-minute field boundaries, so its exposure
uses the field throughout traversal. Because the edge cost varies with time, the search
keeps a small Pareto set of (arrival_time, cost) labels per node and prunes
dominated ones; a plain Dijkstra would be wrong here.

Oneway: the v0 audit found no reliable one-way field, so every edge is treated as
bidirectional rather than guessing. `access_denied` segments are kept but flagged.
"""

from __future__ import annotations

import heapq
import math
from collections import OrderedDict
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from .common import CFG, paths

MAX_LABELS_PER_NODE = 6

# The heat field is bucketed at 15 minutes. The router identifies a bucket by
# its integer nanosecond index rather than by formatting a bucket key string:
# `Timestamp.value // BUCKET_NS` measured ~46x cheaper than the equivalent
# `bucket_key()` call, and the search asks for it once per popped label (>50 k
# times on a single cross-town route).
BUCKET_NS = 15 * 60 * 1_000_000_000


@dataclass
class Edge:
    road_id: str
    u: int
    v: int
    length_m: float
    geometry: object = None
    access_denied: bool = False


class RoadGraph:
    """Noded road graph.

    The v0 segments are OSM ways. If each way is treated as one graph edge
    between its own first and last vertex, two roads that cross without sharing
    a vertex cannot be turned between, and the "network" falls apart into
    hundreds of disconnected fragments — measured on this dataset: 1 372
    components, largest holding 48.6% of nodes.

    How many pairs that disconnects is bounded by that share, without measuring
    anything: two points land in the same component with probability
    `sum(p_i^2)`, whose minimum under "the largest component is 0.4858" is when
    all remaining mass sits in one component — `0.4858^2 + 0.5142^2 = 0.5004`.
    So same-component probability is at least 0.5004, and at *most* 50.0% of
    pairs cross components.

    The share was typed as 67.8% here until 2026-09-18; the component count
    reproduces exactly, the share does not, and no construction tried (counts by
    way / by length, 0-3 decimals, WGS84 3-7 digits, UTM50N, any shared vertex,
    the raw OSM extract) reproduces it either. Both numbers are computed in
    `generate_reports._pre_noding_stats()` — this docstring restates them.

    This read "*no route at all* between ordinary points in the study area"
    until 2026-09-18. That is a universal claim, and the largest-component share
    in the same sentence refutes it: every pair inside the largest component is
    connected. That survives the 67.8% -> 48.6% correction — 48.6% is still
    enough for the inside of the largest component to be connected.

    So the geometries are noded first (`unary_union` splits every line at every
    intersection), and the resulting pieces become the graph edges. One v0
    segment can therefore produce several edges; each keeps its parent
    `road_id`, which is what RHES is keyed on.

    Turning is still only possible where two lines actually touch. Two roads
    that cross in the real world but are drawn as a bridge/underpass with no
    shared node stay separate here — the graph does not invent connectivity
    that the geometry does not have.
    """

    def __init__(self, cfg: dict | None = None, snap_decimals: int = 1):
        """snap_decimals=1 -> endpoints within 0.1 m in projected metres merge."""
        import geopandas as gpd
        from shapely import STRtree
        from shapely.ops import unary_union

        self.cfg = cfg or CFG
        p = paths()
        g = gpd.read_file(p["roads_geojson"])
        if g.crs is None or g.crs.to_epsg() != 32651:
            g = g.to_crs(32651)
        g = g[g.geometry.notna() & ~g.geometry.is_empty].reset_index(drop=True)
        if "access_denied" not in g.columns:
            g["access_denied"] = False

        self.roads = g
        self.edges: list[Edge] = []
        self.adj: dict[int, list[int]] = {}
        self._nodes: dict[tuple, int] = {}
        self._node_xy: list[tuple[float, float]] = []
        self._comp: np.ndarray | None = None   # cached component labels
        self.n_snapped = 0
        self.n_raw_segments = len(g)

        # Node every line against every other: intersections become real nodes.
        merged = unary_union(g.geometry.to_numpy())
        pieces = list(merged.geoms) if hasattr(merged, "geoms") else [merged]

        tree = STRtree(g.geometry.to_numpy())
        denied = g.access_denied.fillna(False).astype(bool).to_numpy()
        road_ids = g.road_id.astype(str).to_numpy()
        self.n_pieces_no_source = 0

        for piece in pieces:
            if piece.is_empty or piece.geom_type not in ("LineString", "LinearRing"):
                if piece.geom_type == "MultiLineString":
                    sub = list(piece.geoms)
                else:
                    continue
            else:
                sub = [piece]
            for line in sub:
                coords = list(line.coords)
                if len(coords) < 2:
                    continue
                try:
                    j = int(tree.nearest(line.interpolate(0.5, normalized=True)))
                except Exception:
                    j = -1
                if j < 0:
                    self.n_pieces_no_source += 1
                    rid = "unknown"
                    ad = False
                else:
                    rid = str(road_ids[j])
                    ad = bool(denied[j])
                u = self._node(coords[0][0], coords[0][1], snap_decimals)
                v = self._node(coords[-1][0], coords[-1][1], snap_decimals)
                length = float(line.length)
                if u == v and length < 1.0:
                    continue  # degenerate loop
                e = Edge(road_id=rid, u=u, v=v, length_m=length, geometry=line)
                e.access_denied = ad
                idx = len(self.edges)
                self.edges.append(e)
                self.adj.setdefault(u, []).append(idx)
                self.adj.setdefault(v, []).append(idx)

        self.node_xy = np.array(self._node_xy, dtype=float) if self._node_xy else np.zeros((0, 2))
        self._node_x: list[float] = [xy[0] for xy in self._node_xy]
        self._node_y: list[float] = [xy[1] for xy in self._node_xy]
        self._fast_adj: list[tuple[tuple[int, float, str, int], ...]] = [
            tuple(
                (self.edges[ei].v if self.edges[ei].u == u else self.edges[ei].u,
                 self.edges[ei].length_m,
                 self.edges[ei].road_id,
                 ei)
                for ei in self.adj.get(u, ())
            )
            for u in range(len(self._node_xy))
        ]
        self._access_denied = set(road_ids[denied].tolist())
        from pyproj import Transformer
        self._tr_to_32651 = Transformer.from_crs(4326, 32651, always_xy=True)
        self._tr_to_4326 = Transformer.from_crs(32651, 4326, always_xy=True)
        cen = g.geometry.centroid
        self._road_cx = cen.x.to_numpy(dtype=float)
        self._road_cy = cen.y.to_numpy(dtype=float)
        self._road_ids = road_ids
        raw_names = g["road_name"].fillna("").astype(str).to_numpy() if "road_name" in g.columns else np.full(len(g), "", dtype=object)
        self._road_names = np.array([
            "" if (not s.strip() or s.strip().lower() in {"nan", "none", "unnamed", "未命名道路"}) else s.strip()
            for s in raw_names
        ], dtype=object)
        if "tree_cover_ratio_20m" in g.columns:
            self._road_tree20 = pd.to_numeric(g["tree_cover_ratio_20m"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
        elif p.get("static_features") and p["static_features"].is_file():
            sf = pd.read_parquet(p["static_features"], columns=["road_id", "tree_cover_ratio_20m"])
            tree_lookup = dict(zip(sf["road_id"].astype(str), pd.to_numeric(sf["tree_cover_ratio_20m"], errors="coerce").fillna(0.0)))
            self._road_tree20 = np.array([float(tree_lookup.get(str(rid), 0.0)) for rid in road_ids], dtype=float)
        else:
            self._road_tree20 = np.zeros(len(g), dtype=float)
        self._road_class = (
            g["road_class"].fillna("").astype(str).to_numpy()
            if "road_class" in g.columns else np.full(len(g), "", dtype=object)
        )
        self._road_meta: dict[str, dict] = {
            str(self._road_ids[k]): {
                "road_name": str(self._road_names[k]),
                "tree_cover_ratio_20m": float(self._road_tree20[k]),
                "road_class": str(self._road_class[k]),
                "cx": float(self._road_cx[k]),
                "cy": float(self._road_cy[k]),
            }
            for k in range(len(self._road_ids))
        }
        self._landmark_dist_m: tuple[list[float], ...] | None = None

    def ensure_landmarks(self, n_landmarks: int = 8) -> tuple[list[float], ...]:
        """Compute and cache exact undirected graph distances (metres) from K landmarks (ALT)."""
        if self._landmark_dist_m is not None:
            return self._landmark_dist_m
        n_nodes = len(self._node_xy)
        if n_nodes == 0:
            self._landmark_dist_m = ()
            return ()
        comp_ids = self.largest_component_node_ids()
        if comp_ids.size == 0:
            self._landmark_dist_m = ()
            return ()
        fast_adj = self._fast_adj
        inf = float("inf")

        def _dijkstra(seed: int) -> list[float]:
            dist = [inf] * n_nodes
            dist[seed] = 0.0
            pq = [(0.0, seed)]
            heappop_fn = heapq.heappop
            heappush_fn = heapq.heappush
            while pq:
                d_u, u = heappop_fn(pq)
                if d_u > dist[u]:
                    continue
                for v, length_m, _, _ in fast_adj[u]:
                    nd = d_u + length_m
                    if nd < dist[v]:
                        dist[v] = nd
                        heappush_fn(pq, (nd, v))
            return dist

        # Farthest-point landmark selection across the largest component:
        # start from extreme SW node for determinism, then iteratively pick max(min_dist).
        sw_idx = int(comp_ids[int(np.argmin(self.node_xy[comp_ids, 0] + self.node_xy[comp_ids, 1]))])
        d0 = _dijkstra(sw_idx)
        first_lm = max(comp_ids.tolist(), key=lambda idx: d0[idx] if math.isfinite(d0[idx]) else -1.0)
        rows: list[list[float]] = []
        min_cover = [inf] * n_nodes
        next_seed = int(first_lm)
        for _ in range(max(1, min(int(n_landmarks), int(comp_ids.size)))):
            row = _dijkstra(next_seed)
            rows.append(row)
            best_node = next_seed
            best_val = -1.0
            for idx in comp_ids:
                ii = int(idx)
                rv = row[ii]
                if rv < min_cover[ii]:
                    min_cover[ii] = rv
                mv = min_cover[ii]
                if math.isfinite(mv) and mv > best_val:
                    best_val = mv
                    best_node = ii
            if best_val <= 0.0:
                break
            next_seed = best_node
        self._landmark_dist_m = tuple(rows)
        return self._landmark_dist_m

    def nearest_road_info(self, lon: float, lat: float) -> dict:
        """Snap WGS84 `(lon, lat)` to graph + resolve nearest named Chinese road."""
        node, snap_m = self.nearest_node(lon, lat)
        nx, ny = self._node_x[node], self._node_y[node]
        snapped_lon, snapped_lat = self._tr_to_4326.transform(nx, ny)
        x, y = self._tr_to_32651.transform(lon, lat)
        d_road = np.hypot(self._road_cx - x, self._road_cy - y)
        idx = int(np.argmin(d_road))
        road_id = str(self._road_ids[idx])
        road_name = str(self._road_names[idx])
        nearby_named = ""
        if not road_name:
            named_mask = np.array([bool(nm) for nm in self._road_names], dtype=bool)
            if named_mask.any():
                d_named = np.where(named_mask, d_road, np.inf)
                n_idx = int(np.argmin(d_named))
                if float(d_named[n_idx]) <= 260.0:
                    nearby_named = f"{self._road_names[n_idx]}支路"
        label = road_name or nearby_named or f"路网节点 #{node}"
        tol = float((self.cfg.get("routing") or {}).get("snap_tolerance_m", 500.0))
        return {
            "node": int(node),
            "snap_distance_m": round(float(snap_m), 1),
            "inside_route_coverage": bool(math.isfinite(snap_m) and snap_m <= tol),
            "longitude": round(float(snapped_lon), 6),
            "latitude": round(float(snapped_lat), 6),
            "road_id": road_id,
            "road_name": road_name or None,
            "label": label,
            "tree_cover_ratio_20m": round(float(self._road_tree20[idx]), 3),
        }

    def search_named_roads(self, query: str, limit: int = 5) -> list[dict]:
        """Offline substring search over named routable roads in the study area."""
        q = str(query or "").strip().lower()
        if not q or len(self._road_ids) == 0:
            return []
        main_comp = set(int(n) for n in self.largest_component_node_ids().tolist())
        road_to_edge_node: dict[str, int] = {}
        road_lengths: dict[str, float] = {}
        for e in self.edges:
            if e.u in main_comp:
                road_lengths[e.road_id] = road_lengths.get(e.road_id, 0.0) + e.length_m
                road_to_edge_node.setdefault(e.road_id, e.u)
        grouped: dict[str, list[int]] = {}
        for idx, nm in enumerate(self._road_names):
            if not nm:
                continue
            if q in nm.lower() and str(self._road_ids[idx]) in road_to_edge_node:
                grouped.setdefault(nm, []).append(idx)
        ranked = sorted(
            grouped.items(),
            key=lambda kv: (
                0 if kv[0].lower() == q else (1 if kv[0].lower().startswith(q) else 2),
                -sum(road_lengths.get(str(self._road_ids[i]), 0.0) for i in kv[1]),
                kv[0],
            ),
        )[:max(1, int(limit))]
        results = []
        for nm, indices in ranked:
            # Pick segment closest to group's median centroid so multi-segment streets land mid-corridor.
            mx = float(np.median([self._road_cx[i] for i in indices]))
            my = float(np.median([self._road_cy[i] for i in indices]))
            best_i = min(indices, key=lambda i: math.hypot(self._road_cx[i] - mx, self._road_cy[i] - my))
            rid = str(self._road_ids[best_i])
            node = road_to_edge_node[rid]
            lon, lat = self._tr_to_4326.transform(self._node_x[node], self._node_y[node])
            tree_mean = float(np.mean([self._road_tree20[i] for i in indices]))
            results.append({
                "name": nm,
                "address": f"杭州下沙路网 · 树冠覆盖率 {round(tree_mean * 100)}%",
                "district": "钱塘区",
                "source": "HeatShield 本地具名路网",
                "longitude": round(float(lon), 6),
                "latitude": round(float(lat), 6),
                "road_id": rid,
                "inside_route_coverage": True,
                "snap_distance_m": 0.0,
            })
        return results

    def corridor_shade_highlights(self, edge_indexes: list[int], top_k: int = 3) -> list[dict]:
        """Extract high-canopy shade corridor segments traversed by or adjacent to a route."""
        if not edge_indexes:
            return []
        seen_names: set[str] = set()
        candidates: list[tuple[float, dict]] = []
        for raw_ei in edge_indexes:
            ei = int(raw_ei)
            if ei < 0 or ei >= len(self.edges):
                continue
            edge = self.edges[ei]
            meta = self._road_meta.get(edge.road_id)
            if not meta:
                continue
            tree = float(meta["tree_cover_ratio_20m"])
            if tree < 0.08 and meta["road_class"] not in {"footway", "residential", "service"}:
                continue
            mid = edge.geometry.interpolate(0.5, normalized=True) if edge.geometry is not None else None
            cx, cy = (float(mid.x), float(mid.y)) if mid is not None else (meta["cx"], meta["cy"])
            lon, lat = self._tr_to_4326.transform(cx, cy)
            name = meta["road_name"] or "社区遮阴支路"
            dedup_key = f"{name}:{round(lon, 3)}:{round(lat, 3)}"
            if dedup_key in seen_names:
                continue
            seen_names.add(dedup_key)
            score = (tree + (0.18 if meta["road_class"] in {"footway", "residential", "service"} else 0.0)) * math.log1p(max(edge.length_m, 10.0))
            candidates.append((score, {
                "name": f"{name}（林荫走廊）" if tree >= 0.25 else f"{name}（低热支路）",
                "kind": "shade_corridor",
                "tree_cover_pct": round(tree * 100, 1),
                "longitude": round(float(lon), 6),
                "latitude": round(float(lat), 6),
                "road_id": edge.road_id,
            }))
        candidates.sort(key=lambda item: -item[0])
        return [item[1] for item in candidates[:max(1, int(top_k))]]

    def piece_geometries(self):
        """(edge_id, road_id, geometry) for every graph edge — used by the map."""
        return [(i, e.road_id, e.geometry) for i, e in enumerate(self.edges)]

    def road_length(self, road_id: str) -> float:
        """Total graph length of one v0 segment (sum over its pieces)."""
        return float(sum(e.length_m for e in self.edges if e.road_id == road_id))

    def _node(self, x: float, y: float, decimals: int) -> int:
        key = (round(x, decimals), round(y, decimals))
        i = self._nodes.get(key)
        if i is None:
            i = len(self._node_xy)
            self._nodes[key] = i
            self._node_xy.append((key[0], key[1]))
        return i

    # ------------------------------------------------------------------ queries
    def nearest_node(self, lon: float, lat: float) -> tuple[int, float]:
        """Snap a WGS84 point to the nearest graph node; returns (node, distance_m)."""
        x, y = self._tr_to_32651.transform(lon, lat)
        if len(self.node_xy) == 0:
            raise ValueError("empty graph")
        d = np.hypot(self.node_xy[:, 0] - x, self.node_xy[:, 1] - y)
        i = int(np.argmin(d))
        return i, float(d[i])

    def component_labels(self) -> np.ndarray:
        """Union-find component id per node, computed once and cached.

        A small number of fragments always remain: roads that are genuinely
        isolated in the source geometry (service roads, a way drawn across a
        river with no junction). They are labelled, not merged — a route between
        two of them is reported as unreachable rather than faked.

        Cached because `route()` calls this on every query to short-circuit
        unreachable pairs; recomputing it there would cost ~43 k Python
        operations per call and defeat the point.
        """
        if self._comp is not None:
            return self._comp
        parent = list(range(len(self.node_xy)))

        def find(a):
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        for e in self.edges:
            ra, rb = find(e.u), find(e.v)
            if ra != rb:
                parent[rb] = ra
        self._comp = np.array([find(i) for i in range(len(self.node_xy))], dtype=np.int64)
        return self._comp

    def components(self) -> dict:
        """Connected components — reported, not silently repaired."""
        lab = self.component_labels()
        sizes: dict[int, int] = {}
        for r in lab:
            sizes[int(r)] = sizes.get(int(r), 0) + 1
        order = sorted(sizes.values(), reverse=True)
        return {
            "n_nodes": len(self.node_xy),
            "n_edges": len(self.edges),
            "n_components": len(sizes),
            "largest_component_nodes": order[0] if order else 0,
            "largest_component_share": (order[0] / max(len(self.node_xy), 1)) if order else 0.0,
            "component_sizes_top10": order[:10],
        }

    def largest_component_node_ids(self) -> np.ndarray:
        """Node ids inside the single largest connected component."""
        lab = self.component_labels()
        if lab.size == 0:
            return np.zeros(0, dtype=np.int64)
        vals, counts = np.unique(lab, return_counts=True)
        return np.where(lab == vals[int(np.argmax(counts))])[0]

    def stats(self) -> dict:
        lengths = np.array([e.length_m for e in self.edges])
        return {
            "n_edges": len(self.edges),
            "n_raw_segments": self.n_raw_segments,
            "n_pieces_without_source": self.n_pieces_no_source,
            "noding": ("segments are noded at every geometric intersection before "
                       "becoming graph edges; one v0 segment may yield several edges, "
                       "each keeping its parent road_id"),
            "total_length_km": float(lengths.sum() / 1000.0),
            "mean_segment_m": float(lengths.mean()) if lengths.size else 0.0,
            "n_access_denied_segments": len(self._access_denied),
            "oneway_modelled": False,
            "oneway_note": (
                "No reliable one-way field exists in the v0 data, so every edge is "
                "bidirectional. Directionality is not invented."
            ),
        }


class HeatLookup:
    """Caches the RHES field per 15-minute bucket so a route request does not
    recompute the whole city for every edge relaxation.

    Sizing this cache is the single largest performance lever in the scheduler,
    and it does **not** degrade gracefully when it is too small. Measured on
    `scenario_a_6tasks`, a 4-method comparison (`compare()`) against a working
    set of roughly 30 buckets:

        max_buckets=8   5 317 misses   ~310 s of a 746 s run
        max_buckets=96      ~30 misses   ~2 s

    A cyclic access pattern evicts each bucket just before it is asked for
    again, so nearly every call misses. One bucket is a 0.4 MB dict over
    18 622 roads — a full day of them is ~38 MB, which is cheap next to the
    ~50x runtime it saves. Hence the default is a whole day, from
    `cache.heat_field_buckets`.

    LRU rather than FIFO: the scheduler returns to the departure bucket of each
    leg far more often than it walks forward through its time horizon.
    """

    def __init__(self, engine, max_buckets: int | None = None):
        self.engine = engine
        if max_buckets is None:
            max_buckets = int((CFG.get("cache") or {}).get("heat_field_buckets", 96))
        self.max_buckets = max(1, int(max_buckets))
        self._cache: OrderedDict[str, dict[str, float]] = OrderedDict()
        self._min_cache: dict[str, tuple[float, bool]] = {}
        self.hits = 0
        self.misses = 0

    @staticmethod
    def _key(ts) -> str:
        from .shadow import bucket_key
        return bucket_key(ts, 15)

    def rhes_map(self, ts) -> dict[str, float]:
        k = self._key(ts)
        m = self._cache.get(k)
        if m is not None:
            self._cache.move_to_end(k)
            self.hits += 1
            return m
        self.misses += 1
        df = self.engine.road_heat(ts)
        vals = df.rhes.to_numpy(dtype=float)
        m = dict(zip(df.road_id.to_numpy(), vals))
        all_finite = bool(vals.size > 0 and np.isfinite(vals).all())
        min_v = float(vals.min()) if all_finite else 0.0
        self._min_cache[k] = (min_v, all_finite)
        self._cache[k] = m
        while len(self._cache) > self.max_buckets:
            evicted_k, _ = self._cache.popitem(last=False)
            self._min_cache.pop(evicted_k, None)
        return m

    def bucket_floor_rhes(self, ts, expected_roads: int) -> float:
        """Return an exact lower bound on RHES across all roads for `ts`'s bucket."""
        m = self.rhes_map(ts)
        if len(m) < expected_roads:
            return 0.0
        k = self._key(ts)
        info = self._min_cache.get(k)
        if info is not None:
            min_v, all_finite = info
            return min_v if all_finite else 0.0
        vals = list(m.values())
        if not vals or not all(math.isfinite(v) for v in vals):
            return 0.0
        return float(min(vals))

    def cache_stats(self) -> dict:
        n = self.hits + self.misses
        return {"hits": self.hits, "misses": self.misses,
                "hit_rate": (self.hits / n) if n else None,
                "cached_buckets": len(self._cache), "max_buckets": self.max_buckets}

    def invalidate(self, ts=None) -> None:
        """Drop the bucket affected by a refreshed environment snapshot."""
        if ts is None:
            self._cache.clear()
            self._min_cache.clear()
            return
        k = self._key(ts)
        self._cache.pop(k, None)
        self._min_cache.pop(k, None)

    def rhes(self, road_id: str, ts) -> float:
        return self.rhes_map(ts).get(road_id, np.nan)



def _minutes(length_m: float, speed_ms: float) -> float:
    return length_m / max(speed_ms, 1e-6) / 60.0


def _admissible_horizon_bound(graph: RoadGraph, heat: HeatLookup, t0_ns: int,
                              lambda_heat: float, n_buckets: int = 5) -> tuple[float, float]:
    """Return `(min_cost_multiplier, horizon_minutes_from_t0)` for exact A* pruning."""
    if lambda_heat <= 0.0 or graph.n_pieces_no_source > 0:
        return 1.0, 0.0
    floor_fn = getattr(heat, "bucket_floor_rhes", None)
    b0 = t0_ns // BUCKET_NS
    expected = int(graph.n_raw_segments)
    floors: list[float] = []
    try:
        for k in range(n_buckets):
            ts_b = pd.Timestamp((b0 + k) * BUCKET_NS, tz="UTC")
            if floor_fn is not None:
                fl = float(floor_fn(ts_b, expected))
            else:
                rmap = heat.rhes_map(ts_b)
                if len(rmap) < expected:
                    return 1.0, 0.0
                vals = list(rmap.values())
                if not vals or not all(math.isfinite(v) for v in vals):
                    return 1.0, 0.0
                fl = float(min(vals))
            if fl <= 0.0:
                return 1.0, 0.0
            floors.append(fl)
    except Exception:
        return 1.0, 0.0
    r_floor = min(floors) if floors else 0.0
    mult = 1.0 + float(lambda_heat) * max(r_floor, 0.0) / 100.0
    horizon_min = ((b0 + n_buckets) * BUCKET_NS - t0_ns) / 60e9
    return mult, max(0.0, float(horizon_min))


def route(graph: RoadGraph, heat: HeatLookup, origin, dest, departure,
          lambda_heat: float = 0.0, cfg: dict | None = None) -> dict:
    """Time-dependent heat-aware route.

    `origin`/`dest` are (lon, lat) in WGS84 or graph node ids.
    """
    cfg = cfg or CFG
    rc = cfg["routing"]
    speed = float(rc["walking_speed_ms"])

    # The one input whose behaviour is unpredictable rather than merely wrong.
    # Two things below are written on the assumption that the heat term
    # `lambda_heat * expo / 100` is non-negative, which holds exactly when
    # lambda_heat >= 0:
    #
    #   * `_h` is straight-line walking time, and its own comment justifies the
    #     bound with "the heat term is non-negative, so this never overestimates".
    #     For lambda_heat < 0 that justification is void, so `_h` is no longer
    #     admissible and the search stops settling nodes in cost order.
    #   * `step` is negative on every edge with `r_eff > -100 / lambda_heat`,
    #     which the dominance pruning below does not allow for.
    #
    # The first is *not* a large-|lambda_heat| effect, which is what an earlier
    # version of this comment claimed ("negative edge costs"), and getting that
    # wrong would have set the guard in the wrong place. Measured on this graph,
    # one cross-town query at the same departure time:
    #
    #   lambda_heat = +1.0   no negative edge   0.35 s
    #   lambda_heat = -1.0   no negative edge   25.9 s   <- 74x, and not one
    #                                                      negative edge cost
    #                                                      anywhere in the field
    #                                                      (max RHES 79.22 here,
    #                                                      threshold is 100)
    #   lambda_heat = -2.0   73% negative       0.96 s   <- faster than +1.0
    #   lambda_heat = -3.0   100% negative      >60 s
    #
    # So the failure is not "slow": slow, fast and non-terminating all coexist,
    # and nothing about the input says which one a caller gets. Raised here as
    # well as at the API boundary because a caller who imports the library
    # directly should not be able to turn a wrong answer into a hang.
    if not np.isfinite(lambda_heat) or lambda_heat < 0:
        raise ValueError(
            f"lambda_heat must be finite and >= 0, got {lambda_heat!r}; the edge "
            f"cost is only monotone for non-negative lambda_heat")

    if isinstance(origin, (int, np.integer)):
        src, d_src = int(origin), 0.0
    else:
        src, d_src = graph.nearest_node(*origin)
    if isinstance(dest, (int, np.integer)):
        dst, d_dst = int(dest), 0.0
    else:
        dst, d_dst = graph.nearest_node(*dest)

    t0 = pd.Timestamp(departure)
    if t0.tzinfo is None:
        t0 = t0.tz_localize("UTC")

    # `snap_tolerance_m` sits in config.yaml with the comment "max distance from
    # a query point to the graph" — and nothing read it. `nearest_node` always
    # returns *some* node, so the tolerance was the only thing that could have
    # said "this point is not on the network", and it was never consulted:
    #
    #   (0, 0)        snapped to node 1990 at 18 252 km and routed from there
    #   (999, 999)    snapped to node 0 at inf — which is not JSON, so the 200
    #                 response failed to serialise and surfaced as a 500
    #
    # Both were answered as if the caller had named a real place. Within the
    # project everything already snaps well inside the tolerance (the 40 preset
    # endpoints at <= 0.1 m, both depots at 10.6 m), so this refuses only points
    # that were never in the study area to begin with.
    #
    # Checked before the component test below, because a point far enough out
    # usually lands in a different component as well — and "different connected
    # components" would then be a true statement about the wrong problem.
    tol = float(rc["snap_tolerance_m"])
    off_graph = (not np.isfinite(d_src)) or (not np.isfinite(d_dst)) \
        or d_src > tol or d_dst > tol
    if off_graph:
        if np.isfinite(d_src) and np.isfinite(d_dst):
            why = (f"origin is {d_src:.1f} m and dest is {d_dst:.1f} m from the "
                   f"nearest road; the tolerance is {tol:.0f} m")
        else:
            # A point this far out does not project into the graph's CRS at all,
            # so `nearest_node` returns inf — there is no distance to compare.
            why = (f"origin/dest does not project into the study area "
                   f"(snap distance {d_src} m / {d_dst} m)")
        return {"found": False, "reason": "snap_too_far",
                "message": f"{why}. The point is outside the modelled network.",
                "origin": [src, d_src], "dest": [dst, d_dst],
                "departure_utc": str(t0), "lambda_heat": float(lambda_heat)}

    # Unreachable by construction: two different connected components. Return
    # before searching, because the alternative is exhausting the source's whole
    # component to prove what the labels already say. Measured on a cross-town
    # cross-component pair that is 2.45 s of search per call, and the scheduler
    # asks for such pairs repeatedly — they are exactly the legs whose tasks sit
    # on an isolated fragment.
    comp = graph.component_labels()
    if comp[src] != comp[dst]:
        return {"found": False, "reason": "different_connected_components",
                "origin": [src, d_src], "dest": [dst, d_dst],
                "departure_utc": str(t0), "lambda_heat": float(lambda_heat)}

    # Pareto labels per node. Each label is a dict keyed by a unique seq so a
    # popped heap entry can tell whether its label survived domination pruning.
    tz = t0.tzinfo
    counter = 0

    # Arrival times are integers of nanoseconds from the epoch, not Timestamps.
    # `pd.Timedelta` construction and Timestamp addition dominated the inner
    # loop (one per edge relaxation); `int(tm * 60e9)` is the same number of
    # nanoseconds pandas would have produced — pandas truncates toward zero here,
    # and 500 000 sampled values agree exactly — for the cost of a multiply.
    # The instant is what matters everywhere downstream (`road_heat`, `bucket_key`
    # and `solar_position` all normalise to UTC), so only the final payload is
    # rendered back through `pd.Timestamp(..., tz=tz)`.
    # Sequence-indexed parent table. Rejected sequence slots hold None so a
    # surviving child's parent id stays `all_labels[seq - 1]` without keeping
    # a full dict alive for every edge relaxation.
    all_labels: list[dict | None] = []

    # A* lower bound: straight-line time to the destination. Any path costs at
    # least its own walking time, and the heat term is non-negative, so this
    # never overestimates — the search stays exact, it just stops expanding the
    # half of the city that is walking away from the destination. Without it a
    # 2 km query expands most of the 20 k nodes, which is what made the
    # scheduler's repeated re-pricing slow.
    #
    # `the heat term is non-negative` is a real precondition, not a remark: it
    # holds exactly when lambda_heat >= 0, and the guard at the top of this
    # function exists to keep it true. If that guard is ever relaxed, this bound
    # stops being admissible and the search silently stops being exact.
    dst_x = graph._node_x[dst]
    dst_y = graph._node_y[dst]
    node_x = graph._node_x
    node_y = graph._node_y
    fast_adj = graph._fast_adj
    inv_speed_min = 1.0 / (max(speed, 1e-6) * 60.0)
    hypot = math.hypot
    isfinite = math.isfinite
    heappop = heapq.heappop
    heappush = heapq.heappush
    heuristic_cache: dict[int, float] = {}
    h_mult, h_horizon_min = _admissible_horizon_bound(graph, heat, t0.value, float(lambda_heat))
    lm_rows = graph.ensure_landmarks()
    dst_lm = tuple((row, row[dst]) for row in lm_rows if isfinite(row[dst]))

    def _h_time(node: int) -> float:
        cached = heuristic_cache.get(node)
        if cached is not None:
            return cached
        best_m = hypot(node_x[node] - dst_x, node_y[node] - dst_y)
        for row, d_dst in dst_lm:
            du = row[node]
            if isfinite(du):
                diff = abs(d_dst - du) - 1e-6
                if diff > best_m:
                    best_m = diff
        value = best_m * inv_speed_min
        heuristic_cache[node] = value
        return value

    def _h_cost(node: int, elapsed_min: float) -> float:
        ht = _h_time(node)
        if h_mult <= 1.0:
            return ht
        rem_hor = h_horizon_min - elapsed_min
        if rem_hor <= 0.0:
            return ht
        if ht <= rem_hor:
            return ht * h_mult
        return rem_hor * h_mult + (ht - rem_hor)

    # Compact fixed-slot list per label:
    # [0:seq, 1:node, 2:arrival, 3:cost, 4:exposure, 5:time_min, 6:parent_seq, 7:edge_tuple, 8:alive]
    def _new_label(node, arrival, cost, exposure, time_min, parent, edge):
        nonlocal counter
        counter += 1
        return [counter, node, arrival, cost, exposure, time_min, parent, edge, True]

    start = _new_label(src, t0.value, 0.0, 0.0, 0.0, 0, None)
    all_labels.append(start)
    labels: dict[int, list[list]] = {src: [start]}
    pq = [(_h_cost(src, 0.0), 0.0, start[0], src, start)]
    best_final = None
    best_cost = float("inf")
    field_cache: dict[int, dict[str, float]] = {}

    while pq:
        f_score, cost, _, node, lab = heappop(pq)
        if not lab[8]:
            continue  # dominated or evicted in O(1)
        if f_score >= best_cost:
            break     # A* admissible lower bound reached best settled destination cost
        if cost >= best_cost:
            continue
        if node == dst:
            best_final = lab
            best_cost = cost
            continue
        arrival = lab[2]
        b = arrival // BUCKET_NS
        field = field_cache.get(b)
        if field is None:
            field = heat.rhes_map(pd.Timestamp(arrival, tz="UTC"))
            field_cache[b] = field
        boundary = (b + 1) * BUCKET_NS
        parent_seq = lab[0]
        base_expo = lab[4]
        base_tm = lab[5]
        for nxt, length_m, road_id, ei in fast_adj[node]:
            tm = length_m * inv_speed_min
            arr_next = arrival + int(tm * 60.0 * 1e9)
            r = field.get(road_id, np.nan)
            r_eff = float(r) if isfinite(r) else 0.0
            r_peak = r_eff
            expo = r_eff * tm
            if arr_next > boundary:
                first_minutes = (boundary - arrival) / 60e9
                expo = r_eff * first_minutes
                remaining = tm - first_minutes
                cursor = boundary
                while remaining > 0:
                    next_bucket = cursor // BUCKET_NS
                    next_field = field_cache.get(next_bucket)
                    if next_field is None:
                        next_field = heat.rhes_map(pd.Timestamp(cursor, tz="UTC"))
                        field_cache[next_bucket] = next_field
                    value = next_field.get(road_id, np.nan)
                    score = float(value) if isfinite(value) else 0.0
                    minutes = min(remaining, BUCKET_NS / 60e9)
                    expo += score * minutes
                    if score > r_peak:
                        r_peak = score
                    remaining -= minutes
                    cursor += BUCKET_NS
                r_eff = expo / tm
            step = tm + lambda_heat * (expo * 0.01)
            new_cost = cost + step
            if new_cost >= best_cost:
                continue
            bucket = labels.get(nxt)
            if bucket is None:
                cand = _new_label(nxt, arr_next, new_cost, base_expo + expo,
                                  base_tm + tm, parent_seq,
                                  (road_id, tm, r_eff, ei, length_m, r_peak))
                labels[nxt] = [cand]
                all_labels.append(cand)
                h_nxt = _h_cost(nxt, base_tm + tm)
                if new_cost + h_nxt < best_cost:
                    heappush(pq, (new_cost + h_nxt, new_cost, cand[0], nxt, cand))
                continue
            dominated = False
            for l in bucket:
                if l[2] <= arr_next and l[3] <= new_cost:
                    dominated = True
                    break
            if dominated:
                counter += 1
                all_labels.append(None)
                continue
            kept = []
            for l in bucket:
                if arr_next <= l[2] and new_cost <= l[3]:
                    l[8] = False
                else:
                    kept.append(l)
            cand = _new_label(nxt, arr_next, new_cost, base_expo + expo,
                              base_tm + tm, parent_seq,
                              (road_id, tm, r_eff, ei, length_m, r_peak))
            kept.append(cand)
            if len(kept) > MAX_LABELS_PER_NODE:
                kept.sort(key=lambda l: l[3])
                for evicted in kept[MAX_LABELS_PER_NODE:]:
                    evicted[8] = False
                del kept[MAX_LABELS_PER_NODE:]
            labels[nxt] = kept
            if not cand[8]:
                all_labels.append(None)
                continue
            all_labels.append(cand)
            h_nxt = _h_cost(nxt, base_tm + tm)
            if new_cost + h_nxt < best_cost:
                heappush(pq, (new_cost + h_nxt, new_cost, cand[0], nxt, cand))

    if best_final is None:
        return {"found": False, "origin_node": src, "dest_node": dst,
                "message": "no path between the snapped nodes (graph may be disconnected)"}

    steps = []
    lab = best_final
    while lab[7] is not None:                 # walk the parent chain back to the start
        steps.append(lab[7])
        lab = all_labels[lab[6] - 1]
    steps.reverse()
    edge_ids = [p[0] for p in steps]          # parent road_id, per traversed piece
    edge_index = [p[3] for p in steps]        # graph edge index, for exact geometry
    edge_len = np.array([p[4] for p in steps])
    times = np.array([p[1] for p in steps])
    rhes_vals = np.array([p[2] for p in steps])
    exposure = float(best_final[4])
    dist = float(edge_len.sum())
    arrival = pd.Timestamp(int(best_final[2]), tz="UTC").tz_convert(tz)
    return {
        "found": True,
        "lambda_heat": float(lambda_heat),
        "origin_node": src,
        "dest_node": dst,
        "snap_distance_origin_m": float(d_src),
        "snap_distance_dest_m": float(d_dst),
        "departure_utc": t0.isoformat(),
        "arrival_utc": arrival.isoformat(),
        "distance_m": dist,
        "distance_km": dist / 1000.0,
        "travel_minutes": float(best_final[5]),
        "exposure_rhes_minutes": exposure,
        "normalised_exposure": exposure / 100.0,
        "mean_rhes": float(rhes_vals.mean()) if len(rhes_vals) else float("nan"),
        "max_rhes": float(max(p[5] for p in steps)) if steps else float("nan"),
        "objective": float(best_final[5] + lambda_heat * exposure / 100.0),
        "n_edges": len(steps),
        "edge_ids": edge_ids,
        "edge_index": edge_index,
        "edge_rhes": rhes_vals.tolist(),
        "edge_minutes": times.tolist(),
        "edge_length_m": edge_len.tolist(),
    }


def route_many(graph: RoadGraph, heat: HeatLookup, origin: int, dests: list[int],
               departure, lambda_heat: float = 0.0, cfg: dict | None = None) -> dict[int, dict]:
    """Single-source multi-target exact time-dependent A* search.

    Expands from `origin` once to settle all reachable integer node IDs in
    `dests` at `departure`, avoiding O(|dests|) redundant graph traversals when
    building pairwise matrices at a shared departure instant.
    """
    cfg = cfg or CFG
    rc = cfg["routing"]
    speed = float(rc["walking_speed_ms"])
    if not np.isfinite(lambda_heat) or lambda_heat < 0:
        raise ValueError(f"lambda_heat must be finite and >= 0, got {lambda_heat!r}")

    src = int(origin)
    t0 = pd.Timestamp(departure)
    if t0.tzinfo is None:
        t0 = t0.tz_localize("UTC")
    tz = t0.tzinfo
    comp = graph.component_labels()
    src_comp = comp[src]

    out: dict[int, dict] = {}
    remaining: set[int] = set()
    for raw_d in dests:
        d = int(raw_d)
        if d == src:
            out[d] = {
                "found": True, "lambda_heat": float(lambda_heat),
                "origin_node": src, "dest_node": d,
                "snap_distance_origin_m": 0.0, "snap_distance_dest_m": 0.0,
                "departure_utc": t0.isoformat(), "arrival_utc": t0.isoformat(),
                "distance_m": 0.0, "distance_km": 0.0, "travel_minutes": 0.0,
                "exposure_rhes_minutes": 0.0, "normalised_exposure": 0.0,
                "mean_rhes": float("nan"), "max_rhes": float("nan"),
                "objective": 0.0, "n_edges": 0, "edge_ids": [], "edge_index": [],
                "edge_rhes": [], "edge_minutes": [], "edge_length_m": [],
            }
        elif comp[d] != src_comp:
            out[d] = {
                "found": False, "reason": "different_connected_components",
                "origin": [src, 0.0], "dest": [d, 0.0],
                "departure_utc": str(t0), "lambda_heat": float(lambda_heat),
            }
        else:
            remaining.add(d)

    if not remaining:
        return out

    node_x = graph._node_x
    node_y = graph._node_y
    fast_adj = graph._fast_adj
    inv_speed_min = 1.0 / (max(speed, 1e-6) * 60.0)
    hypot = math.hypot
    isfinite = math.isfinite
    heappop = heapq.heappop
    heappush = heapq.heappush

    # Admissible multi-target lower bound: minimum straight-line walking time to
    # any not-yet-settled target. Shrinking `rem_xy` as targets settle only
    # increases future h-values, while labels already on the heap retain a lower
    # bound <= true remaining cost to every still-unsettled target.
    lm_rows = graph.ensure_landmarks()
    rem_targets: dict[int, tuple[float, float, tuple[tuple[list[float], float], ...]]] = {
        d: (
            node_x[d],
            node_y[d],
            tuple((row, row[d]) for row in lm_rows if isfinite(row[d])),
        )
        for d in remaining
    }
    h_mult, h_horizon_min = _admissible_horizon_bound(graph, heat, t0.value, float(lambda_heat))

    def _h_cost(node: int, elapsed_min: float) -> float:
        nx, ny = node_x[node], node_y[node]
        min_m = float("inf")
        for dx, dy, d_lms in rem_targets.values():
            best_d_m = hypot(nx - dx, ny - dy)
            for row, d_dst in d_lms:
                du = row[node]
                if isfinite(du):
                    diff = abs(d_dst - du) - 1e-6
                    if diff > best_d_m:
                        best_d_m = diff
            if best_d_m < min_m:
                min_m = best_d_m
        ht = min_m * inv_speed_min
        if h_mult <= 1.0:
            return ht
        rem_hor = h_horizon_min - elapsed_min
        if rem_hor <= 0.0:
            return ht
        if ht <= rem_hor:
            return ht * h_mult
        return rem_hor * h_mult + (ht - rem_hor)

    counter = 0
    all_labels: list[list | None] = []

    def _new_label(node, arrival, cost, exposure, time_min, parent, edge):
        nonlocal counter
        counter += 1
        return [counter, node, arrival, cost, exposure, time_min, parent, edge, True]

    start = _new_label(src, t0.value, 0.0, 0.0, 0.0, 0, None)
    all_labels.append(start)
    labels: dict[int, list[list]] = {src: [start]}
    pq = [(_h_cost(src, 0.0), 0.0, start[0], src, start)]
    settled: dict[int, list] = {}
    field_cache: dict[int, dict[str, float]] = {}

    while pq and remaining:
        f_popped, cost, _, node, lab = heappop(pq)
        if not lab[8]:
            continue
        if node not in remaining:
            f_now = cost + _h_cost(node, lab[5])
            if f_now > f_popped + 1e-4:
                heappush(pq, (f_now, cost, lab[0], node, lab))
                continue
        if node in remaining:
            settled[node] = lab
            remaining.remove(node)
            rem_targets.pop(node, None)
            if not remaining:
                break
        arrival = lab[2]
        b = arrival // BUCKET_NS
        field = field_cache.get(b)
        if field is None:
            field = heat.rhes_map(pd.Timestamp(arrival, tz="UTC"))
            field_cache[b] = field
        boundary = (b + 1) * BUCKET_NS
        parent_seq = lab[0]
        base_expo = lab[4]
        base_tm = lab[5]
        for nxt, length_m, road_id, ei in fast_adj[node]:
            tm = length_m * inv_speed_min
            arr_next = arrival + int(tm * 60.0 * 1e9)
            r = field.get(road_id, np.nan)
            r_eff = float(r) if isfinite(r) else 0.0
            r_peak = r_eff
            expo = r_eff * tm
            if arr_next > boundary:
                first_minutes = (boundary - arrival) / 60e9
                expo = r_eff * first_minutes
                rem_tm = tm - first_minutes
                cursor = boundary
                while rem_tm > 0:
                    next_bucket = cursor // BUCKET_NS
                    next_field = field_cache.get(next_bucket)
                    if next_field is None:
                        next_field = heat.rhes_map(pd.Timestamp(cursor, tz="UTC"))
                        field_cache[next_bucket] = next_field
                    value = next_field.get(road_id, np.nan)
                    score = float(value) if isfinite(value) else 0.0
                    minutes = min(rem_tm, BUCKET_NS / 60e9)
                    expo += score * minutes
                    if score > r_peak:
                        r_peak = score
                    rem_tm -= minutes
                    cursor += BUCKET_NS
                r_eff = expo / tm
            step = tm + lambda_heat * (expo * 0.01)
            new_cost = cost + step
            bucket = labels.get(nxt)
            if bucket is None:
                cand = _new_label(nxt, arr_next, new_cost, base_expo + expo,
                                  base_tm + tm, parent_seq,
                                  (road_id, tm, r_eff, ei, length_m, r_peak))
                labels[nxt] = [cand]
                all_labels.append(cand)
                heappush(pq, (new_cost + _h_cost(nxt, base_tm + tm), new_cost, cand[0], nxt, cand))
                continue
            dominated = False
            for l in bucket:
                if l[2] <= arr_next and l[3] <= new_cost:
                    dominated = True
                    break
            if dominated:
                counter += 1
                all_labels.append(None)
                continue
            kept = []
            for l in bucket:
                if arr_next <= l[2] and new_cost <= l[3]:
                    l[8] = False
                else:
                    kept.append(l)
            cand = _new_label(nxt, arr_next, new_cost, base_expo + expo,
                              base_tm + tm, parent_seq,
                              (road_id, tm, r_eff, ei, length_m, r_peak))
            kept.append(cand)
            if len(kept) > MAX_LABELS_PER_NODE:
                kept.sort(key=lambda l: l[3])
                for evicted in kept[MAX_LABELS_PER_NODE:]:
                    evicted[8] = False
                del kept[MAX_LABELS_PER_NODE:]
            labels[nxt] = kept
            if not cand[8]:
                all_labels.append(None)
                continue
            all_labels.append(cand)
            heappush(pq, (new_cost + _h_cost(nxt, base_tm + tm), new_cost, cand[0], nxt, cand))

    for d in dests:
        di = int(d)
        if di in out:
            continue
        best_final = settled.get(di)
        if best_final is None:
            out[di] = {
                "found": False, "origin_node": src, "dest_node": di,
                "message": "no path between the snapped nodes (graph may be disconnected)",
            }
            continue
        steps = []
        lab = best_final
        while lab[7] is not None:
            steps.append(lab[7])
            lab = all_labels[lab[6] - 1]
        steps.reverse()
        edge_ids = [p[0] for p in steps]
        edge_index = [p[3] for p in steps]
        edge_len = np.array([p[4] for p in steps])
        times = np.array([p[1] for p in steps])
        rhes_vals = np.array([p[2] for p in steps])
        exposure = float(best_final[4])
        dist = float(edge_len.sum())
        arr_ts = pd.Timestamp(int(best_final[2]), tz="UTC").tz_convert(tz)
        out[di] = {
            "found": True,
            "lambda_heat": float(lambda_heat),
            "origin_node": src,
            "dest_node": di,
            "snap_distance_origin_m": 0.0,
            "snap_distance_dest_m": 0.0,
            "departure_utc": t0.isoformat(),
            "arrival_utc": arr_ts.isoformat(),
            "distance_m": dist,
            "distance_km": dist / 1000.0,
            "travel_minutes": float(best_final[5]),
            "exposure_rhes_minutes": exposure,
            "normalised_exposure": exposure / 100.0,
            "mean_rhes": float(rhes_vals.mean()) if len(rhes_vals) else float("nan"),
            "max_rhes": float(max(p[5] for p in steps)) if steps else float("nan"),
            "objective": float(best_final[5] + lambda_heat * exposure / 100.0),
            "n_edges": len(steps),
            "edge_ids": edge_ids,
            "edge_index": edge_index,
            "edge_rhes": rhes_vals.tolist(),
            "edge_minutes": times.tolist(),
            "edge_length_m": edge_len.tolist(),
        }
    return out



def pareto_routes(graph: RoadGraph, heat: HeatLookup, origin, dest, departure,
                  lambdas=None, cfg: dict | None = None) -> list[dict]:
    """One route per lambda_heat; duplicates (same edge sequence) are dropped."""
    cfg = cfg or CFG
    lambdas = lambdas if lambdas is not None else cfg["routing"]["lambda_heat_values"]
    out, seen = [], set()
    for lam in lambdas:
        r = route(graph, heat, origin, dest, departure, lambda_heat=lam, cfg=cfg)
        if not r.get("found"):
            continue
        sig = tuple(r["edge_ids"])
        if sig in seen:
            r["duplicate_of_lower_lambda"] = True
            continue
        seen.add(sig)
        out.append(r)
    # Pareto front over (travel_minutes, exposure)
    front = []
    for r in sorted(out, key=lambda r: (r["travel_minutes"], r["exposure_rhes_minutes"])):
        if not front or r["exposure_rhes_minutes"] < front[-1]["exposure_rhes_minutes"] - 1e-9:
            front.append(r)
    for r in out:
        r["on_pareto_front"] = any(r is f for f in front)
    return out


if __name__ == "__main__":
    import time
    from .heat_engine import HeatEngine

    t0 = time.time()
    g = RoadGraph()
    print("graph:", g.stats(), f"({time.time()-t0:.1f}s)")
    print("components:", g.components())
    eng = HeatEngine()
    heat = HeatLookup(eng)
    # two points inside the study area
    o, d = (120.32, 30.31), (120.40, 30.33)
    for lam in (0.0, 1.0, 5.0):
        r = route(g, heat, o, d, "2026-07-20T04:00:00", lambda_heat=lam)
        if r["found"]:
            print(f"  lambda={lam}: dist={r['distance_km']:.2f} km time={r['travel_minutes']:.1f} min "
                  f"exposure={r['exposure_rhes_minutes']:.0f} meanRHES={r['mean_rhes']:.1f} "
                  f"maxRHES={r['max_rhes']:.1f}")
        else:
            print(f"  lambda={lam}: {r['message']}")
