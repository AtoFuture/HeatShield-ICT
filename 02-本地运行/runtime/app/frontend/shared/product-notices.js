function numeric(value) {
  if (value == null || typeof value === 'boolean'
      || (typeof value === 'string' && !value.trim())
      || !['number', 'string'].includes(typeof value)) return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

export function scheduleTaskIssues(variant, tasks = []) {
  if (!variant) return [];
  const completed = new Set((variant.completed || []).map(String));
  return tasks.flatMap((task, index) => {
    const id = String(task.id ?? task.task_id ?? '');
    const event = (variant.timeline || []).find((item) => String(item.task_id) === id);
    const latenessMinutes = numeric(event?.lateness_minutes);
    const done = completed.has(id) && String(event?.status || '').toLowerCase() === 'done';
    const reason = !done ? completed.has(id) && !event ? '时间线缺失' : '未完成'
      : latenessMinutes === null ? '时限信息缺失' : latenessMinutes > 0 ? '预计超时' : '';
    return reason ? [{
      id, title: task.title || task.task_name || `任务点 ${index + 1}`, reason,
      finishUtc: event?.departure_utc || null,
      deadline: task.raw?.latest_finish || task.raw?.latest || task.end || task.latest_finish || task.latest || null,
      latenessMinutes,
    }] : [];
  });
}

function clockMinutes(value) {
  const match = String(value || '').match(/^(\d{2}):(\d{2})$/);
  if (!match || Number(match[1]) > 23 || Number(match[2]) > 59) return null;
  return Number(match[1]) * 60 + Number(match[2]);
}

export function serviceWindowConstraint(tasks = [], start, end) {
  const from = clockMinutes(start), to = clockMinutes(end);
  if (from === null || to === null || to <= from || !tasks.length) return null;
  const values = tasks.map((task) => numeric(task.duration ?? task.service_minutes ?? task.expected_duration_minutes));
  const deadlines = tasks.map((task) => clockMinutes(task.end || task.latest_finish || task.latest));
  if (values.some((value) => value === null || value <= 0)
      || deadlines.some((deadline) => deadline === null || deadline > to)) return null;
  const serviceMinutes = values.reduce((sum, value) => sum + value, 0);
  return serviceMinutes > to - from ? { serviceMinutes, windowMinutes: to - from } : null;
}

export function confirmedPlanKey(plan) {
  if (!plan) return null;
  return JSON.stringify([plan.schedule_run_id, plan.selected_strategy, plan.date,
    (plan.tasks || []).map((task) => [task.task_id, task.order, task.planned_start,
      task.planned_finish, task.planned_start_utc, task.planned_finish_utc, task.duration_minutes,
      task.lon, task.lat, task.location_name])]);
}

export function workerPlanNotice(status, changed = false) {
  if (status === 'STALE') return '任务有变，请等主管重新下发。';
  if (status === 'UNAVAILABLE') return '安排暂不可用，请联系主管。';
  return status === 'CONFIRMED' && changed
    ? '主管已更新安排，请核对任务时间。' : '';
}

export function publicBaselineInfo(...payloads) {
  const payload = payloads.find((item) => item?.runtime_profile === 'public_baseline_v1');
  return {
    enabled: Boolean(payload),
    label: payload ? '公开数据基线' : '',
    detail: payload ? '热暴露估算综合公开气象、城市形态与二维树冠覆盖数据。灰色道路暂无评分。' : '',
    runtimeProfile: payload?.runtime_profile || null,
  };
}
