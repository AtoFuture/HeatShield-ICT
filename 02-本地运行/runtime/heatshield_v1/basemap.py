"""On-demand basemap proxy: bounded I/O, request coalescing and durable HTTP cache."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from fastapi import HTTPException
from fastapi.responses import Response

SOURCES = (
    ("arcgis_canvas", "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}"),
    ("arcgis", "https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}"),
    ("osm", "https://tile.openstreetmap.org/{z}/{x}/{y}.png"),
)

# ArcGIS returns a 2521-byte HTTP-200 JPEG reading "Map data not yet available"
# beyond a layer's regional zoom ceiling. Reject it so valid sources or overzoom win.
_ARCGIS_PLACEHOLDER_SHA256 = {
    "9eafd300d613ef637f9df7fa70055210daab9ca9f1c2e28d573da7bd11b8609e",
}


class BasemapTiles:
    def __init__(self, directory: Path, validate):
        directory.mkdir(parents=True, exist_ok=True)
        self.db = directory / "basemap.sqlite"
        self.validate = validate
        self.pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="basemap")
        self.pending = {}
        self.lock = threading.Lock()
        self.backoff = {}
        with self.connect() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE IF NOT EXISTS tiles (key TEXT PRIMARY KEY, expires REAL, body BLOB, media TEXT, provider TEXT, validators TEXT)")

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.db, timeout=3)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def freshness(headers):
        cache_control = headers.get("Cache-Control", "")
        if re.search(r"(?:no-store|private|no-cache)", cache_control, re.I):
            return 0
        match = re.search(r"(?:^|,)\s*max-age=(\d+)", cache_control)
        if match:
            return max(0, int(match[1]) - int(headers.get("Age", "0") or 0))
        try:
            return max(0, parsedate_to_datetime(headers["Expires"]).timestamp() - time.time())
        except (KeyError, ValueError, TypeError, OverflowError):
            return 7 * 86400

    def fetch(self, key, coordinates, referer):
        with self.connect() as con:
            row = con.execute("SELECT expires,body,media,provider,validators FROM tiles WHERE key=?", (key,)).fetchone()
        if row and row[0] > time.time():
            return row[:4], "HIT"
        failures = []
        for name, template in SOURCES:
            with self.lock:
                cooling = self.backoff.get(name, 0) > time.monotonic()
            if cooling:
                continue
            headers = {"User-Agent": "HeatShield/Stage14 city-map", "Accept": "image/png,image/jpeg,image/webp"}
            if referer:
                headers["Referer"] = referer
            if row and row[3] == name:
                validators = json.loads(row[4])
                if validators.get("etag"):
                    headers["If-None-Match"] = validators["etag"]
                if validators.get("modified"):
                    headers["If-Modified-Since"] = validators["modified"]
            try:
                request = urllib.request.Request(template.format(**coordinates), headers=headers)
                try:
                    response = urllib.request.urlopen(request, timeout=3)
                except urllib.error.HTTPError as exc:
                    if exc.code != 304 or row is None:
                        raise
                    response = exc
                with response:
                    age = self.freshness(response.headers)
                    if response.code == 304:
                        body, media = row[1], row[2]
                        validators = json.loads(row[4])
                    else:
                        body = response.read(2 * 1024 * 1024 + 1)
                        media = response.headers.get_content_type()
                        validators = {"etag": response.headers.get("ETag"), "modified": response.headers.get("Last-Modified")}
                        if (
                            len(body) > 2 * 1024 * 1024
                            or not self.validate(body, media)
                            or (name.startswith("arcgis") and len(body) == 2521)
                            or hashlib.sha256(body).hexdigest() in _ARCGIS_PLACEHOLDER_SHA256
                        ):
                            raise ValueError("invalid or placeholder raster")
                entry = (time.time() + age, body, media, name)
                with self.connect() as con:
                    if age > 0:
                        con.execute("INSERT OR REPLACE INTO tiles VALUES (?,?,?,?,?,?)", (key, *entry, json.dumps(validators)))
                        # Only evict this proxy's regenerable cache, never project data.
                        size = con.execute("SELECT COALESCE(SUM(length(body)),0) FROM tiles").fetchone()[0]
                        if size > 128 * 1024 * 1024:
                            con.execute("DELETE FROM tiles WHERE key IN (SELECT key FROM tiles ORDER BY expires LIMIT 256)")
                    else:
                        con.execute("DELETE FROM tiles WHERE key=?", (key,))
                return entry, "REVALIDATED" if response.code == 304 else "MISS"
            except (OSError, ValueError, urllib.error.URLError):
                failures.append(name)
                with self.lock:
                    self.backoff[name] = time.monotonic() + 30
        raise HTTPException(503, "城市底图暂不可用", headers={"Retry-After": "30"})

    async def serve(self, z, x, y, referer="", if_none_match=""):
        if not (0 <= z <= 19 and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
            raise HTTPException(404, "tile outside supported range")
        # Forward the page's actual origin/path, never query strings or credentials.
        parsed = urllib.parse.urlsplit(referer)
        referer = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", "")) if parsed.scheme in {"http", "https"} and not parsed.username else ""
        key = f"{z}/{x}/{y}"
        future = self.pending.get(key)
        if future is None:
            if len(self.pending) >= 48:
                raise HTTPException(503, "底图请求繁忙", headers={"Retry-After": "2"})
            future = asyncio.get_running_loop().run_in_executor(self.pool, self.fetch, key, dict(z=z, x=x, y=y), referer)
            self.pending[key] = future
            def completed(done):
                self.pending.pop(key, None)
                if not done.cancelled():
                    done.exception()  # Retrieve errors even if the browser has moved away.
            future.add_done_callback(completed)
        (expires, body, media, provider), cache = await asyncio.shield(future)
        etag = '"' + hashlib.sha256(body).hexdigest() + '"'
        headers = {"Cache-Control": f"public, max-age={max(0, int(expires - time.time()))}",
                   "ETag": etag, "X-Basemap-Upstream": provider, "X-Basemap-Cache": cache}
        if if_none_match == etag:
            return Response(status_code=304, headers=headers)
        return Response(content=body, media_type=media, headers=headers)

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)
