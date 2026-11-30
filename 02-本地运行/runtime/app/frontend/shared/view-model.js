import {
  actionLabel, heatLevel, localDate, localTime, routeLabel, routeMetric,
  safeName, sourceLabel, statusLabel, statusTone, utcLocalTime, weatherLabel, finiteNumber,
} from './formatters.js';
import { aggregateTaskSource, taskSourceOf } from './task-provenance.js';

function taskLocation(raw, fallback = '地点待确认') {
  const lon = finiteNumber(raw?.lon ?? raw?.longitude ?? raw?.location?.longitude);
  const lat = finiteNumber(raw?.lat ?? raw?.latitude ?? raw?.location?.latitude);
  const candidates = [
    raw?.road_name, raw?.location?.name, raw?.place_name, raw?.poi_name,
    raw?.address, raw?.location?.address,
  ];
  const name = candidates.map(publicPlaceName).find(Boolean)
    || (raw?.location_source === 'MAP' ? '地图选定位置' : fallback);
  return {
    name: safeName(name, fallback),
    longitude: Number.isFinite(lon) ? lon : null,
    latitude: Number.isFinite(lat) ? lat : null,
    resolved: raw?.location_resolved !== false && Number.isFinite(lon) && Number.isFinite(lat) && Math.abs(lon) <= 180 && Math.abs(lat) <= 90,
  };
}

function publicPlaceName(value) {
  const name = String(value || '').trim();
  if (!name || /^(?:\(?unnamed road\b|road_id\b|segment_id\b|task_id\b)/i.test(name)) return '';
  if (/(?:^|\s)[a-f0-9]{8,}[_-][a-z0-9_-]+\b/i.test(name)
      || /^[a-f0-9]{8}-[a-f0-9-]{27}$/i.test(name)
      || /^(?:road|segment|task)[_-][a-z0-9_-]{5,}$/i.test(name)) return '';
  return name;
}

export function taskDisplayName(raw, index = 0) {
  const internalIds = new Set([raw?.task_id, raw?.road_id, raw?.segment_id]
    .filter(Boolean).map((value) => String(value).trim().toLowerCase()));
  const containsInternalRoadId = (name) => /(?:^|[\s（(·])[a-f0-9]{8,}[_-][a-z0-9_-]+\b/i.test(name)
    || /[（(]\s*[a-f0-9]{8}-[a-f0-9-]{27}\s*[）)]/i.test(name);
  const taskNumber = String(raw?.task_id || '').match(/^(?:T|TMP)(\d+)$/i)?.[1];
  const fallback = `任务点 ${String(taskNumber || index + 1).padStart(2, '0')}`;
  const candidates = [
    raw?.road_name, raw?.location?.name, raw?.place_name, raw?.poi_name,
    raw?.address, raw?.location?.address, raw?.title, raw?.task_name,
  ];
  return candidates.map(publicPlaceName)
    .find((name) => name && !internalIds.has(name.toLowerCase()) && !containsInternalRoadId(name)) || fallback;
}

export function workerEnvironmentVM(raw, heatMean = null) {
  const temperature = finiteNumber(raw?.temperature_c ?? raw?.temperature);
  const humidity = finiteNumber(raw?.humidity_pct ?? raw?.humidity);
  const currentHeat = finiteNumber(heatMean ?? raw?.rhes ?? raw?.mean_rhes);
  const level = heatLevel(currentHeat);
  const fieldStatus = raw?.rhes_input_field_status || {};
  const requiredFields = ['temperature_c', 'humidity_pct', 'wind_speed_ms', 'solar_radiation_wm2'];
  const input = raw?.rhes_input || raw || {};
  const completeRequiredFields = requiredFields.filter((key) => finiteNumber(input[key]) !== null).length;
  const sourceName = (value) => {
    const name = String(value || '').toUpperCase();
    if (name.startsWith('AMAP') || name.includes('GAODE')) return '高德天气';
    if (name.includes('OPEN_METEO')) return 'Open-Meteo';
    return '数据来源待确认';
  };
  const fieldLabels = {
    temperature_c: '温度', humidity_pct: '湿度', wind_speed_ms: '风速',
    solar_radiation_wm2: '太阳辐射',
  };
  const fieldSourceSummary = Object.entries(fieldStatus)
    .filter(([key]) => fieldLabels[key])
    .map(([key, value]) => `${fieldLabels[key]}：${sourceName(value)}`).join('；');
  const freshness = raw?.is_cached === true || raw?.status === 'CACHED' ? 'CACHED'
    : raw?.is_stale === true ? 'STALE' : raw?.live === true ? 'LIVE' : 'UNKNOWN';
  const rawAgeSeconds = raw?.age_seconds;
  const ageSeconds = rawAgeSeconds != null && rawAgeSeconds !== ''
    && Number.isFinite(Number(rawAgeSeconds)) ? Number(rawAgeSeconds) : null;
  return {
    available: Boolean(raw) && raw.status !== 'ERROR',
    city: '杭州',
    weather: weatherLabel(raw?.weather || raw?.condition || raw?.text || raw?.weather_condition?.value),
    temperature: temperature !== null ? `${temperature.toFixed(1)}°C` : '—',
    humidity: humidity !== null ? `${Math.round(humidity)}%` : '—',
    heat: level.key === 'unknown' ? '暂无评分' : level.label,
    heatKey: level.key,
    heatValue: currentHeat != null && Number.isFinite(Number(currentHeat)) ? Number(currentHeat) : null,
    observedAt: utcLocalTime(raw?.observation_time_utc || raw?.observed_at),
    retrievedAt: utcLocalTime(raw?.retrieved_at_utc),
    validTime: utcLocalTime(raw?.temporal_context?.departure || raw?.valid_time || raw?.requested_time_utc),
    freshness,
    ageSeconds,
    completeRequiredFields,
    requiredFieldCount: requiredFields.length,
    fieldSourceSummary,
    source: sourceLabel(raw?.source),
    status: statusLabel(raw?.status),
    tone: statusTone(raw?.status),
  };
}

export function workerTaskVM(raw, index = 0) {
  const location = taskLocation(raw, `任务地点 ${index + 1}`);
  const start = raw?.earliest || raw?.earliest_start;
  const end = raw?.latest || raw?.latest_finish;
  return {
    id: String(raw?.task_id || `T${String(index + 1).padStart(2, '0')}`),
    title: safeName(taskDisplayName(raw, index), `任务地点 ${index + 1}`),
    location,
    schedule: `${localTime(start, '时间待定')}–${localTime(end, '时间待定')}`,
    start: localTime(start, '时间待定'),
    end: localTime(end, '时间待定'),
    duration: raw?.service_minutes ?? raw?.expected_duration_minutes,
    status: actionLabel(raw?.status),
    priority: raw?.priority,
    raw,
  };
}

export function routeOptionVM(key, raw, recommendedKey = null) {
  const metric = routeMetric(raw);
  return {
    key,
    label: routeLabel(key),
    recommended: key === recommendedKey,
    time: metric.time,
    distance: metric.distance,
    meanHeat: metric.mean,
    peakHeat: metric.peak,
    found: raw?.found !== false,
    geometry: raw?.geometry || null,
    edgeIds: raw?.edge_ids || raw?.edges || [],
    raw,
  };
}

export function workerRouteVM(rawOptions, recommendedKey = null) {
  const keys = ['fastest', 'balanced', 'low_heat'];
  return keys
    .filter((key) => rawOptions?.[key])
    .map((key) => routeOptionVM(key, rawOptions[key], recommendedKey));
}

export function supervisorTaskVM(raw, index = 0) {
  const base = workerTaskVM(raw, index);
  return {
    ...base,
    source: sourceLabel(raw?.source || raw?.provenance?.source),
    hasLocation: base.location.resolved,
    hasForecast: raw?.forecast_available !== false,
    needsAttention: !base.location.resolved || raw?.route_status === 'ERROR',
  };
}

export function supervisorEnvironmentVM(raw, heatMean = null) {
  const base = workerEnvironmentVM(raw, heatMean);
  return {
    ...base,
    trend: raw?.trend || raw?.rhes_trend || '趋势待更新',
    exactHeat: base.heatValue,
  };
}

export function supervisorScheduleVM(raw) {
  const metrics = raw?.metrics || {};
  const completion = metrics.task_completion || {};
  const rows = (raw?.comparison || []).map((item) => ({
    method: item.method || item.algorithm,
    label: scheduleMethodLabel(item.method || item.algorithm),
    completed: item.completed,
    distance: item.distance_km,
    travel: item.travel_minutes,
    exposure: item.total_exposure,
    late: item.total_lateness_minutes,
    raw: item,
  }));
  return {
    available: raw?.status === 'COMPUTED',
    status: raw?.status || 'UNAVAILABLE',
    completed: completion.completed,
    total: completion.total,
    distance: metrics.total_distance_km,
    travel: metrics.total_travel_time_minutes,
    service: metrics.service_time_minutes,
    exposure: metrics.cumulative_rhes_exposure,
    peak: metrics.peak_rhes,
    rows,
    timeline: raw?.timeline || [],
    selected: raw?.heatshield_schedule || null,
    provenance: raw?.provenance || {},
    raw,
  };
}

function scheduleMethodLabel(value) {
  const text = String(value || '').toLowerCase();
  if (text.includes('nearest')) return '就近安排';
  if (text.includes('tsp') || text.includes('distance')) return '最短距离';
  if (text.includes('exposure')) return '低热暴露方案';
  if (text.includes('balanced')) return '综合方案';
  return '方案比较';
}

export function evidenceVM({ current, forecast, dataStatus, cloudStatus, model, build } = {}) {
  return {
    current: current ? {
      source: sourceLabel(current.source),
      status: statusLabel(current.status),
      observedAt: localDate(current.observation_time_utc || current.observed_at),
      weather: weatherLabel(current.weather || current.condition || current.weather_condition?.value),
    } : null,
    forecast: forecast ? {
      available: Boolean(forecast.available),
      source: sourceLabel(forecast.source),
      status: statusLabel(forecast.status || (forecast.available ? 'OK' : 'ERROR')),
      hours: forecast.forecast_hours,
    } : null,
    historical: dataStatus ? {
      status: statusLabel(dataStatus.overall_status || dataStatus.status || dataStatus.historical_status),
      source: sourceLabel(dataStatus.environment?.provider || dataStatus.source || dataStatus.historical_source),
    } : null,
    cloud: cloudStatus ? {
      status: statusLabel(cloudStatus.status),
      components: Object.entries(cloudStatus.components || cloudStatus.services || {
        obs: cloudStatus.obs,
        swr_custom_image: cloudStatus.swr_custom_image,
        modelarts: cloudStatus.modelarts,
        cloud_execution: cloudStatus.cloud_execution,
        frozen_rhes_parity: cloudStatus.frozen_rhes_parity,
        runtime_cloud_connectivity: cloudStatus.runtime_cloud_connectivity,
      }).filter(([, item]) => item)
        .map(([name, item]) => ({ name: cloudComponentLabel(name), status: statusLabel(item?.status || item) })),
    } : null,
    model: model ? { status: '已提供', label: 'RHES 评分模型' } : null,
    build: build ? { status: '已提供', label: '道路与数据版本' } : null,
  };
}

function cloudComponentLabel(value) {
  const text = String(value || '').toLowerCase();
  if (text === 'obs') return 'OBS';
  if (text.includes('modelarts')) return 'ModelArts';
  if (text.includes('swr')) return 'SWR';
  if (text.includes('frozen_rhes')) return 'RHES 云端一致性';
  if (text.includes('cloud_execution')) return '云端执行证据';
  if (text.includes('truth')) return '数据真实性边界';
  return '云端组件';
}

export function taskPlanVM(tasks, sourcePayload) {
  const depot = sourcePayload?.depot_lonlat || [120.375261, 30.298981];
  const date = sourcePayload?.scenario_id
    ? String(sourcePayload.date)
    : String(sourcePayload?.start_utc || '2026-07-20').slice(0, 10);
  const taskSource = aggregateTaskSource(
    tasks.map((task) => task.raw || task),
    sourcePayload?.task_source || sourcePayload?.source || 'SCENARIO',
  );
  const sourceProvenance = sourcePayload?.plan?.provenance
    || sourcePayload?.provenance || { ui: 'Supervisor scheduling', fixture_size: tasks.length };
  return {
    plan_id: sourcePayload?.scenario_id
      ? `${sourcePayload.scenario_id}-daily-plan`
      : `ux-v3-${date}-${tasks.length}`,
    ...(sourcePayload?.scenario_id ? { scenario_id: sourcePayload.scenario_id } : {}),
    date,
    worker_type: sourcePayload?.plan?.worker_type || '现场作业人员',
    worker_count: Math.max(1, Math.min(4, Number(sourcePayload?.worker_count || sourcePayload?.plan?.worker_count || 1) || 1)),
    shift_start: sourcePayload?.shift_start || '08:00',
    shift_end: sourcePayload?.shift_end || '18:00',
    start_location: sourcePayload?.plan?.start_location || {
      longitude: depot[0], latitude: depot[1], name: '作业区域起点',
    },
    end_location: sourcePayload?.plan?.end_location !== undefined ? sourcePayload.plan.end_location : {
      longitude: depot[0], latitude: depot[1], name: '作业区域终点',
    },
    break_constraints: sourcePayload?.plan?.break_constraints
      || { include_rest: false, source: 'NOT_CONFIGURED' },
    source: sourcePayload?.source || 'SCENARIO',
    provenance: { ...sourceProvenance, task_source: taskSource },
    tasks: tasks.map((task, index) => ({
      task_id: task.id,
      title: task.title,
      location: {
        longitude: task.location.longitude,
        latitude: task.location.latitude,
        name: task.location.name,
      },
      earliest_start: task.start || '09:00',
      latest_finish: task.end || '18:00',
      expected_duration_minutes: Number(task.duration) || 20,
      priority: Number(task.priority) || 1,
      workload: task.raw?.workload || '演示任务',
      constraints: task.raw?.constraints || {},
      provenance: {
        ...(task.raw?.provenance || { source: 'SCENARIO', index }),
        task_source: taskSourceOf(task.raw) || taskSource,
      },
    })),
  };
}
