import { api, endpoints } from './api.js?v=desktop-v5';
import { localTime } from './formatters.js';

const EMPTY = { type: 'FeatureCollection', features: [] };
const BASEMAP_TILES = ['/tile/{z}/{x}/{y}'];
const LOCAL_ROAD_CREDITS = '© <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener noreferrer">OpenStreetMap contributors</a>, <a href="https://docs.overturemaps.org/attribution/" target="_blank" rel="noopener noreferrer">Overture Maps Foundation</a> · <a href="https://www.tomtom.com/" target="_blank" rel="noopener noreferrer">TomTom</a>';
const RASTER_CREDITS = '© <a href="https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer" target="_blank" rel="noopener noreferrer">Esri / sources</a>';
const ROAD_CLASS = ['coalesce', ['get', 'class'], ''];
const ARTERIAL_CLASSES = ['motorway', 'trunk', 'primary'];
const STREET_CLASSES = ['secondary', 'tertiary'];
const HEAT_LAYERS = ['cohort-heat', 'heat', 'citywide-experimental-status', 'citywide-unscored-status', 'citywide-calculation-failed-status'];
const HEAT_VALUE_EXPR = ['coalesce', ['to-number', ['get', 'rhes_vis']], ['to-number', ['get', 'rhes'], 0]];
const HEAT_COLOR_EXPR = [
  'interpolate', ['linear'], HEAT_VALUE_EXPR,
  0, '#2b8cbe',
  28, '#4f9a93',
  46, '#7fbc41',
  60, '#e6ab02',
  74, '#d95f02',
  88, '#b32424',
];
const ROUTE_SELECTED_COLORS = {
  fastest: '#335c67',
  balanced: '#176b8f',
  low_heat: '#0f766e',
};
const ROUTE_ALT_COLORS = {
  fastest: '#64748b',
  balanced: '#3b82f6',
  low_heat: '#14b8a6',
};

function computeVisualRhesMap(valuesMap) {
  const entries = [...valuesMap.entries()].filter(([, v]) => Number.isFinite(v));
  if (entries.length < 10) return new Map(entries);
  const sorted = entries.map(([, v]) => v).sort((a, b) => a - b);
  const p05 = sorted[Math.floor(sorted.length * 0.05)];
  const p95 = sorted[Math.min(sorted.length - 1, Math.floor(sorted.length * 0.95))];
  const span = p95 - p05;
  if (!(span >= 2.5)) return new Map(entries);
  const out = new Map();
  for (const [id, v] of entries) {
    const norm = Math.max(0, Math.min(1, (v - p05) / span));
    const rel = 12 + norm * 80;
    out.set(id, Math.round((0.45 * v + 0.55 * rel) * 10) / 10);
  }
  return out;
}
const VIEW_CACHE = new Map();
let cohortGeometryRequest = null;
function cacheView(key, value, ttl) {
  VIEW_CACHE.delete(key);
  VIEW_CACHE.set(key, { value, expires: Date.now() + ttl });
  while (VIEW_CACHE.size > 12) VIEW_CACHE.delete(VIEW_CACHE.keys().next().value);
}
function mapAudit(map, kind, value) {
  const rows = map.__hsCityAudit[kind];
  rows.push(value);
  if (rows.length > 40) rows.shift();
}


function pointFeature(point, properties = {}) {
  if (!point || point.resolved === false || point.longitude == null || point.latitude == null || !Number.isFinite(Number(point.longitude)) || !Number.isFinite(Number(point.latitude))) return null;
  return {
    type: 'Feature',
    geometry: { type: 'Point', coordinates: [Number(point.longitude), Number(point.latitude)] },
    properties,
  };
}

function lineFeature(coordinates, properties = {}) {
  if (!Array.isArray(coordinates) || coordinates.length < 2) return null;
  return { type: 'Feature', geometry: { type: 'LineString', coordinates }, properties };
}

function geoJsonBounds(value) {
  const bounds = [Infinity, Infinity, -Infinity, -Infinity];
  const visit = (node) => {
    if (Array.isArray(node)) {
      if (node.length >= 2 && Number.isFinite(Number(node[0])) && Number.isFinite(Number(node[1]))) {
        const longitude = Number(node[0]), latitude = Number(node[1]);
        bounds[0] = Math.min(bounds[0], longitude);
        bounds[1] = Math.min(bounds[1], latitude);
        bounds[2] = Math.max(bounds[2], longitude);
        bounds[3] = Math.max(bounds[3], latitude);
        return;
      }
      node.forEach(visit);
      return;
    }
    if (node && typeof node === 'object') {
      if (node.geometry) visit(node.geometry);
      else if (node.coordinates) visit(node.coordinates);
      else if (node.features) visit(node.features);
    }
  };
  visit(value);
  return bounds.every(Number.isFinite) ? bounds : null;
}

function roadFeatureBounds(features = []) {
  const bounds = [Infinity, Infinity, -Infinity, -Infinity];
  const visit = (value) => {
    if (!Array.isArray(value)) return;
    if (value.length >= 2 && Number.isFinite(Number(value[0])) && Number.isFinite(Number(value[1]))) {
      const lon = Number(value[0]), lat = Number(value[1]);
      bounds[0] = Math.min(bounds[0], lon);
      bounds[1] = Math.min(bounds[1], lat);
      bounds[2] = Math.max(bounds[2], lon);
      bounds[3] = Math.max(bounds[3], lat);
      return;
    }
    value.forEach(visit);
  };
  features.forEach((feature) => visit(feature?.geometry?.coordinates));
  return bounds.every(Number.isFinite) ? bounds : null;
}

function routeCoordinates(route) {
  const geometry = route?.geometry;
  if (geometry?.type === 'LineString' || geometry?.type === 'MultiLineString') return geometry;
  if (Array.isArray(geometry) && geometry.length > 1) return { type: 'LineString', coordinates: geometry };
  return null;
}

export function emptyFeatureCollection() { return { ...EMPTY, features: [] }; }

function renderLocalRoadLabels(map, useLocalLabels) {
  const features = map.__hsRoadFeatures;
  const previous = map.__hsRoadLabelInput;
  if (previous?.features === features && previous?.count === features.length && previous?.useLocalLabels === useLocalLabels) return;
  map.__hsRoadLabelInput = { features, count: features.length, useLocalLabels };
  (map.__hsRoadLabelMarkers || []).forEach((marker) => marker.remove());
  map.__hsRoadLabelMarkers = [];
  if (!useLocalLabels || !map.__hsCitywide || map.getZoom() < 11.5) return;

  const canvas = map.getCanvas();
  const mobile = canvas.clientWidth < 480;
  const topMargin = mobile ? 116 : 45;
  const bottomMargin = mobile ? 150 : 42;
  const candidates = [];
  for (const { geometry, properties } of features) {
    const name = String(properties?.road_name || '').trim();
    if (!name) continue;
    const lines = geometry?.type === 'MultiLineString' ? geometry.coordinates : [geometry?.coordinates];
    for (const line of lines) {
      if (!Array.isArray(line) || line.length < 2) continue;
      const start = map.project(line[0]);
      const end = map.project(line.at(-1));
      const length = Math.hypot(end.x - start.x, end.y - start.y);
      if (length < 22) continue;
      const middle = (line.length - 1) / 2;
      const a = line[Math.floor(middle)], b = line[Math.ceil(middle)];
      const coordinates = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
      const { x, y } = map.project(coordinates);
      if (x < 52 || x > canvas.clientWidth - 52 || y < topMargin || y > canvas.clientHeight - bottomMargin) continue;
      candidates.push({ name, coordinates, x, y, priority: length * (ARTERIAL_CLASSES.includes(properties.class) ? 1.5 : 1) });
    }
  }

  const placed = [];
  const maxLabels = mobile ? 6 : 10;
  candidates.sort((a, b) => b.priority - a.priority);
  for (const candidate of candidates) {
    if (placed.some((other) => other.name === candidate.name
      || (Math.abs(other.x - candidate.x) < 96 && Math.abs(other.y - candidate.y) < 34))) continue;
    const element = document.createElement('span');
    element.className = 'hs-road-name';
    element.textContent = candidate.name;
    const marker = new window.maplibregl.Marker({ element, offset: [0, -7] }).setLngLat(candidate.coordinates).addTo(map);
    map.__hsRoadLabelMarkers.push(marker);
    placed.push(candidate);
    if (placed.length === maxLabels) break;
  }
}

function publishBasemapStatus(map) {
  const cache = map.style?.sourceCaches?.basemap;
  const visible = cache?.getVisibleCoordinates?.() || [];
  const loadedTiles = visible.filter((id) => cache.getTile(id)?.state === 'loaded').length;
  const raster = map.getSource('basemap');
  const attribution = loadedTiles ? RASTER_CREDITS : '';
  if (raster && raster.attribution !== attribution) {
    raster.attribution = attribution;
    map.fire('sourcedata', { dataType: 'source', sourceDataType: 'metadata', sourceId: 'basemap' });
  }
  const source = loadedTiles ? 'raster' : map.__hsRoadFeatures.length ? 'local-roads' : null;
  renderLocalRoadLabels(map, source === 'local-roads');
  map.__hsCallbacks.onBasemapStatus?.({ available: source !== null, source, loadedTiles });
}

export async function createHeatMap({
  container, onMapClick, onBasemapStatus, onRoadStatus, onRhesStatus, onViewportLoading, citywide = false,
} = {}) {
  if (!container || !window.maplibregl) return null;
  const map = new window.maplibregl.Map({
    container,
    attributionControl: false,
    center: [120.375, 30.299],
    zoom: 12.2,
    maxTileCacheSize: 96,
    cancelPendingTileRequestsWhileZooming: true,
    style: {
      version: 8,
      sources: {},
      layers: [{ id: 'background', type: 'background', paint: { 'background-color': '#e9eeeb' } }],
    },
  });
  map.__hsCitywide = Boolean(citywide);
  map.__hsCityTemporal = { mode: 'CURRENT', validTime: null };
  map.__hsCityAudit = { requests: [], loads: [], cancellations: [], errors: [], scoreFailures: [] };
  map.__hsCityRequestId = 0;
  map.__hsCityAbort = null;
  // The dashboard and mobile sheet change size after async content arrives.
  // Window resize alone leaves an undersized WebGL canvas inside the final card.
  let resizeFrame = 0;
  const resizeObserver = new ResizeObserver(() => {
    cancelAnimationFrame(resizeFrame);
    resizeFrame = requestAnimationFrame(() => {
      if (container.clientWidth && container.clientHeight) map.resize();
    });
  });
  resizeObserver.observe(container);
  map.on('remove', () => {
    resizeObserver.disconnect();
    cancelAnimationFrame(resizeFrame);
    (map.__hsRoadLabelMarkers || []).forEach((marker) => marker.remove());
  });
  map.addControl(new window.maplibregl.NavigationControl({ showCompass: false }), 'bottom-right');
  map.addControl(new window.maplibregl.ScaleControl({ maxWidth: 90, unit: 'metric' }), 'bottom-right');
  // Keep credits visible above mobile route sheets, including when the bottom
  // navigation/scale controls are hidden. Never tuck attribution behind a toggle.
  map.addControl(new window.maplibregl.AttributionControl({ compact: false }), 'top-left');
  map.__hsCallbacks = { onMapClick, onBasemapStatus, onRoadStatus, onRhesStatus, onViewportLoading };
  map.on('click', (event) => {
    const point = { longitude: event.lngLat.lng, latitude: event.lngLat.lat };
    if (map.__hsCallbacks.onMapClick?.(point, event) === true) return;
    const feature = map.queryRenderedFeatures(event.point, { layers: ['business-markers'] })[0];
    if (!feature) return;
    const content = document.createElement('div');
    content.className = 'hs-map-popup';
    const title = document.createElement('strong');
    title.textContent = String(feature.properties?.label || '地图地点');
    content.append(title);
    if (feature.properties?.description) {
      const detail = document.createElement('p');
      detail.textContent = String(feature.properties.description);
      content.append(detail);
    }
    map.__hsPopup?.remove();
    map.__hsPopup = new window.maplibregl.Popup({ closeButton: true, closeOnClick: true, offset: 14 })
      .setLngLat(feature.geometry.coordinates)
      .setDOMContent(content)
      .addTo(map);
  });
  map.__hsReady = new Promise((resolve) => map.once('load', resolve));

  map.on('load', async () => {
    map.__hsRoadData = emptyFeatureCollection();
    map.__hsRoadFeatures = [];
    map.__hsHeatRows = [];
    map.__hsHeatDataReceived = false;
    map.__hsHeatFeatureCount = 0;
    map.__hsRouteInput = { routes: [], selectedKey: null };
    map.addSource('roads', {
      type: 'geojson', data: emptyFeatureCollection(), tolerance: 0.7, buffer: 32, maxzoom: 15,
      attribution: LOCAL_ROAD_CREDITS,
    });
    map.addSource('road-scores', { type: 'geojson', data: emptyFeatureCollection(), tolerance: 0.5, buffer: 32, maxzoom: 16 });
    map.addSource('route-alternatives', { type: 'geojson', data: emptyFeatureCollection() });
    map.addSource('route-selected', { type: 'geojson', data: emptyFeatureCollection() });
    map.addSource('points', { type: 'geojson', data: emptyFeatureCollection() });
    map.addLayer({
      id: 'roads-casing', type: 'line', source: 'roads',
      layout: { 'line-cap': 'round', 'line-join': 'round' },
      paint: {
        'line-color': ['match', ROAD_CLASS, ARTERIAL_CLASSES, '#af9d78', STREET_CLASSES, '#a0afad', '#bcc8c4'],
        'line-width': ['interpolate', ['linear'], ['zoom'],
          10, ['match', ROAD_CLASS, ARTERIAL_CLASSES, 1.7, STREET_CLASSES, 0.9, 0.5],
          14, ['match', ROAD_CLASS, ARTERIAL_CLASSES, 4.2, STREET_CLASSES, 2.9, 1.7],
          17, ['match', ROAD_CLASS, ARTERIAL_CLASSES, 8, STREET_CLASSES, 5.5, 3.4]],
      },
    });
    map.addLayer({
      id: 'roads', type: 'line', source: 'roads',
      layout: { 'line-cap': 'round', 'line-join': 'round' },
      paint: {
        'line-color': ['match', ROAD_CLASS, ARTERIAL_CLASSES, '#f8e3b7', STREET_CLASSES, '#fff', '#f6f8f6'],
        'line-width': ['interpolate', ['linear'], ['zoom'],
          10, ['match', ROAD_CLASS, ARTERIAL_CLASSES, 0.8, STREET_CLASSES, 0.35, 0],
          14, ['match', ROAD_CLASS, ARTERIAL_CLASSES, 3.1, STREET_CLASSES, 1.9, 0.9],
          17, ['match', ROAD_CLASS, ARTERIAL_CLASSES, 6.6, STREET_CLASSES, 4.3, 2.3]],
      },
    });
    map.addLayer({
      id: 'heat', type: 'line', source: 'road-scores', filter: ['all', ['has', 'rhes'], ['!=', ['get', 'status'], 'EXPERIMENTAL_TRANSFER']],
      layout: { 'line-cap': 'round', 'line-join': 'round' },
      paint: {
        'line-color': HEAT_COLOR_EXPR,
        'line-width': ['interpolate', ['linear'], ['zoom'], 11, 1.5, 14, 3.3, 17, 6.0],
        'line-opacity': 0.90,
      },
    });
    map.addSource('cohort-scores', { type: 'geojson', data: emptyFeatureCollection(), tolerance: 0.5, buffer: 32, maxzoom: 16 });
    map.addLayer({ id: 'cohort-heat', type: 'line', source: 'cohort-scores', minzoom: 11,
      layout: { 'line-cap': 'round', 'line-join': 'round' },
      paint: { 'line-color': HEAT_COLOR_EXPR,
        'line-width': ['interpolate', ['linear'], ['zoom'], 11, 1.5, 14, 3.3, 17, 6.0], 'line-opacity': 0.90 } });
    // Keep the existing RHES scale as the only heat-color encoding. Separate
    // status layers use fixed dash patterns because line-dasharray is not a
    // feature-data-driven MapLibre property.
    map.addLayer({
      id: 'citywide-experimental-status', type: 'line', source: 'road-scores',
      filter: ['all', ['==', ['get', 'status'], 'EXPERIMENTAL_TRANSFER'], ['has', 'rhes']],
      layout: { 'line-cap': 'round', 'line-join': 'round' },
      paint: {
        'line-color': HEAT_COLOR_EXPR,
        'line-width': ['interpolate', ['linear'], ['zoom'], 8, 0.9, 12, 2.0, 16, 4.8],
        'line-opacity': 0.88,
        'line-dasharray': [2, 1],
      },
    });
    map.addLayer({
      id: 'citywide-unscored-status', type: 'line', source: 'road-scores',
      filter: ['in', ['get', 'status'], ['literal', ['UNSCORED_COMPLETE_INPUTS', 'MISSING_INPUT', 'GEOMETRY_ONLY_NOT_LOW_EXPOSURE']]],
      layout: { 'line-cap': 'round', 'line-join': 'round' },
      paint: {
        'line-color': '#aeb8bc',
        'line-width': ['interpolate', ['linear'], ['zoom'], 8, 0.5, 12, 0.8, 16, 2],
        'line-opacity': 0.5,
      },
    });
    map.addLayer({
      id: 'citywide-calculation-failed-status', type: 'line', source: 'road-scores',
      filter: ['==', ['get', 'status'], 'CALCULATION_FAILED'],
      layout: { 'line-cap': 'round', 'line-join': 'round' },
      paint: {
        'line-color': '#424c51',
        'line-width': ['interpolate', ['linear'], ['zoom'], 8, 0.5, 12, 0.8, 16, 2],
        'line-opacity': 0.98,
        'line-dasharray': [1, 1],
      },
    });
    map.addLayer({
      id: 'route-alternatives-casing', type: 'line', source: 'route-alternatives',
      layout: { 'line-cap': 'round', 'line-join': 'round' },
      paint: { 'line-color': '#ffffff', 'line-width': 7.2, 'line-opacity': 0.82 },
    });
    map.addLayer({
      id: 'route-alternatives', type: 'line', source: 'route-alternatives',
      layout: { 'line-cap': 'round', 'line-join': 'round' },
      paint: {
        'line-color': ['coalesce', ['get', 'color'], '#64748b'],
        'line-width': 4.4,
        'line-opacity': 0.94,
        'line-dasharray': [2.2, 1.4],
      },
    });
    map.addLayer({
      id: 'route-selected-casing', type: 'line', source: 'route-selected',
      layout: { 'line-cap': 'round', 'line-join': 'round' },
      paint: { 'line-color': '#ffffff', 'line-width': 9.5, 'line-opacity': 0.92 },
    });
    map.addLayer({
      id: 'route-selected', type: 'line', source: 'route-selected',
      layout: { 'line-cap': 'round', 'line-join': 'round' },
      paint: { 'line-color': ['coalesce', ['get', 'color'], '#176b8f'], 'line-width': 6, 'line-opacity': 0.98 },
    });
    map.addLayer({ id: 'business-markers', type: 'circle', source: 'points', paint: { 'circle-color': ['coalesce', ['get', 'color'], '#176b8f'], 'circle-radius': ['coalesce', ['get', 'radius'], 7], 'circle-stroke-color': '#ffffff', 'circle-stroke-width': 2 } });
    map.__hsLabelMarkers = [];

    // Local roads are the functional basemap. High-zoom raster tiles enrich street context when reachable.
    try {
      map.addSource('basemap', {
        type: 'raster', tiles: BASEMAP_TILES, tileSize: 256, maxzoom: 16,
        attribution: '',
      });
      map.addLayer({
        id: 'basemap', type: 'raster', source: 'basemap',
        paint: { 'raster-opacity': 0.88, 'raster-saturation': -0.30, 'raster-contrast': -0.06, 'raster-fade-duration': 0 },
      }, 'roads-casing');
    } catch {
      map.__hsCallbacks.onBasemapStatus?.({ available: false });
    }
    map.on('error', (event) => {
      if (event.sourceId === 'basemap' || /\/tile\/|basemap tile/i.test(String(event.error?.message || ''))) {
        publishBasemapStatus(map);
      }
    });
    map.on('sourcedata', (event) => {
      if (event.sourceId === 'basemap' && (event.sourceDataType === 'content' || event.isSourceLoaded)) {
        publishBasemapStatus(map);
      }
    });
    if (citywide) {
      // First viewport does not wait for metadata, weather, boundary or public tiles.
      void loadCityViewport(map);
      void api(endpoints.citywideStatus, {}, 15000).then((value) => { map.__hsCityStatus = value; }).catch(() => {});
      void api(endpoints.citywideBoundary, {}, 15000).then((boundary) => {
        if (!map.getSource('roads')) return;
        map.addSource('city-boundary', { type: 'geojson', data: boundary });
        map.addLayer({ id: 'city-boundary', type: 'line', source: 'city-boundary',
          paint: { 'line-color': '#526c7e', 'line-width': 1.2, 'line-dasharray': [3, 2] } }, 'roads-casing');
        map.__hsCityBoundaryBounds = geoJsonBounds(boundary);
      }).catch(() => {});
      map.on('movestart', () => {
        clearTimeout(map.__hsViewportTimer);
      });
      map.on('moveend', () => {
        clearTimeout(map.__hsViewportTimer);
        map.__hsViewportTimer = setTimeout(() => { void loadCityViewport(map); }, 180);
      });
      map.on('remove', () => {
        clearTimeout(map.__hsViewportTimer);
        map.__hsCityAbort?.abort();
      });
    } else {
      try {
        const roads = await api(endpoints.roads, {}, 30000);
        if (roads?.type === 'FeatureCollection' && Array.isArray(roads.features)) {
          map.__hsRoadData = roads;
          map.__hsRoadFeatures = roads.features;
          map.__hsRoadBounds = roadFeatureBounds(roads.features);
          map.getSource('roads').setData(roads);
          publishBasemapStatus(map);
          syncRoadHeat(map);
          setMapRoutes(map, map.__hsRouteInput.routes, map.__hsRouteInput.selectedKey);
          map.__hsCallbacks.onRoadStatus?.({
            available: roads.features.length > 0,
            featureCount: roads.features.length,
            bounds: map.__hsRoadBounds,
          });
        } else {
          map.__hsCallbacks.onRoadStatus?.({ available: false, featureCount: 0, bounds: null });
        }
      } catch {
        map.__hsCallbacks.onRoadStatus?.({ available: false, featureCount: 0, bounds: null });
      }
    }
  });
  return map;
}

function loadCityViewport(map, { refreshScores = false } = {}) {
  if (!map?.__hsCitywide || !map.getSource('roads')) return Promise.resolve();
  clearTimeout(map.__hsViewportTimer);
  const bounds = map.getBounds();
  const center = bounds.getCenter();
  const width = Math.min(5.8, bounds.getEast() - bounds.getWest());
  const height = Math.min(5.8, bounds.getNorth() - bounds.getSouth());
  const extent = [Math.max(-180, center.lng - width / 2), Math.max(-85, center.lat - height / 2),
    Math.min(180, center.lng + width / 2), Math.min(85, center.lat + height / 2)];
  const bbox = extent.map((value) => value.toFixed(5)).join(',');
  const zoom = Math.floor(map.getZoom());
  const temporal = map.__hsCityTemporal || { mode: 'CURRENT', validTime: null };
  const scoreKey = `${bbox}|${zoom}|${temporal.mode}|${temporal.validTime || ''}`;
  const pending = map.__hsCityPending;
  if (pending?.key === scoreKey && !map.__hsCityAbort?.signal.aborted
      && (!refreshScores || pending.refreshScores)) return pending.promise;
  const requestId = ++map.__hsCityRequestId;
  map.__hsCityAbort?.abort();
  const controller = new AbortController();
  map.__hsCityAbort = controller;
  const job = { key: scoreKey, refreshScores };
  job.promise = runCityViewport(map, { bbox, zoom, width, height, temporal, scoreKey, refreshScores, requestId, controller })
    .finally(() => { if (map.__hsCityPending === job) map.__hsCityPending = null; });
  map.__hsCityPending = job;
  return job.promise;
}

async function runCityViewport(map, { bbox, zoom, width, height, temporal, scoreKey, refreshScores, requestId, controller }) {
  const started = performance.now();
  const active = () => requestId === map.__hsCityRequestId && !controller.signal.aborted && Boolean(map.getSource('roads'));
  map.__hsCallbacks.onViewportLoading?.(true);

  const collection = async (path, params, pageLimit, pageSize, ttl, onPage) => {
    const key = `${path}|${new URLSearchParams(params)}|${pageLimit}|${pageSize}`;
    const cached = VIEW_CACHE.get(key);
    if (cached?.expires > Date.now() && !(refreshScores && path === endpoints.citywideRhes)) {
      onPage?.(cached.value.features);
      return cached.value;
    }
    const features = [];
    let cursor = 0, pages = 0, meta = {}, hasMore = false;
    do {
      const url = `${path}?${new URLSearchParams({ ...params, limit: String(pageSize), cursor: String(cursor) })}`;
      mapAudit(map, 'requests', { url, requestId });
      const response = await fetch(url, { signal: controller.signal, cache: path === endpoints.citywideRhes ? 'no-store' : 'default' });
      if (!response.ok) throw new Error(`${path} HTTP ${response.status}`);
      const data = await response.json();
      features.push(...(data.features || []));
      meta = data.meta || {};
      cursor = meta.next_cursor;
      hasMore = Boolean(meta.has_more && cursor);
      pages += 1;
      onPage?.(features);
    } while (hasMore && pages < pageLimit && active());
    const result = { features, meta, hasMore, pages };
    if (active()) cacheView(key, result, ttl);
    return result;
  };
  let displayedGeometry = [];
  const displayGeometry = (features) => {
    if (!active()) return;
    displayedGeometry = features;
    if (map.__hsRoadFeatures === features && map.__hsRoadFeatureCount === features.length) return;
    map.__hsRoadFeatures = features;
    map.__hsRoadFeatureCount = features.length;
    map.__hsRoadData = { type: 'FeatureCollection', features };
    map.__hsRoadBounds = roadFeatureBounds(features);
    map.getSource('roads').setData(map.__hsRoadData);
    publishBasemapStatus(map);
  };
  // Panning does not invalidate scores on the roads already drawn. Only a time
  // selection change must hide the old colors before the new response arrives.
  const temporalKey = `${temporal.mode}|${temporal.validTime || ''}`;
  if (map.__hsScoreTemporalKey !== temporalKey) {
    if (map.__hsCityScoreData?.features.length) map.getSource('road-scores').setData(emptyFeatureCollection());
    map.__hsAppliedScoreFeatures = null;
    map.__hsCityScoreData = emptyFeatureCollection();
    map.__hsScoreTemporalKey = temporalKey;
    map.__hsCityMeta = { scoreCount: 0, statusMeta: {} };
  }
  const geometryPromise = collection(endpoints.citywideRoads, { bbox, zoom: String(zoom) }, zoom < 12 ? 1 : 2, 1500, 300000, displayGeometry);
  const streetView = zoom >= 14 && width <= 0.04 && height <= 0.04;
  publishCohortCount(map);
  const scoresPromise = (async () => {
    if (!streetView) return { features: EMPTY.features, meta: {}, pages: 0, hasMore: false };
    if (Date.now() >= (map.__hsScoreRetryAt || 0)) {
      try {
        const params = { bbox, zoom: String(zoom), temporal_mode: temporal.mode };
        if (temporal.mode === 'FORECAST') params.valid_time = temporal.validTime;
        return await collection(endpoints.citywideRhes, params, 2, 300, 20000);
      } catch (error) {
        if (error.name === 'AbortError') throw error;
        mapAudit(map, 'scoreFailures', { requestId, error: error.message });
        map.__hsScoreRetryAt = Date.now() + 30000;
      }
    }
    return collection(endpoints.citywideFeatures, { bbox }, 1, 600, 300000);
  })();
  try {
    const [geometryResult, scoresResult] = await Promise.allSettled([geometryPromise, scoresPromise]);
    if (!active()) return;
    const geometry = geometryResult.status === 'fulfilled' ? geometryResult.value : { features: displayedGeometry, hasMore: false };
    if (geometryResult.status === 'rejected') displayGeometry(displayedGeometry);
    const scores = scoresResult.status === 'fulfilled' ? scoresResult.value : { features: EMPTY.features, meta: {}, hasMore: false };
    for (const result of [geometryResult, scoresResult]) {
      if (result.status === 'rejected') mapAudit(map, 'errors', String(result.reason?.message || result.reason));
    }
    // Keep only display properties; feature audit details remain available through the API.
    const sameScores = map.__hsAppliedScoreFeatures === scores.features;
    const features = sameScores ? map.__hsCityScoreData.features : scores.features.map((feature) => {
      const p = feature.properties || {};
      const properties = { status: p.status, analysis_id: p.analysis_id, district: p.district };
      if (p.rhes !== null && p.rhes !== undefined && p.rhes !== '' && Number.isFinite(Number(p.rhes))) properties.rhes = Number(p.rhes);
      return { type: 'Feature', geometry: feature.geometry, properties };
    });
    const scored = features.filter((feature) => feature.properties.rhes !== undefined);
    const counts = features.reduce((out, feature) => { const status = feature.properties.status; out[status] = (out[status] || 0) + 1; return out; }, {});
    const statusMeta = { ...scores.meta, status_counts: counts, score_count: scored.length, returned_count: features.length };
    map.__hsScoreViewKey = scoreKey;
    map.__hsCityScoreData = { type: 'FeatureCollection', features };
    map.__hsHeatFeatureCount = scored.length;
    if (!sameScores) {
      map.getSource('road-scores').setData(map.__hsCityScoreData);
      map.__hsAppliedScoreFeatures = scores.features;
    }
    map.__hsCityMeta = { bbox, zoom, geometryCount: geometry.features.length, statusCount: features.length,
      scoreCount: scored.length, statusMeta, hasMore: geometry.hasMore || scores.hasMore,
      meanRhes: scored.length ? scored.reduce((sum, feature) => sum + feature.properties.rhes, 0) / scored.length : null,
      elapsedMs: performance.now() - started };
    mapAudit(map, 'loads', { ...map.__hsCityMeta, requestId });
    const common = { citywide: true, statusFeatureCount: features.length, statusCounts: counts,
      validatedCount: counts.VALIDATED || 0, experimentalCount: counts.EXPERIMENTAL_TRANSFER || 0,
      unscoredCompleteInputCount: counts.UNSCORED_COMPLETE_INPUTS || 0, missingCount: counts.MISSING_INPUT || 0,
      calculationFailedCount: counts.CALCULATION_FAILED || 0, hasMore: map.__hsCityMeta.hasMore };
    map.__hsCallbacks.onRoadStatus?.({ ...common, available: geometry.features.length > 0,
      featureCount: geometry.features.length, bounds: map.__hsRoadBounds });
    map.__hsCallbacks.onRhesStatus?.({ ...common, available: scored.length > 0, featureCount: scored.length,
      temporalClass: statusMeta.temporal_class || null, validTime: statusMeta.valid_time || null });
    publishCohortCount(map);
  } finally {
    if (active()) map.__hsCallbacks.onViewportLoading?.(false);
  }
}

export function refreshCitywideViewport(map) {
  return loadCityViewport(map, { refreshScores: true });
}

export function setCitywideTemporal(map, mode, validTime = null) {
  if (!map?.__hsCitywide) return Promise.resolve(false);
  if (mode !== 'CURRENT' && mode !== 'FORECAST') throw new TypeError('mode must be CURRENT or FORECAST');
  if (mode === 'FORECAST') {
    const timestamp = Date.parse(validTime || '');
    if (!Number.isFinite(timestamp) || timestamp <= Date.now()) {
      throw new RangeError('FORECAST valid_time must be a real future provider hour');
    }
    map.__hsCityTemporal = { mode, validTime: new Date(timestamp).toISOString() };
  } else {
    map.__hsCityTemporal = { mode: 'CURRENT', validTime: null };
  }
  if (!map.getSource('roads')) return Promise.resolve(false);
  setHeatLayerVisibility(map, map.__hsHeatVisible !== false);
  return loadCityViewport(map).then(() => true);
}

export function bindCitywideTemporalControls(map, { modeSelect, timeSelect, statusNode, forecast, onSelectionChange } = {}) {
  if (!map?.__hsCitywide || !modeSelect || !timeSelect) return null;
  let forecastPayload = forecast;
  let selectionRevision = 0;

  const rows = () => (Array.isArray(forecastPayload?.forecast) ? forecastPayload.forecast : [])
    .map((row) => ({
      timestamp: row?.timestamp_utc || row?.timestamp || '',
      label: row?.local_time || '',
    }))
    .filter((row) => Number.isFinite(Date.parse(row.timestamp)) && Date.parse(row.timestamp) > Date.now());

  const syncOptions = () => {
    const previous = timeSelect.value;
    const future = rows();
    timeSelect.replaceChildren();
    future.forEach((row) => {
      const option = document.createElement('option');
      option.value = new Date(Date.parse(row.timestamp)).toISOString();
      option.textContent = row.label || new Date(Date.parse(row.timestamp)).toLocaleString('zh-CN', {
        timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
      });
      timeSelect.append(option);
    });
    if (future.some((row) => new Date(Date.parse(row.timestamp)).toISOString() === previous)) {
      timeSelect.value = previous;
    }
    timeSelect.hidden = modeSelect.value !== 'FORECAST';
    timeSelect.disabled = future.length === 0;
    return future;
  };

  const applySelection = async () => {
    const revision = ++selectionRevision;
    const mode = modeSelect.value === 'FORECAST' ? 'FORECAST' : 'CURRENT';
    const validTime = mode === 'FORECAST' ? timeSelect.value : null;
    if (mode === 'FORECAST' && !validTime) {
      if (statusNode) statusNode.textContent = '暂无未来预报';
      return;
    }
    if (statusNode) statusNode.textContent = mode === 'FORECAST'
      ? '正在加载预报…'
      : '正在加载当前评分…';
    try {
      const previous = JSON.stringify(map.__hsCityTemporal || { mode: 'CURRENT', validTime: null });
      const loading = setCitywideTemporal(map, mode, validTime);
      if (JSON.stringify(map.__hsCityTemporal) !== previous) onSelectionChange?.(map.__hsCityTemporal);
      await loading;
      if (revision !== selectionRevision) return;
      const meta = map.__hsCityMeta?.statusMeta || {};
      if (statusNode) {
        const modeName = String(meta.temporal_class || '').includes('FORECAST') ? '未来预报'
          : String(meta.temporal_class || '').includes('CURRENT') ? '当前环境' : '所选时段';
        const validTimeText = meta.valid_time ? ` · ${localTime(meta.valid_time)}` : '';
        const scored = Number(meta.score_count) > 0;
        statusNode.textContent = meta.temporal_class
          ? `${modeName}${validTimeText} · ${scored ? '有道路评分' : '暂无评分'}`
          : '缩放到道路级查看评分';
      }
    } catch {
      if (revision === selectionRevision && statusNode) statusNode.textContent = '评分暂不可用 · 保持未评分';
    }
  };

  modeSelect.addEventListener('change', () => {
    const future = syncOptions();
    if (modeSelect.value === 'FORECAST' && !timeSelect.value && future.length) {
      timeSelect.value = new Date(Date.parse(future[0].timestamp)).toISOString();
    }
    void applySelection();
  });
  timeSelect.addEventListener('change', () => { void applySelection(); });
  const future = syncOptions();
  if (statusNode) statusNode.textContent = future.length
    ? '当前环境'
    : '暂无未来预报';

  return {
    updateForecast(nextForecast) {
      const previous = timeSelect.value;
      forecastPayload = nextForecast;
      const futureRows = syncOptions();
      if (statusNode && modeSelect.value === 'CURRENT') statusNode.textContent = '当前环境';
      if (modeSelect.value === 'FORECAST'
          && (!timeSelect.value || !futureRows.some((row) => new Date(Date.parse(row.timestamp)).toISOString() === previous))) {
        if (futureRows.length) {
          timeSelect.value = new Date(Date.parse(futureRows[0].timestamp)).toISOString();
          void applySelection();
        } else {
          modeSelect.value = 'CURRENT';
          timeSelect.hidden = true;
          void applySelection();
        }
      }
    },
  };
}

function publishCohortCount(map) {
  if (!map?.__hsCitywide || !map.__hsCohortFeatures) return;
  const bounds = map.getBounds();
  const visible = map.__hsCityTemporal?.mode === 'FORECAST' || map.getZoom() < 11 ? []
    : map.__hsCohortFeatures.filter((feature) => {
      const b = feature.__bounds;
      return b && b[2] >= bounds.getWest() && b[0] <= bounds.getEast()
        && b[3] >= bounds.getSouth() && b[1] <= bounds.getNorth();
    });
  map.__hsCohortVisibleCount = visible.length;
  map.__hsCohortMeanRhes = visible.length ? visible.reduce((sum, f) => sum + f.properties.rhes, 0) / visible.length : null;
  const count = visible.length + (map.__hsCityMeta?.scoreCount || 0);
  map.__hsHeatFeatureCount = count;
  map.__hsCallbacks.onRhesStatus?.({ available: count > 0, featureCount: count, citywide: true,
    cohortFeatureCount: visible.length, temporalClass: map.__hsCityTemporal?.mode });
}

export function setHeatField(map, rows = []) {
  if (!map) return 0;
  map.__hsHeatRows = Array.isArray(rows) ? rows : [];
  map.__hsHeatDataReceived = true;
  if (!map.__hsCitywide) return syncRoadHeat(map);
  if (!map.getSource('cohort-scores')) return map.__hsHeatFeatureCount || 0;
  const values = new Map(map.__hsHeatRows
    .filter((row) => row?.road_id != null && row.rhes != null && row.rhes !== '' && Number.isFinite(Number(row.rhes)))
    .map((row) => [String(row.road_id), Number(row.rhes)]));
  const key = JSON.stringify([...values]);
  if (map.__hsCohortKey === key) {
    publishCohortCount(map);
    return map.__hsHeatFeatureCount || 0;
  }
  map.__hsCohortKey = key;
  const revision = (map.__hsCohortRevision || 0) + 1;
  map.__hsCohortRevision = revision;
  if (!values.size) {
    if (map.__hsCohortFeatures?.length) map.getSource('cohort-scores')?.setData(emptyFeatureCollection());
    map.__hsCohortFeatures = [];
    publishCohortCount(map);
    return 0;
  }
  // The original routing cohort retains its own IDs and independently computed RHES.
  const visualValues = computeVisualRhesMap(values);
  cohortGeometryRequest ||= api(endpoints.roads, {}, 30000).catch((error) => { cohortGeometryRequest = null; throw error; });
  void cohortGeometryRequest.then((roads) => {
    if (revision !== map.__hsCohortRevision || !map.getSource('cohort-scores')) return;
    const features = (roads.features || []).flatMap((feature) => {
      const roadKey = String(feature.properties?.road_id);
      const rhes = values.get(roadKey);
      if (rhes === undefined) return [];
      const rhesVis = visualValues.get(roadKey) ?? rhes;
      return [{ type: 'Feature', geometry: feature.geometry,
        properties: { road_id: feature.properties.road_id, rhes, rhes_vis: rhesVis }, __bounds: roadFeatureBounds([feature]) }];
    });
    map.__hsCohortFeatures = features;
    map.getSource('cohort-scores').setData({ type: 'FeatureCollection',
      features: features.map(({ __bounds, ...feature }) => feature) });
    publishCohortCount(map);
  }).catch(() => {
    if (revision !== map.__hsCohortRevision || !map.getSource('cohort-scores')) return;
    map.__hsCohortKey = null;
    map.__hsCohortFeatures = [];
    map.getSource('cohort-scores').setData(emptyFeatureCollection());
    publishCohortCount(map);
  });
  return map.__hsHeatFeatureCount || 0;
}

function syncRoadHeat(map) {
  // City analysis IDs and the formal routing cohort are different datasets.
  // Preserve scores returned by the city API; never join them by routing road_id.
  if (map?.__hsCitywide) return map.__hsHeatFeatureCount || 0;
  if (!map?.__hsRoadData?.features) return 0;
  const heatByRoad = new Map();
  for (const row of map.__hsHeatRows || []) {
    const value = Number(row?.rhes);
    if (row?.road_id != null && row.rhes != null && row.rhes !== '' && Number.isFinite(value)) heatByRoad.set(String(row.road_id), value);
  }
  const visualByRoad = computeVisualRhesMap(heatByRoad);
  const features = map.__hsRoadData.features.map((feature) => {
    const properties = { ...(feature.properties || {}) };
    const roadKey = String(properties.road_id);
    const value = heatByRoad.get(roadKey);
    if (value === undefined) {
      delete properties.rhes;
      delete properties.rhes_vis;
    } else {
      properties.rhes = value;
      properties.rhes_vis = visualByRoad.get(roadKey) ?? value;
    }
    return { ...feature, properties };
  });
  map.__hsHeatFeatureCount = features.reduce((count, feature) => (
    count + (feature.properties?.rhes !== undefined && Number.isFinite(Number(feature.properties.rhes)) ? 1 : 0)
  ), 0);
  map.getSource('road-scores')?.setData({ type: 'FeatureCollection', features: features.filter((feature) => feature.properties.rhes !== undefined) });
  if (map.__hsHeatDataReceived) {
    map.__hsCallbacks?.onRhesStatus?.({
      available: map.__hsHeatFeatureCount > 0,
      featureCount: map.__hsHeatFeatureCount,
      rowCount: (map.__hsHeatRows || []).length,
    });
  }
  return map.__hsHeatFeatureCount;
}

export function setMapPoints(map, points = []) {
  if (!map?.getSource('points')) return;
  const features = points.map((item) => {
    const feature = pointFeature(item.point || item, {
      label: item.label || '', description: item.description || '', kind: item.kind || 'place',
      badge: item.badge != null ? String(item.badge) : '',
      showLabel: item.showLabel === false ? 0 : 1,
      color: item.color || '#176b8f', radius: item.radius || 7,
    });
    return feature;
  }).filter(Boolean);
  const signature = JSON.stringify(features);
  if (signature === map.__hsPointsSignature) return;
  map.__hsPointsSignature = signature;
  map.getSource('points').setData({ type: 'FeatureCollection', features });
  (map.__hsLabelMarkers || []).forEach((marker) => marker.remove());
  map.__hsLabelMarkers = [];
  for (const feature of features) {
    if (!feature.properties.showLabel && !feature.properties.badge) continue;
    const label = document.createElement('div');
    label.className = `hs-map-label hs-map-label-${String(feature.properties.kind || 'place').replace(/[^a-z0-9_-]/gi, '')}`;
    if (feature.properties.badge) {
      const badge = document.createElement('b');
      badge.className = 'hs-map-badge';
      badge.style.cssText = `display:inline-grid;place-items:center;min-width:18px;height:18px;padding:0 4px;margin-right:${feature.properties.label ? '5px' : '0'};border-radius:999px;background:${feature.properties.color || '#176b8f'};color:#fff;font-size:11px;font-weight:750;line-height:1;`;
      badge.textContent = String(feature.properties.badge);
      label.append(badge);
    }
    if (feature.properties.label) {
      const span = document.createElement('span');
      span.textContent = String(feature.properties.label);
      label.append(span);
    }
    const marker = new window.maplibregl.Marker({ element: label, anchor: 'bottom', offset: [0, -12] })
      .setLngLat(feature.geometry.coordinates);
    if (feature.properties.description && window.maplibregl.Popup) {
      const popup = new window.maplibregl.Popup({ offset: 14, closeButton: false })
        .setHTML(`<div class="hs-map-popup"><strong>${String(feature.properties.label || feature.properties.badge).replace(/[&<>"']/g, '')}</strong><p>${String(feature.properties.description).replace(/[&<>"']/g, '')}</p></div>`);
      marker.setPopup(popup);
      label.style.cursor = 'pointer';
    }
    marker.addTo(map);
    map.__hsLabelMarkers.push(marker);
  }
}

export function setMapRoutes(map, routes = [], selectedKey = null) {
  if (!map?.getSource('route-alternatives') || !map?.getSource('route-selected')) return;
  map.__hsRouteInput = { routes, selectedKey };
  const selectAll = selectedKey === '__all__';
  const features = routes.map((item) => {
    const route = item.route || item;
    const isSelected = selectAll || item.key === selectedKey;
    const defaultColor = isSelected
      ? (ROUTE_SELECTED_COLORS[item.key] || '#176b8f')
      : (ROUTE_ALT_COLORS[item.key] || '#64748b');
    const properties = {
      color: (item.color && item.color !== '#8fa6b3' && item.color !== '#176b8f') ? item.color : defaultColor,
      key: item.key || '',
    };
    const direct = routeCoordinates(route);
    if (direct) return { type: 'Feature', geometry: direct, properties };
    const indexes = route.edge_index || route.edge_indexes;
    if (!Array.isArray(indexes)) return null;
    const byEdge = new Map((map.__hsRoadFeatures || []).map(feature => [Number(feature.properties?.edge_id), feature.geometry]));
    const parts = indexes.flatMap(index => {
      const geometry = byEdge.get(Number(index));
      return geometry?.type === 'LineString' ? [geometry.coordinates] : geometry?.type === 'MultiLineString' ? geometry.coordinates : [];
    }).filter(part => part.length > 1);
    // Preserve exact road segments; never draw a synthetic connector between edges.
    return parts.length ? { type: 'Feature', geometry: { type: 'MultiLineString', coordinates: parts }, properties } : null;
  }).filter(Boolean);
  map.getSource('route-alternatives').setData({
    type: 'FeatureCollection', features: selectAll ? [] : features.filter((feature) => feature.properties.key !== selectedKey),
  });
  map.getSource('route-selected').setData({
    type: 'FeatureCollection', features: selectAll ? features : features.filter((feature) => feature.properties.key === selectedKey),
  });
}

export function setHeatLayerVisibility(map, visible) {
  if (!map) return;
  map.__hsHeatVisible = visible;
  for (const id of HEAT_LAYERS) {
    const show = visible && !(id === 'cohort-heat' && map.__hsCityTemporal?.mode === 'FORECAST');
    if (map.getLayer(id)) map.setLayoutProperty(id, 'visibility', show ? 'visible' : 'none');
  }
}

export function fitMapToPoints(map, points = [], padding = 50) {
  if (!map || !window.maplibregl) return;
  const valid = points.map((point) => pointFeature(point.point || point)).filter(Boolean);
  if (!valid.length) return;
  const bounds = new window.maplibregl.LngLatBounds();
  valid.forEach((feature) => bounds.extend(feature.geometry.coordinates));
  if (map.getContainer().id === 'worker-map' && window.matchMedia('(max-width: 700px)').matches) {
    const sheetHeight = document.querySelector('.worker-route-sheet')?.getBoundingClientRect().height || 0;
    padding = { top: 132, bottom: sheetHeight + 28, left: 56, right: 56 };
  }
  if (valid.length === 1) map.easeTo({ center: valid[0].geometry.coordinates, zoom: 14.8, padding });
  else map.fitBounds(bounds, { padding, maxZoom: 15.6, duration: 450 });
}

export function routeGeometry(route) {
  return routeCoordinates(route);
}
