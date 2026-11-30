import { api, endpoints, postJson, subscribeRealtimeEvents } from '/shared/api.js?v=desktop-v5';
import { forgetScheduleJobsForScenario } from '/shared/schedule-jobs.js';

const byId = (id) => document.getElementById(id);
const status = byId('demo-state');
const message = byId('demo-message');
const start = byId('demo-start');
const switchBtn = byId('demo-switch-preset');
const exit = byId('demo-exit');
const confirmExit = byId('demo-confirm-exit');
const retry = byId('demo-retry');
const dialog = byId('demo-exit-dialog');
const links = document.querySelectorAll('.portal-actions a');
const presetCards = [...document.querySelectorAll('[data-preset]')];

const PRESET_STREETS = {
  midday_6: ['集结：10号大街', '4号大街（林荫）', '学林街（林荫）', '笃信路（林荫）', '9号大街（干道）', '文溯南路（干道）', '19号大街（干道）'],
  multicrew_10: ['集结：10号大街', '正德路（浓荫）', '新予路（林荫）', '4号大街（林荫）', '学林街（林荫）', '笃信路（林荫）', '9号大街（干道）', '文溯南路（干道）', '19号大街（干道）', '听涛路（曝晒）', '知行路（曝晒）'],
  sunset_6: ['集结：10号大街', '4号大街（15:30+）', '学林街', '笃信路', '9号大街', '文溯南路', '19号大街（日落退温）'],
};

let demoId = null;
let activePreset = null;
let selectedPreset = 'midday_6';
let busy = false;
let known = false;
let showExitOnArrival = new URLSearchParams(location.search).get('exit') === '1';

function setMessage(text, error = false) {
  message.textContent = text;
  message.classList.toggle('is-error', error);
  message.hidden = !text;
}

function renderPresetSelection() {
  for (const card of presetCards) {
    const pid = card.dataset.preset;
    const isSel = pid === selectedPreset;
    const isAct = Boolean(demoId) && pid === activePreset;
    card.classList.toggle('is-selected', isSel);
    card.classList.toggle('is-running', isAct);
    card.setAttribute('aria-checked', String(isSel));
    card.disabled = busy;
  }
  const tagsNode = byId('demo-street-tags');
  if (tagsNode) {
    const tags = PRESET_STREETS[selectedPreset] || PRESET_STREETS.midday_6;
    tagsNode.innerHTML = tags.map((t) => `<span>${t}</span>`).join('');
  }
  if (switchBtn) {
    switchBtn.hidden = !known || !demoId || selectedPreset === activePreset;
    switchBtn.disabled = busy;
  }
}

function render() {
  const active = Boolean(demoId);
  status.textContent = known ? (active ? '演示进行中' : '未开始') : '状态未知';
  status.classList.toggle('is-active', known && active);
  byId('demo-idle-actions').hidden = !known || active;
  byId('demo-active-actions').hidden = !known || !active;
  retry.hidden = known;
  for (const button of [start, exit, confirmExit, retry]) {
    if (button) button.disabled = busy;
  }
  for (const link of links) {
    link.tabIndex = busy ? -1 : 0;
    if (busy) link.setAttribute('aria-disabled', 'true');
    else link.removeAttribute('aria-disabled');
  }
  renderPresetSelection();
}

function updateFrom(payload) {
  if (!payload || typeof payload.task_source !== 'string') {
    throw new Error('Demo state response is missing its task source.');
  }
  if (payload.task_source === 'TODAY_DEMO' && !/^today_demo_\d{8}$/.test(payload.scenario_id || '')) {
    throw new Error('Demo state response is missing its scenario.');
  }
  demoId = payload.task_source === 'TODAY_DEMO' ? payload.scenario_id : null;
  activePreset = demoId ? (payload.demo_preset || 'midday_6') : null;
  if (activePreset && !busy) selectedPreset = activePreset;
  const taskCnt = Array.isArray(payload.tasks) ? payload.tasks.length : 0;
  byId('demo-subtitle').textContent = payload.replay
    ? `已激活：${payload.scenario_name || '下沙道路巡检'}（${taskCnt} 站 · 历史天气 ${payload.replay.date} ${payload.shift_start || ''}–${payload.shift_end || ''}）`
    : demoId ? '实时演示已载入。退出后可开始历史演示。' : '选择一套典型户外高温巡检工况，一键载入真实具名路网任务并推送至调度台与作业端。';
  known = true;
  if (!demoId && dialog.open) dialog.close();
}

async function readStatus() {
  if (busy) return;
  busy = true;
  retry.disabled = true;
  try {
    updateFrom(await api(endpoints.todayTasks, { cache: 'no-store' }, 10000));
    if (message.classList.contains('is-error')) setMessage('');
    if (showExitOnArrival && demoId && !dialog.open) dialog.showModal();
    showExitOnArrival = false;
  } catch {
    known = false;
    if (dialog.open) dialog.close();
    setMessage('暂时无法获取演示状态，请重试。', true);
  } finally {
    busy = false;
    render();
  }
}

function clearDemoDrafts(scenarioId) {
  for (const key of ['heatshield-task-durations-v1', 'heatshield-task-window-v1']) {
    try {
      const value = JSON.parse(sessionStorage.getItem(key));
      if (value?.scenarioId === scenarioId) sessionStorage.removeItem(key);
      sessionStorage.removeItem(`${key}:${scenarioId}`);
    } catch { /* optional storage */ }
  }
  try {
    const key = 'heatshield-supervisor-drafts-v1';
    const value = JSON.parse(sessionStorage.getItem(key));
    if (value?.groups && Object.hasOwn(value.groups, scenarioId)) {
      delete value.groups[scenarioId];
      sessionStorage.setItem(key, JSON.stringify(value));
    }
  } catch { /* optional storage */ }
}

async function activatePreset(presetId) {
  if (busy || !known) return;
  const previousId = demoId;
  busy = true;
  render();
  setMessage('正在载入所选工况任务…');
  try {
    const endpoint = `${endpoints.loadTodayDemoTasks}?weather=replay&preset=${encodeURIComponent(presetId)}`;
    const payload = await postJson(endpoint, {}, 12000);
    if (previousId) {
      forgetScheduleJobsForScenario(previousId);
      clearDemoDrafts(previousId);
    }
    selectedPreset = payload?.demo_preset || presetId;
    updateFrom(payload);
    setMessage(`已激活「${payload?.scenario_name || presetId}」，可前往调度台比较方案。`);
  } catch (error) {
    if (error.code === 'SCHEDULE_BUSY') {
      setMessage('调度正在计算，请在调度台结束计算后重试。', true);
    } else {
      known = false;
      setMessage('场景载入未确认，请重新检查演示状态。', true);
    }
  } finally {
    busy = false;
    render();
  }
}

async function exitDemo() {
  if (busy || !known || !demoId) return;
  const previousId = demoId;
  busy = true;
  if (dialog.open) dialog.close();
  render();
  setMessage('正在退出演示…');
  try {
    const payload = await postJson(endpoints.exitTodayDemoTasks, {}, 10000);
    if (!['CLEARED', 'ALREADY_NORMAL'].includes(payload?.demo_exit?.status)) {
      throw new Error('Demo exit response is incomplete.');
    }
    updateFrom(payload);
    forgetScheduleJobsForScenario(previousId);
    clearDemoDrafts(previousId);
    if (new URLSearchParams(location.search).has('exit')) history.replaceState(null, '', '/demo/');
    setMessage('已退出演示');
  } catch (error) {
    if (error.code === 'SCHEDULE_BUSY') {
      setMessage('调度正在计算，请在调度台结束计算后重试。', true);
    } else {
      known = false;
      setMessage('操作未确认，请重新检查演示状态。', true);
    }
  } finally {
    busy = false;
    render();
  }
}

for (const card of presetCards) {
  card.addEventListener('click', () => {
    if (busy) return;
    selectedPreset = card.dataset.preset || 'midday_6';
    renderPresetSelection();
  });
}

start.addEventListener('click', () => { void activatePreset(selectedPreset); });
switchBtn?.addEventListener('click', () => { void activatePreset(selectedPreset); });
exit.addEventListener('click', () => dialog.showModal());
confirmExit.addEventListener('click', () => { void exitDemo(); });
retry.addEventListener('click', () => { void readStatus(); });
subscribeRealtimeEvents((evt) => {
  if (evt?.type === 'DEMO_CHANGED' && !busy) void readStatus();
});

render();
void readStatus();
