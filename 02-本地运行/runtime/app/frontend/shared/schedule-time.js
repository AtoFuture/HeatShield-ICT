// Explicit Shanghai schedule time; never roll today's work into tomorrow.
export function shanghaiClock(now = new Date()) {
  return new Date(now.getTime() + 8 * 3600000).toISOString().slice(0, 16);
}

export function defaultScheduleStart(forecast, now = new Date(), requestedDate = null, minimumStart = '08:00', currentEnvironment = null) {
  const current = shanghaiClock(now);
  const date = requestedDate || current.slice(0, 10);
  const earliest = `${date}T${minimumStart}`;
  const soon = new Date(Math.ceil((now.getTime() + 5 * 60000) / 300000) * 300000);
  const soonLocal = shanghaiClock(soon);
  if (currentEnvironment?.heat_basis === 'CURRENT_DERIVED'
      && soonLocal.startsWith(date) && soonLocal >= earliest) return soonLocal.slice(11);
  return (forecast?.forecast || [])
    .map((row) => shanghaiClock(new Date(row.timestamp_utc)))
    .filter((value) => value.startsWith(date) && value >= earliest
      && new Date(`${value}:00+08:00`).getTime() >= now.getTime())
    .sort()[0]?.slice(11) || '';
}

export function applyScheduleStart(plan, selected, forecast, now = new Date(), currentEnvironment = null, replay = null) {
  if (!/^\d{2}:\d{2}$/.test(selected || '')) {
    const error = new Error('请选择今日可用的调度开始时间；如果没有可选时段，请刷新逐小时预报并核对班次时间。');
    error.code = 'MISSING_START_TIME';
    throw error;
  }
  const start = new Date(`${plan.date}T${selected}:00+08:00`).getTime();
  const finish = new Date(`${plan.date}T${plan.shift_end}:00+08:00`).getTime();
  if (plan.date !== shanghaiClock(now).slice(0, 10) || !Number.isFinite(start) || (!replay && start < now.getTime())) {
    const error = new Error('今日调度开始时间不得早于当前实际时间，请重新选择。');
    error.code = 'INVALID_START_TIME';
    throw error;
  }
  if (plan.shift_start && selected < plan.shift_start) {
    const error = new Error(`调度开始时间不得早于班次开始时间 ${plan.shift_start}。`);
    error.code = 'INVALID_START_TIME';
    throw error;
  }
  if (start >= finish) {
    const error = new Error('今日剩余班次不足，请明确调整任务；不会自动改为明天。');
    error.code = 'NO_REMAINING_SHIFT';
    throw error;
  }
  if (!replay) {
    const hours = new Set((forecast?.forecast || []).map((row) => new Date(row.timestamp_utc).getTime()));
    const currentHour = Math.floor(now.getTime() / 3600000) * 3600000;
    const supportsCurrentStart = start <= now.getTime() + 15 * 60000
      && currentEnvironment?.heat_basis === 'CURRENT_DERIVED';
    if (!forecast?.available || !forecast?.rhes_compatible) {
      const error = new Error('逐小时预报不可用，暂时无法排程。');
      error.code = 'FORECAST_UNAVAILABLE';
      throw error;
    }
    for (let hour = Math.floor(start / 3600000) * 3600000; hour <= finish; hour += 3600000) {
      if (!hours.has(hour) && !(supportsCurrentStart && hour === currentHour)) {
        const error = new Error('班次超出预报覆盖范围，请调整时段或刷新预报。');
        error.code = 'FORECAST_COVERAGE_INSUFFICIENT';
        throw error;
      }
    }
  }
  const tasks = plan.tasks.map((task) => {
    const earliest = task.earliest_start < selected ? selected : task.earliest_start;
    if (earliest >= task.latest_finish || task.latest_finish > plan.shift_end
      || task.expected_duration_minutes > (new Date(`${plan.date}T${task.latest_finish}:00+08:00`).getTime()
        - new Date(`${plan.date}T${earliest}:00+08:00`).getTime()) / 60000) {
      const error = new Error(`任务 ${task.task_id} 的剩余时间窗不足，请明确调整任务。`);
      error.code = 'TASK_WINDOW_INFEASIBLE';
      throw error;
    }
    return { ...task, earliest_start: earliest };
  });
  return { ...plan, shift_start: selected, tasks };
}
