export class HeatShieldApiError extends Error {
  constructor(message, options = {}) {
    super(message || 'request failed');
    this.name = 'HeatShieldApiError';
    this.status = options.status || 0;
    this.path = options.path || '';
    this.payload = options.payload;
    this.technical = options.technical || '';
    this.offline = Boolean(options.offline);
    this.code = options.code || null;
  }
}

function detailText(payload) {
  if (!payload) return '';
  if (typeof payload === 'string') return payload;
  if (typeof payload.detail === 'string') return payload.detail;
  if (payload.detail && typeof payload.detail.message === 'string') return payload.detail.message;
  if (typeof payload.message === 'string') return payload.message;
  return '';
}

function detailCode(payload) {
  const candidates = [
    payload?.code,
    payload?.error_code,
    payload?.detail?.code,
    payload?.detail?.state,
    payload?.detail?.error_code,
  ];
  const code = candidates.find((value) => typeof value === 'string' && value.trim());
  return code ? code.trim().toUpperCase() : null;
}

export async function api(path, options = {}, timeoutMs = 30000) {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(path, {
      ...options,
      signal: controller.signal,
      headers: { Accept: 'application/json', ...(options.headers || {}) },
    });
    const text = await response.text();
    let payload = null;
    if (text) {
      try { payload = JSON.parse(text); } catch { payload = text; }
    }
    if (!response.ok) {
      throw new HeatShieldApiError(detailText(payload) || `HTTP ${response.status}`, {
        status: response.status,
        path,
        payload,
        technical: detailText(payload),
        code: detailCode(payload),
      });
    }
    return payload;
  } catch (error) {
    if (error instanceof HeatShieldApiError) throw error;
    const aborted = error?.name === 'AbortError';
    throw new HeatShieldApiError(aborted ? 'request timeout' : (error?.message || 'network error'), {
      path,
      technical: error?.message || '',
      offline: !aborted,
      code: aborted ? 'TIMEOUT' : 'NETWORK',
    });
  } finally {
    window.clearTimeout(timer);
  }
}

export function postJson(path, body, timeoutMs = 30000) {
  return api(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }, timeoutMs);
}

export const endpoints = Object.freeze({
  current: '/api/environment/current',
  forecast: '/api/environment/forecast',
  heatmap: '/api/heatmap',
  tasks: (count = 6) => `/api/demo/tasks/${encodeURIComponent(count)}`,
  todayTasks: '/api/today/tasks',
  addTodayTasks: '/api/today/tasks/items',
  deleteTodayTask: (taskKey) => `/api/today/tasks/items/${encodeURIComponent(taskKey)}`,
  clearTodayTasks: '/api/today/tasks/clear',
  demoPresets: '/api/demo/presets',
  loadTodayDemoTasks: '/api/today/demo-tasks',
  exitTodayDemoTasks: '/api/today/demo-tasks/exit',
  demoScenario: (scenarioId) => `/api/demo/scenarios/${encodeURIComponent(scenarioId)}`,
  plan: '/api/plan',
  places: '/api/places/search',
  placesReverse: '/api/places/reverse',
  routeOptions: '/api/routes/options',
  route: '/api/route',
  roads: '/api/geometry/roads.geojson',
  citywideStatus: '/api/citywide/status',
  citywideRoads: '/api/citywide/roads',
  citywideFeatures: '/api/citywide/features',
  citywideRhes: '/api/citywide/rhes',
  citywideBoundary: '/api/citywide/boundary',
  corridor: '/api/demo/final-corridor',
  overviewSeries: '/api/overview/series',
  roadDistribution: '/api/analytics/road-distribution',
  ragStats: '/api/rag/stats',
  ragQuery: '/api/rag/query',
  ragScheduleBrief: '/api/rag/schedule-brief',
  fieldDistress: '/api/field/distress',
  resolveFieldDistress: (alertId) => `/api/field/distress/${encodeURIComponent(alertId)}/resolve`,
  events: '/api/events',
  eventsPoll: '/api/events/poll',
  schedule: '/api/schedule',
  scheduleJobs: '/api/schedule/jobs',
  dailyPlan: '/api/daily-plan',
  dailyPlanSelect: '/api/daily-plan/select',
  dailyPlanTaskStatus: '/api/daily-plan/task-status',
  dailyPlanInvalidate: '/api/daily-plan/invalidate',
  scenarios: '/api/scenarios',
  cloudStatus: '/api/system/cloud-status',
  dataStatus: '/api/system/data-status',
  model: '/api/model',
  build: '/api/build',
});

export function subscribeRealtimeEvents(onEvent) {
  let cursor = -1;
  let closed = false;
  let pollTimer = null;

  async function pollOnce() {
    if (closed || document.visibilityState === 'hidden') return;
    try {
      if (cursor < 0) {
        const init = await api(`${endpoints.eventsPoll}?since=999999999`, { cache: 'no-store' }, 5000);
        cursor = Number.isFinite(Number(init?.seq)) ? Number(init.seq) : 0;
        return;
      }
      const res = await api(`${endpoints.eventsPoll}?since=${cursor}`, { cache: 'no-store' }, 5000);
      if (Array.isArray(res?.events)) {
        for (const evt of res.events) {
          if (Number(evt?.seq) > cursor) {
            cursor = Number(evt.seq);
            onEvent(evt);
          }
        }
      }
      if (Number(res?.seq) > cursor) cursor = Number(res.seq);
    } catch { /* ignore transient offline */ }
  }

  void pollOnce();
  pollTimer = window.setInterval(pollOnce, 1600);

  return () => {
    closed = true;
    if (pollTimer) window.clearInterval(pollTimer);
  };
}
