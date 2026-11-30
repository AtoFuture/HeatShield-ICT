"""Solar geometry.

Input timestamps are UTC (the v0 weather table stores UTC; verified empirically:
mean solar radiation peaks at 04 UTC = local noon at UTC+8). Everything the user
sees is converted to Asia/Shanghai at the presentation layer only.

Azimuth convention here follows pvlib: degrees clockwise from north, i.e. the
direction the sun is TOWARD. A shadow therefore extends toward azimuth + 180.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from .common import CFG

STUDY_CENTROID_LAT = 30.31
STUDY_CENTROID_LON = 120.35


def _to_utc_index(timestamps) -> pd.DatetimeIndex:
    idx = pd.DatetimeIndex(pd.to_datetime(timestamps))
    if idx.tz is None:
        idx = idx.tz_localize("UTC")
    else:
        idx = idx.tz_convert("UTC")
    return idx


def solar_position(timestamps, lat: float = STUDY_CENTROID_LAT,
                   lon: float = STUDY_CENTROID_LON) -> pd.DataFrame:
    """Return a frame with `solar_azimuth` and `solar_elevation` (degrees).

    A single position is used for the whole study area: it spans 11.8 x 11.4 km,
    so the solar vector differs by well under 0.1 degree across it — far below
    the error of the shadow proxy itself.
    """
    import pvlib

    idx = _to_utc_index(timestamps)
    pos = pvlib.solarposition.get_solarposition(idx, lat, lon)
    out = pd.DataFrame({
        "solar_azimuth": pos["azimuth"].to_numpy(),
        "solar_elevation": pos["apparent_elevation"].to_numpy(),
    })
    out["solar_elevation"] = out["solar_elevation"].clip(lower=-90.0, upper=90.0)
    out["is_daylight"] = out.solar_elevation > CFG["shade"]["min_solar_elevation_deg"]
    return out


def local_time(ts) -> pd.Timestamp:
    """UTC -> Asia/Shanghai. Presentation layer only; never used in physics."""
    idx = _to_utc_index([ts])[0]
    return idx.tz_convert(CFG["project"]["local_timezone"])


def shadow_vector(azimuth_deg: float, elevation_deg: float, height_m: float,
                  min_elevation_deg: float | None = None):
    """Horizontal shadow offset (dx east, dy north) for a building of `height_m`.

    Returns (0, 0) when the sun is too low for the proxy to be meaningful.
    """
    floor = CFG["shade"]["min_solar_elevation_deg"] if min_elevation_deg is None else min_elevation_deg
    if not np.isfinite(azimuth_deg) or not np.isfinite(elevation_deg):
        return 0.0, 0.0
    if elevation_deg <= floor or height_m is None or not np.isfinite(height_m) or height_m <= 0:
        return 0.0, 0.0
    length = float(height_m) / np.tan(np.radians(elevation_deg))
    a = np.radians(azimuth_deg)
    # Sun lies toward (sin a, cos a); the shadow falls the opposite way.
    return -length * float(np.sin(a)), -length * float(np.cos(a))
