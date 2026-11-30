export function showScenarioNotice(element, payload, scenarioId, now = new Date()) {
  if (!element) return;
  const query = new URLSearchParams(window.location.search);
  const unavailable = query.get('scenario_unavailable');
  const today = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai',
    year: 'numeric', month: '2-digit', day: '2-digit' }).format(now);
  let message = '';
  if (scenarioId && payload?.scenario_id === scenarioId) {
    const timing = payload.date < today ? '场景已过期 · ' : payload.date > today ? '未来场景 · ' : '';
    message = `${timing}演示任务 · ${payload.date} · 不是真实工单`;
  } else if (unavailable) {
    const label = unavailable === 'expired' ? '场景已过期' : unavailable === 'future' ? '场景日期尚未到达' : '场景不可用';
    message = `${label} · ${query.get('scenario_date') || ''} · 已进入正常入口，未加载该演示任务。`;
  }
  if (!message) return;
  element.textContent = message;
  if (scenarioId && payload?.date !== today) {
    const link = document.createElement('a');
    link.href = window.location.pathname;
    link.textContent = ' 返回正常入口';
    element.append(link);
  }
  element.hidden = false;
}
