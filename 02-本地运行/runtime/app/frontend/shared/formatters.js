const ROUTE_LABELS = Object.freeze({
  fastest: '最快',
  balanced: '综合',
  low_heat: '热暴露较低',
});

export function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>'"]/g, (char) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;',
  }[char]));
}

export function number(value, digits = 0, fallback = '—') {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed.toFixed(digits) : fallback;
}

export function integer(value, fallback = '—') {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? String(Math.round(parsed)) : fallback;
}

export function minutes(value, fallback = '—') {
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return fallback;
  return `${parsed < 10 && !Number.isInteger(parsed) ? parsed.toFixed(1) : Math.round(parsed)}分钟`;
}

export function distance(value, fallback = '—') {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? `${parsed.toFixed(2)} km` : fallback;
}

export function localTime(value, fallback = '—') {
  if (!value) return fallback;
  const raw = String(value);
  const match = raw.match(/T(\d{2}:\d{2})/);
  if (match) return match[1];
  const clock = raw.match(/(\d{1,2}:\d{2})/);
  return clock ? clock[1].padStart(5, '0') : raw.slice(0, 16);
}

export function utcLocalTime(value, fallback = '—') {
  if (!value) return fallback;
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return localTime(value, fallback);
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai', hour: '2-digit', minute: '2-digit', hour12: false,
  }).format(parsed);
}

export function localDate(value, fallback = '—') {
  if (!value) return fallback;
  const match = String(value).match(/(\d{4})-(\d{2})-(\d{2})/);
  return match ? `${match[1]}年${Number(match[2])}月${Number(match[3])}日` : String(value);
}

export function routeLabel(key) {
  return ROUTE_LABELS[key] || '方案';
}

export function routeKeys() {
  return Object.keys(ROUTE_LABELS);
}

export function weatherLabel(raw) {
  const value = String(raw || '').toLowerCase();
  if (value.includes('thunder')) return '雷阵雨';
  if (value.includes('freezing')) return '冻雨';
  if (value.includes('drizzle')) return '毛毛雨';
  if (value.includes('snow')) return '降雪';
  if (value.includes('fog')) return '雾';
  if (value.includes('overcast')) return '阴';
  if (value.includes('rain') || value.includes('雨')) return '有雨';
  if (value.includes('cloud') || value.includes('阴') || value.includes('云')) return '多云';
  if (value.includes('clear') || value.includes('晴')) return '晴';
  if (value.includes('wind') || value.includes('风')) return '有风';
  return raw ? String(raw) : '天气信息不可用';
}

export function finiteNumber(value) {
  if (value == null || typeof value === 'boolean'
      || (typeof value === 'string' && !value.trim())) return null;
  if (typeof value !== 'number' && typeof value !== 'string') return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

export function heatLevel(value) {
  if (value == null || value === '') return { key: 'unknown', label: '暂无评分' };
  const n = Number(value);
  if (!Number.isFinite(n)) return { key: 'unknown', label: '暂无评分' };
  if (n < 35) return { key: 'low', label: '较低' };
  if (n < 55) return { key: 'moderate', label: '中等' };
  if (n < 75) return { key: 'high', label: '较高' };
  return { key: 'very-high', label: '高' };
}

export function sourceLabel(value) {
  const text = String(value || '').toLowerCase();
  if (text.includes('amap') || text.includes('gaode') || text.includes('高德')) return '高德天气';
  if (text.includes('open_meteo') || text.includes('open-meteo')) return 'Open-Meteo';
  if (text.includes('forecast')) return '未来预报';
  if (text.includes('live') || text.includes('weather')) return '当前环境';
  if (text.includes('historical') || text.includes('era5')) return '气象实测场';
  if (text.includes('scenario') || text.includes('simulated')) return '路网工单';
  return value ? '系统数据' : '数据源未说明';
}

export function statusLabel(value) {
  const text = String(value || '').toUpperCase();
  if (text.includes('LIVE') || text === 'OK' || text === 'COMPLETED') return '正常';
  if (text.includes('CACHED')) return '已缓存';
  if (text.includes('FALLBACK')) return '备用数据';
  if (text.includes('ERROR') || text.includes('FAIL') || text.includes('UNAVAILABLE') || text.includes('NOT_AVAILABLE')) return '暂不可用';
  if (text.includes('UNKNOWN')) return '未提供';
  return value ? '已提供' : '未提供';
}

export function statusTone(value) {
  const text = String(value || '').toUpperCase();
  if (text.includes('ERROR') || text.includes('FAIL')) return 'danger';
  if (text.includes('FALLBACK') || text.includes('WARN') || text.includes('PARTIAL')) return 'warning';
  if (text.includes('LIVE') || text === 'OK' || text === 'COMPLETED') return 'success';
  return '';
}

export function elapsedTimeLabel(seconds) {
  if (seconds == null || seconds === '') return null;
  const value = Number(seconds);
  if (!Number.isFinite(value) || value < 0) return null;
  if (value < 60) return '不足1分钟';
  if (value < 3600) return `${Math.floor(value / 60)}分钟`;
  if (value < 86400) return `${Math.floor(value / 3600)}小时`;
  return `${Math.floor(value / 86400)}天`;
}

export function freshnessAgeSeconds(retrievedAt, nowMs = Date.now()) {
  const retrievedMs = Date.parse(retrievedAt || '');
  if (!Number.isFinite(retrievedMs) || !Number.isFinite(nowMs)) return null;
  return Math.max(0, (nowMs - retrievedMs) / 1000);
}

export function freshnessLabel(status, ageSeconds) {
  const text = String(status || '').toUpperCase();
  const label = text.includes('CACHED') ? '缓存副本'
    : text.includes('STALE') ? '数据可能过期'
      : text.includes('FALLBACK') ? '备用数据'
        : text.includes('LIVE') || text === 'OK' ? '来源最新数据'
          : text.includes('ERROR') || text.includes('UNAVAILABLE') ? '最新数据不可用'
            : '更新时间未知';
  const age = elapsedTimeLabel(ageSeconds);
  return age ? `${label} · ${age}前取得` : label;
}

export function routeMetric(route) {
  return {
    time: route?.travel_minutes ?? route?.duration_minutes,
    distance: route?.distance_km,
    mean: route?.mean_rhes,
    peak: route?.max_rhes ?? route?.peak_rhes ?? route?.max_segment_rhes,
  };
}

export function routeResultsClose(routes) {
  const values = routes.map((route) => routeMetric(route));
  const times = values.map((v) => Number(v.time)).filter(Number.isFinite);
  const distances = values.map((v) => Number(v.distance)).filter(Number.isFinite);
  const means = values.map((v) => Number(v.mean)).filter(Number.isFinite);
  const close = (list, ratio = 0.05) => {
    if (list.length < 2) return true;
    const low = Math.min(...list);
    const high = Math.max(...list);
    return low > 0 && (high - low) / low <= ratio;
  };
  return close(times) && close(distances) && (means.length < 2 || close(means, 0.08));
}

export function actionLabel(status) {
  const value = String(status || '').toUpperCase();
  if (value.includes('DONE') || value.includes('COMPLETE')) return '已完成';
  if (value.includes('PROGRESS')) return '进行中';
  if (value.includes('CANCEL')) return '已取消';
  return '待处理';
}

export function safeName(value, fallback = '未命名地点') {
  const text = String(value || '').trim();
  return text || fallback;
}

export function relativeChange(value, digits = 1) {
  const n = Number(value);
  if (!Number.isFinite(n)) return '—';
  const sign = n > 0 ? '+' : '';
  return `${sign}${n.toFixed(digits)}%`;
}

/** Short operational status for the main UI. Full provenance lives in data details. */
export function weatherStatus(value) {
  const status = String(value || '').toUpperCase();
  if (status.includes('STALE')) return '待更新';
  if (status.includes('FALLBACK')) return '备用数据';
  if (status.includes('CACHED')) return '已缓存';
  if (status.includes('LIVE') || status === 'OK') return '已更新';
  return '待更新';
}
