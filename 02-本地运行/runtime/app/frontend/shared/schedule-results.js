// Scheduler timelines carry per-task soft-window lateness. Missing or
// unreachable task rows are not counted as on-time.
export function countOnTimeTasks(timeline) {
  if (!Array.isArray(timeline)) return 0;
  return timeline.filter((event) => {
    if (!event?.task_id || String(event.status || '').toLowerCase() !== 'done') return false;
    const lateness = Number(event.lateness_minutes);
    return Number.isFinite(lateness) && lateness <= 0;
  }).length;
}
