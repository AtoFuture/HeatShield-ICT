"""City display index projected only from public road geometry/connectors.

This module never imports the mixed Stage12.7 feature, height or model stores.
Connector identity is retained for provenance; it does not establish access,
directionality, walking permission, or a validated city routing network.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import sqlite3


SOURCE_COLUMNS = ("road_id", "road_class", "road_name", "connectors_json", "geometry")


def build_index(source: Path, target: Path) -> dict:
    import pyarrow.parquet as pq
    import shapely

    target = Path(target)
    if target.exists():
        raise ValueError("public city index target must be new")
    target.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    connectors = set()
    with sqlite3.connect(target) as con:
        con.executescript("""
            CREATE TABLE roads(pk INTEGER PRIMARY KEY,source_id TEXT UNIQUE,
                class TEXT,name TEXT,geometry BLOB,connectors TEXT);
            CREATE VIRTUAL TABLE road_index USING rtree(pk,minx,maxx,miny,maxy);
            CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE connector_memberships(road_pk INTEGER,connector_id TEXT,
                source_fraction REAL,PRIMARY KEY(road_pk,connector_id,source_fraction));
            CREATE INDEX connector_lookup ON connector_memberships(connector_id);
        """)
        # Projection happens in the reader. Unknown upstream columns, including
        # thermal attributes in a future input, cannot enter the new database.
        for batch in pq.ParquetFile(source).iter_batches(batch_size=4096, columns=list(SOURCE_COLUMNS)):
            for row in batch.to_pylist():
                geometry = shapely.from_wkb(row["geometry"])
                if geometry.is_empty or geometry.geom_type not in {"LineString", "MultiLineString"}:
                    raise ValueError("public city source must contain line geometry")
                west, south, east, north = geometry.bounds
                if not all(math.isfinite(v) for v in geometry.bounds):
                    raise ValueError("nonfinite public city geometry")
                raw_connectors = row["connectors_json"] or "[]"
                parsed = json.loads(raw_connectors)
                clean_connectors = []
                for item in parsed:
                    connector_id, position = str(item["connector_id"]), float(item["at"])
                    if not math.isfinite(position) or not 0 <= position <= 1:
                        raise ValueError("invalid public connector fraction")
                    clean_connectors.append({"connector_id": connector_id, "at": position})
                    connectors.add(connector_id)
                pk = con.execute(
                    "INSERT INTO roads(source_id,class,name,geometry,connectors) VALUES (?,?,?,?,?)",
                    (row["road_id"], row["road_class"], row["road_name"], row["geometry"],
                     json.dumps(clean_connectors, separators=(",", ":"))),
                ).lastrowid
                con.execute("INSERT INTO road_index VALUES (?,?,?,?,?)", (pk, west, east, south, north))
                con.executemany("INSERT OR IGNORE INTO connector_memberships VALUES (?,?,?)",
                    [(pk, item["connector_id"], item["at"]) for item in clean_connectors])
                count += 1
        metadata = {"schema": "heatshield.public-city-geometry.v1", "source_roads": count,
                    "connector_ids": len(connectors), "no_thermal_columns": True,
                    "routing_permission_verified": False, "source_release": "Overture 2026-08-19.0",
                    "connector_fraction_alignment_after_clipping": "NOT_VERIFIED",
                    "city_routing_graph_built": False}
        for key, value in metadata.items():
            con.execute("INSERT INTO metadata VALUES (?,?)", (key, json.dumps(value)))
        con.commit()
        if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("public city index integrity failed")
    return metadata


def database_path() -> Path:
    from .common import paths
    return paths()["data_processed"] / "public_city/city_geometry.sqlite"


def bounds(value: str) -> tuple:
    from fastapi import HTTPException
    try:
        west, south, east, north = map(float, value.split(","))
        if (not all(math.isfinite(v) for v in (west, south, east, north))
                or not -180 <= west < east <= 180 or not -85 <= south < north <= 85
                or east - west > 6 or north - south > 6):
            raise ValueError()
        return west, south, east, north
    except (ValueError, TypeError):
        raise HTTPException(422, "Finite ordered bbox required; maximum span 6 degrees") from None


def viewport(bbox: tuple, zoom: float, limit: int, cursor: int, *, database: Path | None = None) -> dict:
    import shapely
    from shapely.geometry import mapping
    west, south, east, north = bbox
    database = Path(database or database_path())
    classes = (("motorway",) if zoom < 9 else ("motorway", "trunk") if zoom < 10
               else ("motorway", "trunk", "primary", "secondary", "tertiary") if zoom < 14 else None)
    condition = "i.maxx>=? AND i.minx<=? AND i.maxy>=? AND i.miny<=? AND r.pk>?"
    parameters = [west, east, south, north, cursor]
    if classes:
        condition += " AND r.class IN (" + ",".join("?" for _ in classes) + ")"
        parameters.extend(classes)
    with sqlite3.connect("file:" + database.as_posix() + "?mode=ro", uri=True) as con:
        rows = con.execute("SELECT r.pk,r.source_id,r.class,r.name,r.geometry FROM road_index i "
                           "JOIN roads r ON r.pk=i.pk WHERE " + condition + " ORDER BY r.pk LIMIT ?",
                           parameters + [int(limit) + 1]).fetchall()
        metadata = {key: json.loads(value) for key, value in con.execute("SELECT key,value FROM metadata")}
    more = len(rows) > limit
    rows = rows[:limit]
    window = shapely.box(*bbox)
    tolerance = 0 if zoom >= 16 else .000015 if zoom >= 13 else .0001 if zoom >= 10 else .0005
    features = []
    for pk, source_id, road_class, name, raw in rows:
        geometry = shapely.from_wkb(raw)
        if not geometry.intersects(window):
            continue
        geometry = geometry.intersection(window).simplify(tolerance, preserve_topology=True)
        features.append({"type": "Feature", "geometry": mapping(geometry), "properties": {
            "source_id": source_id, "road_id": source_id, "class": road_class,
            "road_name": name, "district": None, "status": "UNSCORED_SOURCE_GEOMETRY", "rhes": None}})
    return {"type": "FeatureCollection", "features": features, "meta": {
        **metadata, "bbox": bbox, "zoom_level": zoom, "returned": len(features),
        "next_cursor": rows[-1][0] if rows and more else None, "has_more": more,
        "lod_classes": classes, "source_total": metadata["source_roads"],
        "not_routing_permission": True, "score_time": None,
        "status": "GEOMETRY_ONLY_NOT_LOW_EXPOSURE", "profile": "public_baseline_v1"}}


def roads(bbox: str, zoom: float, limit: int, cursor: int):
    from fastapi.responses import JSONResponse
    return JSONResponse(viewport(bounds(bbox), math.floor(zoom), limit, cursor),
                        headers={"Cache-Control": "private,max-age=30"})


def features(bbox: str, limit: int, cursor: int) -> dict:
    payload = viewport(bounds(bbox), 16, limit, cursor)
    for feature in payload["features"]:
        feature["properties"].update({"status": "MISSING_INPUT", "complete_inputs": 0,
            "analysis_id": "public-geometry:" + feature["properties"]["source_id"],
            "missing_fields": [], "missing_reasons": ["No citywide LST modifier is used in this public baseline."],
            "model_validated": False})
    payload["meta"].update({"scored_rhes_count": 0, "validated_rhes_count": 0,
        "status_counts": {"MISSING_INPUT": len(payload["features"])},
        "indexed_segments": 0, "indexed_blocks": 0, "production_complete": False,
        "profile_status": "PUBLIC_BASELINE_NO_CITYWIDE_LST"})
    return payload


def status() -> dict:
    with sqlite3.connect("file:" + database_path().as_posix() + "?mode=ro", uri=True) as con:
        metadata = {key: json.loads(value) for key, value in con.execute("SELECT key,value FROM metadata")}
    from .release_profile import profile_contract
    return {**metadata, **profile_contract(), "status": "PUBLIC_CITYWIDE_GEOMETRY_ONLY",
            "analysis_segments": 0, "complete_required_inputs": 0,
            "missing_required_inputs": metadata["source_roads"],
            "required_input_schema": "NO_CITYWIDE_LST_MODEL",
            "blocks": 0, "validated_citywide_rhes": 0, "read_only_index": True,
            "active_formal_roadgraph_changed": False}


def municipal_outline() -> dict:
    import shapely
    from shapely.geometry import shape, mapping
    from .common import paths
    path = paths()["data_processed"] / "public_city/hangzhou_admin_boundary.geojson"
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {"type": "FeatureCollection", "features": [
        {"type": "Feature", "geometry": mapping(shape(feature["geometry"]).boundary.simplify(.0005)),
         "properties": {"display_only_simplified": True}}
        for feature in raw["features"]]}
