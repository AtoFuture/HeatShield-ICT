const PRESERVABLE_NORMAL_SOURCES = new Set(['REAL', 'TEMPORARY']);

export function taskSourceOf(task) {
  const value = task?.task_source || task?.provenance?.task_source || task?.source;
  return typeof value === 'string' && value.trim() ? value.trim().toUpperCase() : null;
}

export function mergeTasksAfterDemoExit(normalPayload, previousNormalPayload, activeTasks = []) {
  const merged = new Map();
  const add = (task, preserveOnly = false) => {
    const taskId = String(task?.task_id || task?.id || '').trim();
    if (!taskId) return;
    const source = taskSourceOf(task);
    if (preserveOnly && !PRESERVABLE_NORMAL_SOURCES.has(source)) return;
    if (!merged.has(taskId)) merged.set(taskId, task);
  };

  for (const task of normalPayload?.tasks || []) add(task);
  for (const task of previousNormalPayload?.tasks || []) add(task, true);
  for (const task of activeTasks || []) add(task, true);
  return [...merged.values()];
}

export function aggregateTaskSource(tasks, fallback = 'UNKNOWN') {
  const sources = [...new Set((tasks || []).map(taskSourceOf).filter(Boolean))].sort();
  return sources.length ? sources.join('+') : fallback;
}
