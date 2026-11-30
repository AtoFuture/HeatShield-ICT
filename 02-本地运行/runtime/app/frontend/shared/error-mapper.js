import { HeatShieldApiError } from './api.js?v=desktop-v5';

function technicalText(error) {
  return String(error?.technical || error?.message || '').toLowerCase();
}

export function mapError(error, context = 'general') {
  if (context === 'places') return '暂时无法搜索地点，可使用当前位置或地图选点。';
  if (context === 'rhes') return '热暴露图层暂不可用。';
  if (context === 'forecast') return '暂时无法获取最新预报。';
  if (context === 'plan') return '暂时无法获取最新建议。';
  if (context === 'supervisor' && ['NO_REMAINING_SHIFT', 'TASK_WINDOW_INFEASIBLE'].includes(error?.code)) {
    return '今日剩余班次时间不足，无法生成可行安排。系统不会自动将任务改到明天。';
  }
  const text = technicalText(error);
  if (context === 'route') {
    if (text.includes('outside the modelled network') || text.includes('tolerance is')) {
      const snap = text.match(/origin is ([\d.]+) m and dest is ([\d.]+) m from the nearest (?:road|routable network node); the tolerance is ([\d.]+) m/);
      if (snap) {
        const [, origin, destination, tolerance] = snap;
        return `选点距可规划路网节点：起点 ${origin} m、终点 ${destination} m；允许范围 ${tolerance} m。底图道路不一定属于模型路网，请在路网覆盖区域内靠近路口选点。`;
      }
      return '选点距离可规划路网节点较远。底图道路不一定属于模型路网，请在路网覆盖区域内靠近路口重新选择起点或终点。';
    }
    if (text.includes('同一个节点') || text.includes('没有任何路径')) {
      return '起点和终点太近，请重新选择其中一个位置。';
    }
    return '暂时无法计算路线，请稍后重试。';
  }
  const isNetwork = error?.offline || text.includes('network') || text.includes('failed to fetch');
  if (isNetwork) {
    return context === 'supervisor'
      ? 'HeatShield服务暂不可用，请检查服务状态后重试。'
      : '暂时无法获取最新天气，请稍后重试。';
  }
  if (text.includes('forecast') || text.includes('hourly')) {
    return context === 'supervisor'
      ? '最新预报暂不可用，调度仍可查看已有任务与地图。'
      : '暂时无法生成最新建议，你仍可查看任务和地图。';
  }
  if (text.includes('location') || text.includes('geolocation') || text.includes('permission')) {
    return '当前无法获取位置，可搜索地点或地图选点。';
  }
  if (context === 'route' || text.includes('route') || text.includes('node') || text.includes('path')) {
    return '暂时无法计算路线，请稍后重试。';
  }
  if (error instanceof HeatShieldApiError && error.status >= 500) {
    return context === 'supervisor'
      ? 'HeatShield服务暂不可用，请稍后重试。'
      : 'HeatShield服务暂不可用，请稍后重试。';
  }
  if (context === 'supervisor') return '数据暂时不可用，请稍后重试。';
  return '暂时无法完成这项操作，请稍后重试。';
}

export function mapScheduleError(error) {
  const code = String(error?.code || error?.payload?.detail?.code
    || error?.payload?.detail?.state || error?.payload?.code || '').toUpperCase();
  if (code === 'NO_TASKS') return '今天还没有任务。';
  if (code === 'MISSING_START_TIME') return '没有可用于今日剩余班次的预报时段。请刷新逐小时预报并确认覆盖今天的班次；系统不会自动将安排顺延到明天。';
  if (code === 'INVALID_START_TIME') return '调度开始时间不能早于当前时间。';
  if (code === 'FORECAST_UNAVAILABLE') return '当前预报暂不可用，无法生成安排。';
  if (code === 'FORECAST_COVERAGE_INSUFFICIENT') return '当前逐小时预报没有覆盖完整任务时段，请刷新预报或调整任务时段。';
  if (code === 'TIMEOUT') return '生成安排超时，请重试。';
  if (code === 'NETWORK' || code === 'BACKEND_UNREACHABLE' || error?.offline) {
    return 'HeatShield服务暂不可用，请稍后重试。';
  }
  if (code === 'SCHEDULE_BUSY') return '已有安排正在生成，请稍后重试。';
  if (code === 'NO_REMAINING_SHIFT' || code === 'TASK_WINDOW_INFEASIBLE') {
    return mapError({ ...error, code }, 'supervisor');
  }
  return '生成安排失败，请稍后重试。';
}

export function mapEmpty(kind, context = 'general') {
  const messages = {
    tasks: '今天还没有可查看的任务。',
    forecast: '暂时无法获取最新预报。',
    route: '尚未选择路线。',
    reminders: '暂无需要提醒的事项。',
    evidence: context === 'supervisor' ? '暂无可展开的依据。' : '暂无可查看的依据。',
  };
  return messages[kind] || '暂无内容。';
}
