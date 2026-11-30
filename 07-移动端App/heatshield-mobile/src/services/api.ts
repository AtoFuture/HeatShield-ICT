import { Platform } from 'react-native';
import type {
  DistressAlert,
  EnvironmentInfo,
  GeoPoint,
  KnowledgeChunk,
  RouteOption,
  RouteOptionsResult,
  WorkerTask,
} from '../types';

export const DEFAULT_SERVER_URL =
  Platform.OS === 'web' ? 'http://127.0.0.1:18176' : 'http://10.252.128.36:18176';

export function normalizeBaseUrl(raw: string): string {
  const trimmed = String(raw || '').trim().replace(/\/+$/, '');
  if (!trimmed) return DEFAULT_SERVER_URL;
  if (/^https?:\/\//i.test(trimmed)) return trimmed;
  return `http://${trimmed}`;
}

async function fetchJson<T>(
  baseUrl: string,
  path: string,
  init: RequestInit = {},
  timeoutMs = 15000
): Promise<T> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(`${normalizeBaseUrl(baseUrl)}${path}`, {
      ...init,
      headers: {
        Accept: 'application/json',
        ...(init.body ? { 'Content-Type': 'application/json' } : {}),
        ...(init.headers || {}),
      },
      signal: controller.signal,
    });
    const text = await res.text();
    let data: any = null;
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      throw new Error(`服务端返回异常格式（HTTP ${res.status}）`);
    }
    if (!res.ok) {
      throw new Error(data?.detail || data?.message || `请求失败（HTTP ${res.status}）`);
    }
    return data as T;
  } catch (err: any) {
    if (err?.name === 'AbortError') {
      throw new Error('连接超时，请检查手机与电脑是否在同一 Wi-Fi 并确认服务已启动');
    }
    throw err;
  } finally {
    clearTimeout(timer);
  }
}

function cleanRoadName(raw: any, fallback: string): string {
  const candidates = [
    raw?.road_name,
    raw?.location?.name,
    raw?.place_name,
    raw?.title,
    raw?.task_name,
  ];
  for (const item of candidates) {
    const text = String(item || '').trim();
    if (!text) continue;
    if (/^(unnamed road|road_id|segment_id|task_id)/i.test(text)) continue;
    if (/[a-f0-9]{8,}[_-][a-z0-9_-]+/i.test(text)) continue;
    return text.replace(/^道路环境巡检与记录\s*·\s*/, '');
  }
  return fallback;
}

function formatHm(value: any, fallback = '--:--'): string {
  const s = String(value || '').trim();
  if (!s) return fallback;
  const direct = s.match(/^(\d{1,2}:\d{2})/);
  if (direct) return direct[1].padStart(5, '0');
  const dt = new Date(s);
  if (Number.isFinite(dt.getTime())) {
    const hh = String((dt.getUTCHours() + 8) % 24).padStart(2, '0');
    const mm = String(dt.getUTCMinutes()).padStart(2, '0');
    return `${hh}:${mm}`;
  }
  return fallback;
}

function parseCoords(geometry: any): Array<[number, number]> {
  if (!geometry) return [];
  const coords = geometry.coordinates;
  if (!Array.isArray(coords)) return [];
  if (geometry.type === 'LineString') {
    return coords
      .filter((c: any) => Array.isArray(c) && Number.isFinite(c[0]) && Number.isFinite(c[1]))
      .map((c: any) => [Number(c[0]), Number(c[1])] as [number, number]);
  }
  if (geometry.type === 'MultiLineString') {
    const flat: Array<[number, number]> = [];
    for (const seg of coords) {
      if (!Array.isArray(seg)) continue;
      for (const c of seg) {
        if (Array.isArray(c) && Number.isFinite(c[0]) && Number.isFinite(c[1])) {
          flat.push([Number(c[0]), Number(c[1])]);
        }
      }
    }
    return flat;
  }
  return [];
}

export interface SnapshotPayload {
  scenarioId: string | null;
  planStatus: 'UNSCHEDULED' | 'CONFIRMED' | 'STALE';
  selectedStrategy: string;
  workerCount: number;
  depot: GeoPoint;
  replayDepartureUtc: string | null;
  tasks: WorkerTask[];
  environment: EnvironmentInfo;
}

export async function pingServer(baseUrl: string): Promise<{
  ok: boolean;
  latencyMs: number;
  profile: string;
  status: string;
}> {
  const t0 = Date.now();
  const data = await fetchJson<any>(baseUrl, '/api/health', {}, 6000);
  return {
    ok: true,
    latencyMs: Math.max(1, Date.now() - t0),
    profile: String(data?.profile || 'public_baseline_v1'),
    status: String(data?.status || 'ok'),
  };
}

export async function fetchWorkerSnapshot(baseUrl: string): Promise<SnapshotPayload> {
  const [todayRes, envRes] = await Promise.all([
    fetchJson<any>(baseUrl, '/api/today/tasks', {}, 12000),
    fetchJson<any>(baseUrl, '/api/environment/current', {}, 12000).catch(() => null),
  ]);

  const scenarioId: string | null = todayRes?.scenario_id || null;
  const planPath = scenarioId
    ? `/api/daily-plan/current?scenario_id=${encodeURIComponent(scenarioId)}`
    : '/api/daily-plan/current';
  const planRes = await fetchJson<any>(baseUrl, planPath, {}, 12000).catch(() => null);

  const planStatusRaw = String(planRes?.status || 'UNSCHEDULED').toUpperCase();
  const planStatus: 'UNSCHEDULED' | 'CONFIRMED' | 'STALE' =
    planStatusRaw === 'CONFIRMED'
      ? 'CONFIRMED'
      : planStatusRaw === 'STALE'
      ? 'STALE'
      : 'UNSCHEDULED';

  const depotArr = todayRes?.depot_lonlat;
  const depot: GeoPoint = {
    name:
      String(planRes?.start_location?.name || '下沙集结点')
        .split('·')
        .pop()
        ?.replace(/（.*$/, '')
        ?.trim() || '下沙集结点',
    longitude: Array.isArray(depotArr) && Number.isFinite(Number(depotArr[0])) ? Number(depotArr[0]) : 120.3638,
    latitude: Array.isArray(depotArr) && Number.isFinite(Number(depotArr[1])) ? Number(depotArr[1]) : 30.3125,
    resolved: true,
  };

  const rawTasks: any[] =
    planStatus === 'CONFIRMED' && Array.isArray(planRes?.tasks) && planRes.tasks.length > 0
      ? planRes.tasks
      : Array.isArray(todayRes?.tasks)
      ? todayRes.tasks
      : [];

  const tasks: WorkerTask[] = rawTasks.map((t, idx) => {
    const lon = Number(t?.lon ?? t?.longitude ?? t?.location?.longitude);
    const lat = Number(t?.lat ?? t?.latitude ?? t?.location?.latitude);
    const roadName = cleanRoadName(t, `巡检点 ${idx + 1}`);
    const execRaw = String(t?.execution_status || t?.worker_status || 'PENDING').toUpperCase();
    const executionStatus: 'PENDING' | 'IN_PROGRESS' | 'COMPLETED' =
      execRaw === 'COMPLETED'
        ? 'COMPLETED'
        : execRaw === 'IN_PROGRESS'
        ? 'IN_PROGRESS'
        : 'PENDING';
    return {
      id: String(t?.task_id || `T${String(idx + 1).padStart(2, '0')}`),
      title: roadName,
      roadName,
      location: {
        name: roadName,
        longitude: Number.isFinite(lon) ? lon : depot.longitude,
        latitude: Number.isFinite(lat) ? lat : depot.latitude,
        resolved: Number.isFinite(lon) && Number.isFinite(lat),
      },
      start: formatHm(t?.planned_start_local || t?.planned_start_utc || t?.earliest || t?.earliest_start, '待排程'),
      end: formatHm(t?.planned_finish_local || t?.planned_finish_utc || t?.latest || t?.latest_finish, '待排程'),
      durationMinutes: Number(t?.service_minutes ?? t?.expected_duration_minutes ?? 30),
      planOrder: Number(t?.plan_order ?? idx + 1),
      workerId: Number(t?.worker_id ?? 1),
      workerLabel: String(t?.worker_label || `${Number(t?.worker_id ?? 1)}号队员`),
      executionStatus,
      plannedRhes: Number.isFinite(Number(t?.arrival_rhes ?? t?.rhes))
        ? Number(t?.arrival_rhes ?? t?.rhes)
        : null,
    };
  });

  tasks.sort((a, b) => a.planOrder - b.planOrder);

  const workerCount = Math.max(
    1,
    Number(planRes?.worker_count || 0),
    ...tasks.map((t) => t.workerId || 1)
  );

  const replayDep: string | null = todayRes?.replay?.departure_utc || null;
  let replayEnv: any = null;
  if (replayDep) {
    replayEnv = await fetchJson<any>(
      baseUrl,
      `/api/environment/at?time_utc=${encodeURIComponent(replayDep)}`,
      {},
      8000
    ).catch(() => null);
  }
  const activeEnv = replayEnv || envRes || {};
  const temp = Number(activeEnv?.temperature_c ?? activeEnv?.temperature);
  const hum = Number(activeEnv?.humidity_pct ?? activeEnv?.humidity);
  const meanRhes = Number(activeEnv?.mean_rhes ?? activeEnv?.rhes);

  const environment: EnvironmentInfo = {
    temperatureC: Number.isFinite(temp) ? temp : null,
    humidityPct: Number.isFinite(hum) ? hum : null,
    meanRhes: Number.isFinite(meanRhes) ? meanRhes : null,
    weatherText: String(activeEnv?.weather || activeEnv?.condition || '晴热'),
    modeLabel: replayDep ? '高温工况' : '实时监测',
    observedAt: formatHm(activeEnv?.observation_time_utc || replayDep || new Date().toISOString()),
  };

  return {
    scenarioId,
    planStatus,
    selectedStrategy: String(planRes?.selected_strategy || 'heatshield_balanced'),
    workerCount,
    depot,
    replayDepartureUtc: replayDep,
    tasks,
    environment,
  };
}

export async function updateTaskStatus(
  baseUrl: string,
  payload: {
    task_id: string;
    status: 'PENDING' | 'IN_PROGRESS' | 'COMPLETED';
    scenario_id?: string | null;
    worker_id?: number;
  }
): Promise<any> {
  return fetchJson<any>(baseUrl, '/api/daily-plan/task-status', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export async function fetchRouteOptions(
  baseUrl: string,
  origin: GeoPoint,
  destination: GeoPoint,
  departureUtc?: string | null
): Promise<RouteOptionsResult> {
  const body: any = {
    origin: [origin.longitude, origin.latitude],
    dest: [destination.longitude, destination.latitude],
    mode: departureUtc ? 'HISTORICAL' : 'NOW',
  };
  if (departureUtc) {
    body.departure_utc = departureUtc;
  }
  const data = await fetchJson<any>(baseUrl, '/api/routes/options', {
    method: 'POST',
    body: JSON.stringify(body),
  }, 20000);

  const keys: Array<'fastest' | 'balanced' | 'low_heat'> = ['fastest', 'balanced', 'low_heat'];
  const labels: Record<'fastest' | 'balanced' | 'low_heat', string> = {
    fastest: '最快路线',
    balanced: '综合推荐',
    low_heat: '低热避晒',
  };

  const fastestExp = Number(data?.fastest?.exposure_rhes_minutes ?? data?.fastest?.total_exposure ?? 0);
  const options: RouteOption[] = [];

  for (const key of keys) {
    const raw = data?.[key];
    if (!raw) continue;
    const exp = Number(raw?.exposure_rhes_minutes ?? raw?.total_exposure ?? 0);
    const savingPct =
      fastestExp > 0 && exp > 0 ? Math.max(0, ((fastestExp - exp) / fastestExp) * 100) : 0;
    options.push({
      key,
      label: labels[key],
      travelMinutes: Number(raw?.travel_minutes ?? raw?.duration_min ?? 0),
      distanceKm: Number(raw?.distance_km ?? (Number(raw?.distance_m || 0) / 1000)),
      meanRhes: Number(raw?.mean_rhes ?? 0),
      peakRhes: Number(raw?.max_rhes ?? raw?.peak_rhes ?? 0),
      exposureRhesMinutes: exp,
      savingPct: Math.round(savingPct * 10) / 10,
      recommended: key === 'low_heat',
      coords: parseCoords(raw?.geometry),
      thermalProfile: Array.isArray(raw?.thermal_profile)
        ? raw.thermal_profile.map((p: any) => ({
            km: Number(p?.km || 0),
            rhes: Number(p?.rhes || 0),
          }))
        : [],
    });
  }

  const lowHeat = options.find((o) => o.key === 'low_heat');
  const recommendedKey: 'fastest' | 'balanced' | 'low_heat' =
    lowHeat && lowHeat.savingPct >= 2.0 ? 'low_heat' : 'balanced';

  options.forEach((o) => {
    o.recommended = o.key === recommendedKey;
  });

  return {
    origin,
    destination,
    options,
    recommendedKey,
    shadeHighlights: Array.isArray(data?.shade_highlights) ? data.shade_highlights : [],
  };
}

export async function submitFieldDistress(
  baseUrl: string,
  payload: {
    worker_id: number;
    worker_label: string;
    task_id?: string | null;
    task_title?: string;
    road_name?: string;
    lon?: number | null;
    lat?: number | null;
    symptom: string;
    scenario_id?: string | null;
  }
): Promise<{ alert: DistressAlert; nearest_station: DistressAlert['nearest_station'] }> {
  return fetchJson<any>(baseUrl, '/api/field/distress', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export async function queryKnowledge(
  baseUrl: string,
  payload: {
    query: string;
    temperature_c?: number | null;
    active_road_names?: string[];
    lon?: number | null;
    lat?: number | null;
    top_k?: number;
  }
): Promise<{ chunks: KnowledgeChunk[] }> {
  return fetchJson<any>(baseUrl, '/api/rag/query', {
    method: 'POST',
    body: JSON.stringify({
      ...payload,
      top_k: payload.top_k ?? 3,
    }),
  });
}

export async function pollEvents(
  baseUrl: string,
  since: number
): Promise<{ latest_seq: number; events: Array<{ seq: number; type: string; payload?: any; [k: string]: any }> }> {
  return fetchJson<any>(baseUrl, `/api/events/poll?since=${since}`, {}, 6000);
}
