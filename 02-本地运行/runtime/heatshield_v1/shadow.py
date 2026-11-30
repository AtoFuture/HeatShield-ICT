"""Dynamic building shadow proxy and tree shade potential.

THIS IS A GEOMETRIC PROXY, NOT OBSERVED SHADE.
Buildings are extruded to their CNBH-derived height and swept along the solar
vector; the swept footprint is approximated by the convex hull of the footprint
and its translated copy. It ignores: facade reflections, multi-bounce radiation,
vegetation occlusion of buildings, terrain, and any building whose height is
missing (10.7% of footprints — those cast no shadow here, which biases the proxy
toward *less* shade). It is a screening-level indicator and is labelled as such
in the API, the UI and the reports.

`tree_shade_potential` is an even weaker proxy: ESA WorldCover gives a 2-D tree
cover *area fraction*, not canopy height, not canopy geometry and not shade.

Performance
-----------
18 622 segments x 648 hours of full polygon intersection is not computable in a
request. Instead the study area is rasterised once at 2 m, each road's buffer is
baked into an integer raster of road indices, and a time bucket then only needs
a single rasterisation of the shadow polygons plus two `bincount`s. Per-bucket
results are cached on disk; the road-index raster is cached once.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import shapely
from shapely import affinity
from shapely.geometry import box as shp_box
from shapely.ops import unary_union

from .common import CFG, paths
from .solar import shadow_vector, solar_position

RES_M = 2.0
PAD_M = 400.0  # shadow polygons may fall outside the road bbox


class ShadowEngine:
    def __init__(self, cfg: dict | None = None, resolution_m: float = RES_M):
        self.cfg = cfg or CFG
        self.res = float(resolution_m)
        self._prepare_buildings()
        self._prepare_roads()
        self._mask_cache: dict[str, np.ndarray] = {}

    # ------------------------------------------------------------------ setup
    def _prepare_buildings(self):
        import geopandas as gpd

        p = paths()
        b = gpd.read_file(p["buildings_parquet"].parent / "buildings_clip.geojson")
        if b.crs is None or b.crs.to_epsg() != 32651:
            b = b.to_crs(32651)
        h = pd.read_parquet(p["buildings_parquet"])
        hh = h.set_index("building_id")
        b["height_m"] = b["id"].map(hh["estimated_height_m"])
        # Fall back to the CNBH mean only where the footprint median is absent.
        b["height_m"] = b["height_m"].fillna(b["id"].map(hh["cnbh_mean_height"]))
        b["has_height"] = b["height_m"].notna() & (b["height_m"] > 0)
        self.buildings_all = b[["id", "geometry", "height_m", "has_height"]].copy()
        self.buildings = self.buildings_all[self.buildings_all.has_height].reset_index(drop=True)
        self.n_buildings = len(self.buildings)
        self.n_missing_height = int((~self.buildings_all.has_height).sum())

        minx, miny, maxx, maxy = self.buildings_all.total_bounds
        self.transform = _transform(minx - PAD_M, maxy + PAD_M, self.res)
        self.width = int(np.ceil((maxx + PAD_M - (minx - PAD_M)) / self.res))
        self.height = int(np.ceil((maxy + PAD_M - (miny - PAD_M)) / self.res))

    def _prepare_roads(self):
        import geopandas as gpd

        p = paths()
        r = gpd.read_file(p["roads_geojson"])
        if r.crs is None or r.crs.to_epsg() != 32651:
            r = r.to_crs(32651)
        self.roads = r[["road_id", "geometry"]].reset_index(drop=True)
        self.road_ids = self.roads.road_id.to_numpy()
        self._road_index = {rid: i + 1 for i, rid in enumerate(self.road_ids)}
        buf = float(self.cfg["shade"]["road_buffer_m"])
        self.road_buffers = self.roads.geometry.buffer(buf)
        self._road_raster = None

    # --------------------------------------------------------------- rasters
    def road_raster(self) -> np.ndarray:
        """int32 raster of road indices (0 = background). Built once, cached."""
        if self._road_raster is not None:
            return self._road_raster
        cache = paths()["cache_dir"] / f"road_raster_{self.res:g}m.npz"
        if cache.exists():
            z = np.load(cache)
            if z["arr"].shape == (self.height, self.width):
                self._road_raster = z["arr"]
                return self._road_raster
        import rasterio.features as rfeat

        shapes = ((geom, i + 1) for i, geom in enumerate(self.road_buffers))
        arr = rfeat.rasterize(
            shapes, out_shape=(self.height, self.width), transform=self.transform,
            fill=0, dtype="int32", all_touched=False,
        )
        cache.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(cache, arr=arr)
        self._road_raster = arr
        return arr

    def shadow_mask(self, timestamp) -> np.ndarray:
        """Boolean raster of the building shadow proxy for one time bucket.

        The sun is read at the **bucket start**, not at `timestamp`. It used to
        be read at `timestamp` while the result was cached — in memory here and
        on disk in `building_shadow_fraction` — under the *bucket* key, so the
        first timestamp asked for in a bucket silently defined the shadow for
        the whole bucket and every later one was served its sun angle. Third
        instance of that mistake in this codebase (`Solver._route_cache` and
        `HeatEngine.road_heat` were the others); snapping at the point where the
        sun is actually read is what makes the bucket key a true statement.
        """
        minutes = int(self.cfg["shade"]["cache_bucket_minutes"])
        key = bucket_key(timestamp, minutes)
        if key in self._mask_cache:
            return self._mask_cache[key]

        import rasterio.features as rfeat

        ts = pd.Timestamp(timestamp)
        step = minutes * 60 * 1_000_000_000
        ts = pd.Timestamp(ts.value - ts.value % step)
        pos = solar_position([ts]).iloc[0]
        if not bool(pos.is_daylight):
            mask = np.zeros((self.height, self.width), dtype=np.uint8)
        else:
            az, el = float(pos.solar_azimuth), float(pos.solar_elevation)
            geoms = self._swept_footprints(az, el)
            mask = rfeat.rasterize(
                ((g, 1) for g in geoms if g is not None and not g.is_empty),
                out_shape=(self.height, self.width), transform=self.transform,
                fill=0, dtype="uint8", all_touched=True,
            )
        self._mask_cache[key] = mask
        if len(self._mask_cache) > 8:  # bound memory
            self._mask_cache.pop(next(iter(self._mask_cache)))
        return mask

    def _swept_footprints(self, azimuth: float, elevation: float) -> list:
        """Convex hull of each footprint and its translated copy."""
        geoms = self.buildings.geometry.to_numpy()
        hts = self.buildings.height_m.to_numpy(dtype=float)
        out = []
        for g, h in zip(geoms, hts):
            dx, dy = shadow_vector(azimuth, elevation, h)
            if dx == 0.0 and dy == 0.0:
                out.append(g)
                continue
            gt = affinity.translate(g, xoff=dx, yoff=dy)
            out.append(shapely.convex_hull(unary_union([g, gt])))
        return out

    # ------------------------------------------------------------ per-road API
    def building_shadow_fraction(self, timestamp, road_ids=None) -> pd.Series:
        """Fraction of each road's 3 m buffer covered by the shadow proxy, 0-1."""
        cache = paths()["cache_dir"] / "shadows"
        cache.mkdir(parents=True, exist_ok=True)
        key = bucket_key(timestamp, self.cfg["shade"]["cache_bucket_minutes"])
        cpath = cache / f"{key}.parquet"
        if cpath.exists():
            s = pd.read_parquet(cpath)["building_shadow_fraction"]
            s.index = pd.read_parquet(cpath).index
            full = s
        else:
            rr = self.road_raster()
            mask = self.shadow_mask(timestamp)
            n = rr.max() + 1
            counts = np.bincount(rr.ravel(), minlength=n).astype(float)
            shadowed = np.bincount(rr.ravel(), weights=mask.ravel().astype(float), minlength=n)
            with np.errstate(invalid="ignore", divide="ignore"):
                frac = np.where(counts > 0, shadowed / np.maximum(counts, 1), np.nan)
            full = pd.Series(frac[1:], index=self.road_ids, name="building_shadow_fraction")
            pd.DataFrame(full).to_parquet(cpath)
        if road_ids is None:
            return full
        return full.reindex(pd.Index(road_ids))


def bucket_key(timestamp, minutes: int = 15) -> str:
    """Floor a timestamp to an N-minute bucket, as a sortable string.

    Done with integer nanosecond arithmetic rather than `Timestamp.floor()`:
    floor re-parses the frequency string on every call, and the router asks for
    this once per edge relaxation (measured: 62 780 calls, ~2.8 s, for one 5.6 km
    route — more than the search itself). Same result, ~3x cheaper per call, and
    the router no longer calls it per edge at all.
    """
    ts = pd.Timestamp(timestamp)
    if ts.tzinfo is not None:
        ts = ts.tz_convert("UTC").tz_localize(None)
    step = int(minutes) * 60 * 1_000_000_000
    ns = ts.value
    return pd.Timestamp(ns - ns % step).strftime("%Y%m%d_%H%M")


def _transform(west: float, north: float, res: float):
    from rasterio.transform import from_origin
    return from_origin(west, north, res, res)


def tree_shade_potential(static: pd.DataFrame, solar_elevation_deg=None) -> pd.Series:
    """`tree_cover_ratio_20m` as a static shade *potential*.

    Optionally modulated by sin(solar elevation), which is a crude stand-in for
    "low sun casts longer tree shadows". It is a proxy either way: WorldCover
    tree cover is a 2-D area fraction, not canopy geometry.
    """
    base = static.set_index("road_id")["tree_cover_ratio_20m"].astype(float)
    scale = float(CFG["shade"]["tree_shade_scale"])
    if solar_elevation_deg is None:
        return (base * scale).clip(0, 1)
    f = float(np.clip(np.sin(np.radians(max(solar_elevation_deg, 0.0))), 0.0, 1.0))
    return (base * scale * f).clip(0, 1)


if __name__ == "__main__":
    import time

    t0 = time.time()
    eng = ShadowEngine()
    print(f"buildings: {eng.n_buildings} with height, {eng.n_missing_height} without; "
          f"raster {eng.height}x{eng.width} @ {eng.res} m")
    rr = eng.road_raster()
    print(f"road raster built: {time.time()-t0:.1f}s, covered pixels {int((rr>0).sum())}")
    for ts in ["2026-07-20T04:00:00", "2026-07-20T12:00:00"]:
        t1 = time.time()
        s = eng.building_shadow_fraction(ts)
        print(f"{ts} UTC: shadow frac mean={s.mean():.4f} "
              f"p95={s.quantile(0.95):.3f} max={s.max():.3f} ({time.time()-t1:.1f}s)")
