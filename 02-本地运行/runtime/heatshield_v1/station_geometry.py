"""Explicit coordinate handling for provider station observations.

AMap returns GCJ-02 longitude/latitude while the routing API accepts WGS84
longitude/latitude and the graph measures distance in EPSG:32651.  This module
keeps that boundary explicit; conversion alone never upgrades a station's
verification or service status.
"""

from __future__ import annotations

import math


PI = math.pi
AXIS = 6378245.0
EE = 0.00669342162296594323


def _out_of_china(lon: float, lat: float) -> bool:
    return not (73.66 < lon < 135.05 and 3.86 < lat < 53.55)


def _transform_lat(x: float, y: float) -> float:
    value = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y
    value += 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    value += (20.0 * math.sin(6.0 * x * PI) + 20.0 * math.sin(2.0 * x * PI)) * 2.0 / 3.0
    value += (20.0 * math.sin(y * PI) + 40.0 * math.sin(y / 3.0 * PI)) * 2.0 / 3.0
    value += (160.0 * math.sin(y / 12.0 * PI) + 320.0 * math.sin(y * PI / 30.0)) * 2.0 / 3.0
    return value


def _transform_lon(x: float, y: float) -> float:
    value = 300.0 + x + 2.0 * y + 0.1 * x * x
    value += 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    value += (20.0 * math.sin(6.0 * x * PI) + 20.0 * math.sin(2.0 * x * PI)) * 2.0 / 3.0
    value += (20.0 * math.sin(x * PI) + 40.0 * math.sin(x / 3.0 * PI)) * 2.0 / 3.0
    value += (150.0 * math.sin(x / 12.0 * PI) + 300.0 * math.sin(x / 30.0 * PI)) * 2.0 / 3.0
    return value


def validate_lon_lat(lon: float, lat: float) -> tuple[float, float]:
    """Validate the API's ``(lon, lat)`` order without swapping values."""
    lon, lat = float(lon), float(lat)
    if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
        raise ValueError("invalid longitude/latitude range")
    return lon, lat


def gcj02_to_wgs84(lon: float, lat: float) -> tuple[float, float]:
    """Convert one GCJ-02 observation to WGS84 lon/lat.

    The result is a routing coordinate, not evidence that the named place or
    any facility capability exists.  Provider/source verification stays with
    the station record.
    """
    lon, lat = validate_lon_lat(lon, lat)
    if _out_of_china(lon, lat):
        return lon, lat
    dlat = _transform_lat(lon - 105.0, lat - 35.0)
    dlon = _transform_lon(lon - 105.0, lat - 35.0)
    rad_lat = lat / 180.0 * PI
    magic = 1.0 - EE * math.sin(rad_lat) ** 2
    sqrt_magic = math.sqrt(magic)
    dlat = dlat * 180.0 / ((AXIS * (1.0 - EE)) / (magic * sqrt_magic) * PI)
    dlon = dlon * 180.0 / (AXIS / sqrt_magic * math.cos(rad_lat) * PI)
    return 2.0 * lon - (lon + dlon), 2.0 * lat - (lat + dlat)


def normalize_provider_coordinate(lon: float, lat: float, crs: str) -> dict:
    """Return explicit provider/routing coordinates for supported CRSs."""
    lon, lat = validate_lon_lat(lon, lat)
    label = str(crs or "UNKNOWN").upper()
    if label == "GCJ-02":
        routing_lon, routing_lat = gcj02_to_wgs84(lon, lat)
    elif label in {"WGS84", "WGS-84", "EPSG:4326"}:
        routing_lon, routing_lat = lon, lat
    else:
        raise ValueError(f"unsupported station coordinate CRS {crs!r}")
    return {
        "provider_lon": lon,
        "provider_lat": lat,
        "provider_crs": crs,
        "routing_lon": routing_lon,
        "routing_lat": routing_lat,
        "routing_crs": "EPSG:4326",
    }
