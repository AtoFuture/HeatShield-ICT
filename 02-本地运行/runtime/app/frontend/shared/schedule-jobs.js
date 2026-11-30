import { api, endpoints, HeatShieldApiError, postJson } from './api.js?v=desktop-v5';

const STORAGE = 'heatshield-pending-schedule-v1';
const COMPLETED_STORAGE = 'heatshield-completed-schedule-v1';
const TERMINAL = new Set(['SUCCEEDED', 'PARTIAL', 'FAILED', 'CANCELLED']);
const pause = (ms) => new Promise((resolve) => window.setTimeout(resolve, ms));

function readSavedJob(key, maxAge, timestamp = 'savedAt') {
  try {
    const value = JSON.parse(sessionStorage.getItem(key));
    if (!value || !/^[A-Za-z0-9_-]{16,80}$/.test(value.id)
        || !Number.isFinite(value[timestamp]) || Date.now() - value[timestamp] > maxAge) {
      sessionStorage.removeItem(key);
      return null;
    }
    return value;
  } catch { return null; }
}

export function pendingScheduleJob() { return readSavedJob(STORAGE, 3600000); }
export function completedScheduleJob() { return readSavedJob(COMPLETED_STORAGE, 1800000, 'completedAt'); }

export function forgetCompletedScheduleJob(id) {
  try {
    if (!id || completedScheduleJob()?.id === id) sessionStorage.removeItem(COMPLETED_STORAGE);
  } catch { /* storage optional */ }
}

export function forgetScheduleJobsForScenario(scenarioId) {
  if (!scenarioId) return;
  try {
    if (pendingScheduleJob()?.scenarioId === scenarioId) sessionStorage.removeItem(STORAGE);
    if (completedScheduleJob()?.scenarioId === scenarioId) sessionStorage.removeItem(COMPLETED_STORAGE);
  } catch { /* storage optional */ }
}

export function saveScheduleSelection(id, method) {
  const saved = completedScheduleJob();
  if (saved?.id !== id) return;
  try { sessionStorage.setItem(COMPLETED_STORAGE, JSON.stringify({ ...saved, selectedMethod: method })); }
  catch { /* storage optional */ }
}

function forget(id) {
  try { if (pendingScheduleJob()?.id === id) sessionStorage.removeItem(STORAGE); } catch { /* storage optional */ }
}

function finish(saved, job) {
  if (!TERMINAL.has(job.status)) return;
  if (job.status === 'SUCCEEDED' || job.status === 'PARTIAL') {
    // Keep only the reference and input context. Reload must fetch the actual
    // result again; server expiry/restart is authoritative.
    try {
      sessionStorage.setItem(COMPLETED_STORAGE, JSON.stringify({
        ...saved, completedAt: saved.completedAt || Date.now(),
      }));
    } catch { /* storage optional */ }
  }
  forget(saved.id);
}

export async function watchScheduleJob(saved, onProgress) {
  let consecutiveFailures = 0;
  let polls = 0;
  const deadline = Date.now() + 15 * 60000;
  while (Date.now() < deadline) {
    let job;
    try {
      job = await api(`${endpoints.scheduleJobs}/${encodeURIComponent(saved.id)}`, {}, 10000);
      consecutiveFailures = 0;
    } catch (error) {
      if (error.status === 404) { forget(saved.id); forgetCompletedScheduleJob(saved.id); throw error; }
      if (++consecutiveFailures >= 3 || (error.status && error.status < 500)) throw error;
      onProgress?.({ job_id: saved.id, status: 'RECONNECTING', completed_methods: [] });
      await pause(2000 * consecutiveFailures);
      continue;
    }
    finish(saved, job);
    onProgress?.(job);
    if (TERMINAL.has(job.status)) {
      if (job.status === 'SUCCEEDED' || job.status === 'PARTIAL') return job.result;
      const detail = job.error?.detail;
      throw new HeatShieldApiError(job.status === 'CANCELLED' ? '本次计算已取消。'
        : typeof detail === 'string' ? detail : detail?.message || '调度计算失败，请重试。', {
        status: job.error?.status || 0,
        code: job.status === 'CANCELLED' ? 'CANCELLED' : detail?.code || 'SCHEDULE_FAILED',
      });
    }
    polls += 1;
    const waitMs = document.hidden ? 4000 : (polls <= 6 ? 220 : polls <= 16 ? 450 : 1000);
    await pause(waitMs);
  }
  throw new HeatShieldApiError('暂时停止等待。可继续查看本次计算，不必重复提交。', { code: 'JOB_WAIT_PAUSED' });
}

export async function startScheduleJob(payload, context, onProgress) {
  const saved = { id: crypto.randomUUID(), savedAt: Date.now(), ...context };
  forgetCompletedScheduleJob();
  try { sessionStorage.setItem(STORAGE, JSON.stringify(saved)); } catch { /* still works without reload recovery */ }
  onProgress?.({ job_id: saved.id, status: 'SUBMITTING', completed_methods: [] });
  try {
    const job = await api(endpoints.scheduleJobs, {
      method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Request-ID': saved.id },
      body: JSON.stringify(payload),
    }, 15000);
    onProgress?.(job);
  } catch (error) {
    // An ambiguous transport failure must never submit the expensive work twice.
    // Poll the same request ID; the server either has it or explicitly returns 404.
    if (error.status) { forget(saved.id); throw error; }
  }
  return watchScheduleJob(saved, onProgress);
}

export async function cancelScheduleJob(id) {
  try {
    const job = await postJson(`${endpoints.scheduleJobs}/${encodeURIComponent(id)}/cancel`, {}, 10000);
    const saved = pendingScheduleJob();
    if (saved?.id === id) finish(saved, job);
    return job;
  } catch (error) {
    if (error.status === 404) forget(id);
    throw error;
  }
}
