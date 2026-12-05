import { api, endpoints, postJson, subscribeRealtimeEvents } from '../shared/api.js?v=desktop-v18';
import { startAntTour } from '../shared/ant-tour.js?v=desktop-v18';
import { loadCloudValidation } from '../shared/cloud-validation.js';
import { applyScheduleStart, defaultScheduleStart } from '../shared/schedule-time.js?v=e7-product-20261105-2';
import { countOnTimeTasks } from '../shared/schedule-results.js';
import { scheduleTaskIssues, serviceWindowConstraint, publicBaselineInfo } from '../shared/product-notices.js?v=e7-product-20261105-2';
import { pendingScheduleJob as savedPendingScheduleJob, completedScheduleJob, forgetCompletedScheduleJob, saveScheduleSelection,
  startScheduleJob, watchScheduleJob, cancelScheduleJob } from '../shared/schedule-jobs.js?v=e6-flow-20261023';
import { mapError, mapScheduleError } from '../shared/error-mapper.js';
import {
  distance, escapeHtml, finiteNumber, freshnessAgeSeconds, freshnessLabel, weatherStatus, integer, localTime, utcLocalTime, minutes, number, safeName, sourceLabel,
} from '../shared/formatters.js';
import {
  bindCitywideTemporalControls, createHeatMap, fitMapToPoints, refreshCitywideViewport, setHeatField, setHeatLayerVisibility, setMapPoints, setMapRoutes,
} from '../shared/map-shared.js?v=desktop-v5';
import {
  supervisorEnvironmentVM, supervisorScheduleVM, supervisorTaskVM, taskDisplayName,
  taskPlanVM,
} from '../shared/view-model.js?v=e7-product-20261105-2';
import { aggregateTaskSource, mergeTasksAfterDemoExit, taskSourceOf } from '../shared/task-provenance.js';

const params = new URLSearchParams(window.location.search);
const explicitScenarioId = params.get('scenario_id');
let scenarioId = explicitScenarioId;
let dailyPlanUrl = scenarioId
  ? `${endpoints.dailyPlan}?scenario_id=${encodeURIComponent(scenarioId)}`
  : endpoints.dailyPlan;

const state = {
  page: 'overview',
  referenceUtc: null,
  currentRaw: null,
  forecast: null,
  environment: supervisorEnvironmentVM(null),
  heatRows: [],
  taskPayload: null,
  tasksRaw: [],
  tasks: [],
  schedule: null,
  scheduleJob: null,
  scheduleWatching: false,
  dailyPlan: { status: 'UNSCHEDULED', plan: null, stale_reason: null },
  dailyPlanNotice: null,
  map: null,
  roadBounds: null,
  heatRoadCount: 0,
  tempLocation: null,
  temporaryTasks: [],
  temporaryTaskScope: null,
  tempPickMode: false,
  tempPickReturnPage: null,
  workerCount: 1,
  workerCountUserSet: false,
  includeRest: false,
  autoScheduleSig: null,
  roadAnalytics: null,
  scrubberSeries: [],
  scrubberPlaying: false,
  scrubberTimer: null,
  scrubberHeatCache: new Map(),
  errors: {},
};
let citywideTemporalControls = null;
let taskUpdatePromise = Promise.resolve(true);
let toastTimer = null;

function showSupervisorToast(text) {
  const node = $('#supervisor-toast');
  if (!node || !text) return;
  if (toastTimer) window.clearTimeout(toastTimer);
  node.textContent = text;
  node.hidden = false;
  toastTimer = window.setTimeout(() => {
    node.hidden = true;
    toastTimer = null;
  }, 4200);
}

const STRATEGY_LABELS = Object.freeze({
  nearest_neighbour: '就近安排',
  tsp_distance: '最短距离',
  heatshield_balanced: '综合方案',
  heatshield_exposure: '低热暴露方案',
});

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];

function currentSnapshotIsHistorical(raw) {
  const classification = [raw?.data_class, raw?.source_class, raw?.mode, raw?.source]
    .filter(Boolean).join(' ').toUpperCase();
  return /HISTORICAL|REPLAY|ERA5/.test(classification);
}

function isReplayActive() {
  return Boolean(state.taskPayload?.replay?.departure_utc);
}

function managementEnvironmentVM(raw, heatMean = null, { allowHistorical = isReplayActive() } = {}) {
  const view = supervisorEnvironmentVM(raw, heatMean);
  if (!view.available || (!allowHistorical && currentSnapshotIsHistorical(raw))) {
    return {
      ...view,
      available: false,
      weather: '最新环境数据暂不可用',
      temperature: '—',
      humidity: '—',
      heat: '最新环境数据暂不可用',
      heatValue: null,
      exactHeat: null,
      trend: '最新环境数据暂不可用',
    };
  }
  if (view.heatValue == null || !Number.isFinite(Number(view.heatValue))) {
    return { ...view, heat: '最新环境数据暂不可用', exactHeat: null, trend: '最新环境数据暂不可用' };
  }
  return view;
}

function supervisorTaskView(raw, index = 0) {
  const view = supervisorTaskVM(raw, index);
  return {
    ...view,
    title: safeName(taskDisplayName(raw, index), view.title),
  };
}

function managementLocationLabel(task) {
  const name = String(task?.location?.name || '地点待确认');
  const internalRoadId = /[a-f0-9]{8,}[_-][a-z0-9_-]+\b|[a-f0-9]{8}-[a-f0-9-]{27}/i.test(name);
  return internalRoadId ? (task?.location?.resolved ? '位置已确认 · 查看地图' : '位置待确认 · 查看地图') : name;
}

function setActiveScenario(id) {
  scenarioId = id || null;
  dailyPlanUrl = scenarioId
    ? `${endpoints.dailyPlan}?scenario_id=${encodeURIComponent(scenarioId)}`
    : endpoints.dailyPlan;
}

function isTodayDemoPayload(payload) {
  return payload?.task_source === 'TODAY_DEMO'
    && payload?.plan?.provenance?.task_source === 'TODAY_DEMO';
}

function renderDemoEntry() {
  const entry = $('#supervisor-demo-entry');
  const exit = $('#supervisor-exit-demo');
  if (entry) entry.hidden = true;
  if (exit) exit.hidden = true;
}

const XIASHA_PATROL_ROADS = Object.freeze([
  { key: '文溯南路', road_name: '文溯南路', title: '道路环境巡检与记录 · 文溯南路', longitude: 120.35385403099694, latitude: 30.307488873888303, road_id: '0a2b646d_00_002', tag: '林荫', core6: true },
  { key: '4号大街', road_name: '4号大街', title: '道路环境巡检与记录 · 4号大街', longitude: 120.35777396479263, latitude: 30.308032642892982, road_id: '84a8496c_00_000', tag: '林荫', core6: true },
  { key: '9号大街', road_name: '9号大街', title: '道路环境巡检与记录 · 9号大街', longitude: 120.34985261790261, latitude: 30.31008931020411, road_id: '7c728ab6_00_001', tag: '林荫', core6: true },
  { key: '笃信路', road_name: '笃信路', title: '道路环境巡检与记录 · 笃信路', longitude: 120.34821234339462, latitude: 30.314368233027924, road_id: '911549be_00_001', tag: '干道', core6: true },
  { key: '19号大街', road_name: '19号大街', title: '道路环境巡检与记录 · 19号大街', longitude: 120.3611229808562, latitude: 30.290472624999843, road_id: 'a0dea48b_00_001', tag: '干道', core6: true },
  { key: '学林街', road_name: '学林街', title: '道路环境巡检与记录 · 学林街', longitude: 120.3706324166811, latitude: 30.317268032639337, road_id: 'ccec4550_00_003', tag: '干道', core6: true },
  { key: '正德路', road_name: '正德路', title: '道路环境巡检与记录 · 正德路', longitude: 120.34427713949682, latitude: 30.31738832184952, road_id: '26818739_00_000', tag: '支路', core6: false },
  { key: '新予路', road_name: '新予路', title: '道路环境巡检与记录 · 新予路', longitude: 120.3465061635801, latitude: 30.31622768975566, road_id: '9304cb8f_00_000', tag: '支路', core6: false },
  { key: '听涛路', road_name: '听涛路', title: '道路环境巡检与记录 · 听涛路', longitude: 120.37723239478468, latitude: 30.2923155174711, road_id: 'a5d4a99e_00_000', tag: '沿江', core6: false },
  { key: '知行路', road_name: '知行路', title: '道路环境巡检与记录 · 知行路', longitude: 120.35340668603071, latitude: 30.31565953857073, road_id: '11aa73c9_00_000', tag: '高校', core6: false },
]);

let taskMutationQueue = Promise.resolve();

function enqueueTaskMutation(fn) {
  taskMutationQueue = taskMutationQueue.then(fn, fn);
  return taskMutationQueue;
}

function applyTaskPayloadFromMutation(payload) {
  if (!payload) return;
  state.lastLocalTaskMutationAt = Date.now();
  state.taskPayload = payload;
  if (!explicitScenarioId) {
    setActiveScenario(payload?.scenario_id || null);
  }
  state.tasksRaw = Array.isArray(payload?.tasks) ? payload.tasks : [];
  if (!state.workerCountUserSet && Number(payload?.worker_count) >= 1) {
    state.workerCount = Math.max(1, Math.min(4, Number(payload.worker_count)));
    const wcSel = $('#supervisor-worker-count');
    if (wcSel) wcSel.value = String(state.workerCount);
  }
  const startInput = $('#supervisor-schedule-start');
  if (startInput && payload?.shift_start) startInput.value = payload.shift_start;
  applyWindowOverride();
  applyDurationOverrides();
  forgetCompletedScheduleJob();
  state.autoScheduleSig = null;
  state.schedule = null;
  state.scheduleJob = null;
  if (!state.tasks.length) {
    state.dailyPlan = { status: 'UNSCHEDULED', plan: null, stale_reason: null };
    state.dailyPlanNotice = null;
  } else if (state.dailyPlan?.status === 'CONFIRMED') {
    state.dailyPlan = { status: 'STALE', plan: null, stale_reason: 'task_set_changed' };
  }
  renderOverview();
  renderSchedule();
  renderAnalysis();
}

const TEMPORARY_TASKS_KEY = 'heatshield-supervisor-drafts-v1';

function temporaryTaskDrafts() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(TEMPORARY_TASKS_KEY));
    return saved?.date === shanghaiDate() && saved.groups && typeof saved.groups === 'object'
      ? saved.groups : {};
  } catch { return {}; }
}

function saveTemporaryTasks() {
  try {
    const groups = temporaryTaskDrafts();
    groups[scenarioId || 'today'] = state.temporaryTasks;
    sessionStorage.setItem(TEMPORARY_TASKS_KEY, JSON.stringify({ date: shanghaiDate(), groups }));
  } catch { /* optional storage */ }
}

function validTemporaryTasks(tasks) {
  return Array.isArray(tasks) ? tasks.slice(0, 50).filter((task) =>
    taskSourceOf(task) === 'TEMPORARY' && typeof task.task_id === 'string'
    && Number.isFinite(task.lon) && Number.isFinite(task.lat)
    && Math.abs(task.lon) <= 180 && Math.abs(task.lat) <= 90
    && Number.isFinite(task.service_minutes) && task.service_minutes > 0) : [];
}

function pendingScheduleJob() {
  const job = savedPendingScheduleJob();
  return job?.date === shanghaiDate() && job.scenarioId === scenarioId ? job : null;
}

function taskSetShortHash(tasks) {
  const value = (tasks || []).map((task) => String(task.id || '')).sort().join('\n');
  let hash = 0x811c9dc5;
  for (let index = 0; index < value.length; index += 1) {
    hash ^= value.charCodeAt(index);
    hash = Math.imul(hash, 0x01000193);
  }
  return `fnv1a32:${(hash >>> 0).toString(16).padStart(8, '0')}`;
}

function currentDataAvailable(raw) {
  return raw?.available === true
    || (['LIVE', 'CACHED'].includes(String(raw?.status || '').toUpperCase())
      && raw?.is_stale !== true);
}

function recordScheduleObservation({ timestamp, startedAt, httpStatus, error = null,
  resultStatus = null, reasonCode = null, scheduleStart = null }) {
  const code = error?.code || error?.payload?.detail?.code
    || error?.payload?.detail?.state || reasonCode || null;
  let exceptionCategory = null;
  if (error) {
    if (code === 'TIMEOUT') exceptionCategory = 'timeout';
    else if (code === 'NETWORK' || code === 'BACKEND_UNREACHABLE' || error.offline) exceptionCategory = 'network';
    else if (Number(error.status) >= 500) exceptionCategory = 'http_server';
    else if (Number(error.status) >= 400) exceptionCategory = 'http_client';
    else if (httpStatus === 200) exceptionCategory = 'client_validation';
    else exceptionCategory = 'unknown';
  } else if (resultStatus && resultStatus !== 'COMPUTED') {
    exceptionCategory = 'schedule_result';
  }
  const rawTasks = state.tasks.map((task) => task.raw || task);
  const observation = {
    timestamp,
    endpoint: endpoints.schedule,
    http_status: Number.isFinite(Number(httpStatus)) ? Number(httpStatus) : 0,
    structured_error_code: code,
    elapsed_ms: Math.max(0, Math.round(performance.now() - startedAt)),
    active_task_count: state.tasks.length,
    task_source: aggregateTaskSource(rawTasks, state.taskPayload?.task_source || state.taskPayload?.source || 'UNKNOWN'),
    task_set_hash: taskSetShortHash(state.tasks),
    schedule_start: scheduleStart,
    forecast_available: state.forecast?.available === true,
    current_available: currentDataAvailable(state.currentRaw),
    exception_category: exceptionCategory,
    response_status: resultStatus,
  };
  const log = exceptionCategory ? console.warn : console.info;
  log.call(console, '[HeatShield schedule observability]', JSON.stringify(observation));
}

function managementScheduleVM(raw) {
  const view = supervisorScheduleVM(raw);
  const rows = view.rows.map((row) => ({
    method: row.method,
    label: row.label,
    completed: Number(row.completed) || 0,
    distance: Number(row.distance),
    travel: Number(row.travel),
    exposure: Number(row.exposure),
    peak: Number(row.raw?.peak_rhes),
    late: Number(row.late),
    onTime: variantOnTime(raw?.schedule_variants?.[row.method]),
  }));
  const timeline = view.timeline.map((event) => {
    const type = String(event.status || event.event_type || '').toUpperCase();
    return {
      id: safeName(String(event.task_id || event.rest_id || ''), '安排节点'),
      kind: type.includes('TRAVEL') ? '行程' : type.includes('REST') ? '休息' : '作业',
      time: utcLocalTime(event.arrival_utc || event.start_utc, '时间待定'),
      duration: minutes(event.service_minutes ?? event.duration_minutes),
      lateness: Number(event.lateness_minutes),
      status: String(event.status || '').toLowerCase(),
    };
  });
  const variants = Object.fromEntries(Object.entries(raw?.schedule_variants || {}).map(([method, item]) => {
    const metrics = item?.metrics || {};
    return [method, {
      method,
      sequence: Array.isArray(item?.sequence) ? item.sequence.slice() : [],
      completed: Array.isArray(item?.completed) ? item.completed.slice() : [],
      timeline: Array.isArray(item?.timeline) ? item.timeline : [],
      legs: Array.isArray(item?.legs) ? item.legs : [],
      restStops: Array.isArray(item?.rest_stops) ? item.rest_stops : [],
      nWorkers: Number(item?.n_workers || metrics?.n_workers) || 1,
      workerPlans: Array.isArray(item?.worker_plans) ? item.worker_plans : [],
      onTime: variantOnTime(item),
      metrics,
    }];
  }));
  const recommendation = raw?.selected_case?.method || raw?.heatshield_schedule?.method || null;
  const totalCount = Number(view.total) || 0;
  const autoSelection = recommendation && variantCanBeConfirmed(variants[recommendation], totalCount)
    ? recommendation
    : (rows.find((row) => variantCanBeConfirmed(variants[row.method], totalCount))?.method || null);
  return {
    available: view.available,
    completed: Number(view.completed) || 0,
    total: totalCount,
    distance: Number(view.distance),
    travel: Number(view.travel),
    service: Number(view.service),
    exposure: Number(view.exposure),
    peak: Number(view.peak),
    restPeriods: Number(raw?.metrics?.rest_periods) || 0,
    rows,
    timeline,
    sequence: Array.isArray(view.selected?.sequence) ? view.selected.sequence.slice() : [],
    variants,
    scheduleRunId: raw?.schedule_run_id || null,
    systemRecommendedMethod: recommendation,
    currentSelectionMethod: autoSelection,
    selectedMethod: recommendation,
    baselineMethod: raw?.baseline_schedule?.method || null,
    status: raw?.status === 'PARTIAL' ? '部分任务暂未安排' : view.available ? '已生成' : '待生成',
  };
}

function strategyLabel(method) {
  return STRATEGY_LABELS[method] || '方案';
}

function selectedScheduleVariant(summary = state.schedule) {
  if (!summary) return null;
  return summary.variants?.[summary.currentSelectionMethod || summary.systemRecommendedMethod] || null;
}

function variantOnTime(variant) {
  const supplied = finiteNumber(variant?.metrics?.on_time_completed);
  if (supplied !== null) return supplied;
  const tasks = (variant?.timeline || []).filter((event) => event.task_id != null && !event.kind);
  return tasks.length && tasks.every((event) => finiteNumber(event.lateness_minutes) !== null)
    ? countOnTimeTasks(tasks) : null;
}

function metricValue(value, formatter = (item) => number(item, 1)) {
  const parsed = finiteNumber(value);
  return parsed === null ? '暂不可用' : formatter(parsed);
}

function variantViolations(variant) {
  const supplied = finiteNumber(variant?.metrics?.window_violations);
  if (supplied !== null) return supplied;
  const tasks = (variant?.timeline || []).filter((event) => event.task_id != null && !event.kind);
  return tasks.length && tasks.every((event) => finiteNumber(event.lateness_minutes) !== null)
    ? tasks.filter((event) => Number(event.lateness_minutes) > 0).length : null;
}

function variantCanBeConfirmed(variant, total = state.schedule?.total) {
  return Boolean(variant && total > 0 && variant.completed?.length === total
    && variantViolations(variant) === 0 && variant.onTime === total);
}

function comparisonDelta(variant, metric, formatter, { percent = false } = {}) {
  const baseline = state.schedule?.variants?.[state.schedule?.baselineMethod];
  if (!baseline || baseline.completed?.length !== variant?.completed?.length) return '不可比';
  if (variant?.method === state.schedule?.baselineMethod) return '距离基准';
  const value = finiteNumber(variant.metrics?.[metric]);
  const base = finiteNumber(baseline.metrics?.[metric]);
  if (value === null || base === null) return '—';
  const delta = value - base;
  if (Math.abs(delta) < 0.005) return '持平';
  const amount = percent && base > 0 ? `${number(Math.abs(delta) / base * 100, 1)}%` : formatter(Math.abs(delta));
  return `${delta < 0 ? '减少' : '增加'} ${amount}`;
}

function variantRestText(variant) {
  const count = finiteNumber(variant?.metrics?.rest_periods);
  return count === null ? '暂无记录' : count === 0 ? '未安排休息' : `${integer(count)} 次休息`;
}

function shanghaiDate() {
  const parts = new Intl.DateTimeFormat('en-CA', {
    timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
  }).formatToParts(new Date());
  const values = Object.fromEntries(parts.map((part) => [part.type, part.value]));
  return `${values.year}-${values.month}-${values.day}`;
}

function forecastTrendVM(raw) {
  if (raw?.available !== true || raw?.forecast_class !== 'FORECAST') return [];
  const reference = new Date(state.referenceUtc || Date.now()).getTime();
  return (Array.isArray(raw.forecast) ? raw.forecast : [])
    .filter((item) => new Date(item.timestamp_utc).getTime() >= reference)
    .slice(0, 24).map((item) => {
    const stamp = new Date(item.timestamp_utc);
    if (!Number.isFinite(stamp.getTime())) return null;
    return {
      time: new Intl.DateTimeFormat('zh-CN', {
        hour: '2-digit', minute: '2-digit', timeZone: 'Asia/Shanghai',
      }).format(stamp),
      temperature: Number(item.temperature_c),
      humidity: Number(item.humidity_pct),
    };
    }).filter((item) => item && Number.isFinite(item.temperature) && Number.isFinite(item.humidity));
}

function managementAnalysisVM() {
  const locations = new Map();
  for (const task of state.tasks) {
    const name = safeName(task.location.name, '地点待确认');
    locations.set(name, (locations.get(name) || 0) + 1);
  }
  const tasks = state.tasks.map((task) => ({
    id: task.id,
    title: safeName(task.title),
    time: `${task.start}–${task.end}`,
    location: safeName(task.location.name, '地点待确认'),
    needsAttention: Boolean(task.needsAttention),
  }));
  const rows = state.schedule?.available ? state.schedule.rows : [];
  const baseline = rows.find((row) => row.label === '最短距离');
  const selected = rows.find((row) => row.method === (state.schedule?.currentSelectionMethod
    || state.dailyPlan?.plan?.selected_strategy));
  const difference = baseline && selected ? {
    label: selected.label,
    distance: Number.isFinite(selected.distance) && Number.isFinite(baseline.distance)
      ? selected.distance - baseline.distance : null,
    exposure: Number.isFinite(selected.exposure) && Number.isFinite(baseline.exposure)
      ? selected.exposure - baseline.exposure : null,
  } : null;
  return {
    taskCount: tasks.length,
    attention: attentionItems(),
    adoptedStrategy: state.dailyPlan?.status === 'CONFIRMED'
      ? strategyLabel(state.dailyPlan.plan?.selected_strategy) : null,
    adoptedStatus: state.dailyPlan?.status || 'UNSCHEDULED',
    tasks,
    locations: [...locations.entries()].map(([name, count]) => ({ name, count })),
    forecast: forecastTrendVM(state.forecast),
    environment: {
      available: state.environment.available,
      weather: state.environment.available ? state.environment.weather : '最新环境数据暂不可用',
      temperature: state.environment.available ? state.environment.temperature : '—',
      humidity: state.environment.available ? state.environment.humidity : '—',
      source: state.environment.source,
      freshness: state.environment.freshness,
      ageSeconds: state.environment.ageSeconds,
      observedAt: state.environment.observedAt,
      retrievedAt: state.environment.retrievedAt,
      validTime: state.environment.validTime,
      heat: state.environment.available ? state.environment.heat : '最新环境数据暂不可用',
      roadHeat: state.heatRoadCount > 0
        ? metricValue(state.environment.heatValue) : '当前视窗暂无道路级 RHES 分数',
    },
    schedule: state.schedule?.available ? state.schedule : null,
    difference,
    adoptedStrategy: state.dailyPlan?.status === 'CONFIRMED'
      ? strategyLabel(state.dailyPlan.plan?.selected_strategy) : '尚未确认',
  };
}

function setText(selector, value) {
  const node = $(selector);
  if (node) node.textContent = value ?? '';
}

function setPage(page, { syncUrl = true } = {}) {
  const pages = ['overview', 'schedule', 'analysis'];
  state.page = pages.includes(page) ? page : 'overview';
  if (syncUrl) {
    const nextUrl = new URL(window.location.href);
    if (state.page === 'overview') nextUrl.searchParams.delete('view');
    else nextUrl.searchParams.set('view', state.page);
    window.history.replaceState(null, '', `${nextUrl.pathname}${nextUrl.search}`);
  }
  $$('[data-supervisor-page]').forEach((node) => node.classList.toggle('is-active', node.dataset.supervisorPage === state.page));
  $$('[data-supervisor-nav]').forEach((node) => {
    const active = node.dataset.supervisorNav === state.page;
    node.classList.toggle('is-active', active);
    if (active) node.setAttribute('aria-current', 'page');
    else node.removeAttribute('aria-current');
  });
  if (state.page === 'overview') renderOverview();
  if (state.page === 'schedule') {
    renderSchedule();
  }
  if (state.page === 'analysis') { renderAnalysis(); void loadRoadAnalytics(); void loadCloudValidation(); }
  window.setTimeout(() => state.map?.resize(), 0);
}

function maybeAutoRunSchedule() {
  if (state.page !== 'schedule') return;
  if (state.scheduleWatching || pendingScheduleJob()) return;
  if (!state.tasks.length || state.taskPayload?.date !== shanghaiDate()) return;
  if (state.tasks.some((task) => !task.location.resolved)) return;
  if (state.schedule?.available) return;
  const sig = scheduleInputSignature();
  if (state.autoScheduleSig === sig) return;
  state.autoScheduleSig = sig;
  return runSchedule();
}

function launchSupervisorTour(force = false) {
  if (!force) return false;
  if (state.page === 'overview') {
    return startAntTour({
      storageKey: 'heatshield-tour-supervisor-v2',
      force: true,
      steps: [
        {
          target: '.supervisor-pipeline-list, #supervisor-workflow-action',
          title: '① 创建今日巡检任务',
          description: '点击进入任务调度，从下沙路网点选或地图选点添加任务',
        },
        {
          target: '[data-supervisor-nav="schedule"]',
          title: '② 智能排班对比与下发',
          description: '对比 4 套算法方案与轨迹，一键下发至现场作业端',
        },
        {
          target: '.supervisor-header a[href="/worker/"], .supervisor-worker-link',
          title: '③ 现场作业端联动',
          description: '切换至一线工人终端，查看 3 条遮阴路线并打卡回传',
        },
      ],
    });
  }

  return startAntTour({
    storageKey: 'heatshield-tour-supervisor-v2',
    force: true,
    steps: [
      {
        target: '#supervisor-street-picker, #supervisor-preparation',
        title: '① 点选或新建巡检路段',
        description: '点击道路标签即刻添加任务，也可搜索或地图选点',
      },
      {
        target: '#supervisor-run-schedule, [data-prep-run-schedule]',
        title: '② 生成 4 套对比方案',
        description: '选 1~3 名队员后点击生成方案，秒级计算错峰避晒排班',
      },
      {
        target: '[data-quick-confirm], #supervisor-daily-plan-confirm',
        title: '③ 确认下发至作业端',
        description: '确认下发后打开现场作业端，体验遮阴路线导航与打卡',
      },
    ],
  });
}

const CREW_ROUTE_COLORS = ['#176b8f', '#0f766e', '#6d28d9', '#b45309'];

function confirmedTaskMap() {
  const map = new Map();
  if (state.dailyPlan?.status === 'CONFIRMED' && Array.isArray(state.dailyPlan.plan?.tasks)) {
    for (const item of state.dailyPlan.plan.tasks) {
      map.set(String(item.task_id), item);
    }
  }
  return map;
}

function overviewMapRoutes() {
  const plan = state.dailyPlan?.status === 'CONFIRMED' ? state.dailyPlan.plan : null;
  if (!plan) return [];
  const out = [];
  if (Array.isArray(plan.worker_plans) && plan.worker_plans.length > 1) {
    plan.worker_plans.forEach((wp, wIdx) => {
      const coordsList = (wp.legs || []).map((lg) => lg.coords).filter((c) => Array.isArray(c) && c.length >= 2);
      if (coordsList.length) {
        out.push({
          key: `crew-${wp.worker_id || (wIdx + 1)}`,
          color: CREW_ROUTE_COLORS[wIdx % CREW_ROUTE_COLORS.length],
          geometry: { type: 'MultiLineString', coordinates: coordsList },
        });
      }
    });
    return out;
  }
  const coordsList = (plan.legs || []).map((lg) => lg.coords).filter((c) => Array.isArray(c) && c.length >= 2);
  if (coordsList.length) {
    out.push({
      key: 'crew-1',
      color: '#176b8f',
      geometry: { type: 'MultiLineString', coordinates: coordsList },
    });
  }
  return out;
}

function taskPoints() {
  const attentionIds = new Set(attentionItems().map((item) => item.id));
  const byConfirmed = confirmedTaskMap();
  const points = [];
  const depotLonLat = state.taskPayload?.depot_lonlat;
  if (Array.isArray(depotLonLat) && depotLonLat.length === 2) {
    points.push({
      point: { longitude: depotLonLat[0], latitude: depotLonLat[1], resolved: true },
      color: '#172536',
      radius: 8,
      badge: '集',
      label: '集结点',
      description: `班组出发点 · ${state.taskPayload?.shift_start || '13:00'}`,
      kind: 'origin',
      showLabel: true,
    });
  }
  for (const task of state.tasks) {
    const cTask = byConfirmed.get(String(task.id));
    const done = cTask?.execution_status === 'COMPLETED';
    const inProg = cTask?.execution_status === 'IN_PROGRESS';
    const wIdx = Number(cTask?.worker_id || 1) - 1;
    const crewColor = CREW_ROUTE_COLORS[Math.max(0, wIdx) % CREW_ROUTE_COLORS.length];
    const color = attentionIds.has(task.id) ? '#b34444' : done ? '#0f766e' : inProg ? '#d97706' : crewColor;
    const orderBadge = cTask?.order ? (done ? `✓${cTask.order}` : String(cTask.order)) : '';
    const descParts = [task.location.name];
    if (cTask?.planned_start) descParts.push(`时段 ${cTask.planned_start}–${cTask.planned_finish || ''}`);
    if (cTask?.rhes_at_arrival != null) descParts.push(`到站 RHES ${number(cTask.rhes_at_arrival, 1)}`);
    if (done) descParts.push(`已完成 ${cTask.completed_at || ''}`);
    else if (inProg) descParts.push('作业进行中');
    points.push({
      point: task.location,
      color,
      radius: cTask?.order === 1 || attentionIds.has(task.id) ? 9 : 7.5,
      badge: orderBadge,
      label: task.location.name || task.title,
      description: descParts.filter(Boolean).join(' · '),
      kind: 'task',
      showLabel: Boolean(cTask) || state.tasks.length <= 10,
    });
  }
  return points;
}

function attentionItems() {
  const items = [];
  for (const task of state.tasks) {
    if (!task.location.resolved) items.push({
      tone: 'warning', id: task.id, taskId: task.id, taskTitle: task.title,
      title: '地点待确认', text: task.title,
    });
    if (String(task.raw?.route_status || '').toUpperCase() === 'ERROR') items.push({
      tone: 'warning', id: task.id, taskId: task.id, taskTitle: task.title,
      title: '路线不可用', text: task.title,
    });
  }
  if (!isReplayActive() && (!state.forecast || state.forecast.available !== true || state.forecast.forecast_class !== 'FORECAST')) {
    items.push({
      tone: 'warning', id: 'FORECAST', page: 'analysis',
      title: '预报不可用', text: '刷新后重试',
    });
  }
  if (state.dailyPlan?.status === 'STALE') items.push({
    tone: 'warning', id: 'DAILY_PLAN', ref: '今日安排', page: 'schedule',
    title: '任务有变动', text: '重新排程',
  });
  if (state.schedule?.status === '部分任务暂未安排') items.push({
    tone: 'warning', id: 'SCHEDULE', ref: '调度方案', page: 'schedule',
    title: '部分任务未安排', text: '核对地点和时段',
  });
  return items;
}

function fitSupervisorMap() {
  if (!state.map) return;
  const points = state.tasks.map((task) => task.location).filter((point) => point.resolved);
  if (state.roadBounds && window.maplibregl?.LngLatBounds) {
    const [west, south, east, north] = state.roadBounds;
    const bounds = new window.maplibregl.LngLatBounds([west, south], [east, north]);
    points.forEach((point) => bounds.extend([Number(point.longitude), Number(point.latitude)]));
    state.map.fitBounds(bounds, { padding: 54, maxZoom: 13.5, duration: 450 });
    return;
  }
  fitMapToPoints(state.map, points, 40);
}

function renderOverview(nowMs = Date.now()) {
  renderWorkflow();
  renderCitywideStatusLegend();
  const metrics = $('#supervisor-overview-metrics');
  const attention = attentionItems();
  const execSum = state.dailyPlan?.status === 'CONFIRMED' ? state.dailyPlan.plan?.execution_summary : null;
  const dailyStatus = state.dailyPlan?.status === 'CONFIRMED'
    ? (execSum && execSum.completed_count > 0 ? `完单 ${execSum.completed_count}/${execSum.total_count}` : '已下发')
    : state.dailyPlan?.status === 'STALE' ? '需重新安排'
      : state.dailyPlan?.status === 'UNAVAILABLE' ? '暂不可用'
        : state.tasks.length ? '待排班' : '待创建';
  const dailySupport = state.dailyPlan?.status === 'CONFIRMED'
    ? `采用：${strategyLabel(state.dailyPlan.plan?.selected_strategy)}${(state.dailyPlan.plan?.worker_count || 1) > 1 ? ` · ${state.dailyPlan.plan.worker_count}人班组` : ''}`
    : '';
  if (metrics) {
    const futureForecast = state.forecast?.available === true && state.forecast?.forecast_class === 'FORECAST';
    const replay = state.taskPayload?.replay;
    const weatherTitle = '当前气象';
    const weatherDetail = replay
      ? `钱塘高温场${state.environment.heatValue != null ? ` · 道路均值 ${number(state.environment.heatValue, 1)}` : ''}`
      : (state.environment.available ? state.environment.weather : futureForecast ? '有未来预报' : '');
    const values = [
      ['今日任务', state.tasks.length, '项', ''],
      ['待处理', attention.length, '项', ''],
      ['下发状态', dailyStatus, '', dailySupport],
      [weatherTitle, state.environment.available ? state.environment.temperature : '暂无', '', weatherDetail],
    ];
    metrics.innerHTML = values.map(([label, value, unit, support]) => `<div class="hs-metric"><span class="hs-label">${escapeHtml(label)}</span><strong>${escapeHtml(value)}${unit ? `<span class="supervisor-metric-unit">${escapeHtml(unit)}</span>` : ''}</strong>${support ? `<span class="supervisor-metric-detail">${escapeHtml(support)}</span>` : ''}</div>`).join('');
  }
  const isConfirmed = state.dailyPlan?.status === 'CONFIRMED';
  const doneCnt = execSum?.completed_count || 0;
  const totalCnt = execSum?.total_count || state.tasks.length;
  setText('#supervisor-attention-count', attention.length ? `${attention.length}项` : (isConfirmed ? '执行中' : state.tasks.length ? `已选 ${state.tasks.length} 项` : '从 0 开始'));
  const cardHeading = $('.supervisor-attention-card h2');
  if (cardHeading) cardHeading.textContent = attention.length ? '待处理' : '作业流程';
  const list = $('#supervisor-attention');
  if (list) {
    const hasTasks = state.tasks.length > 0;
    const hasSchedule = state.schedule?.available || isConfirmed;
    const pipelineMarkup = !attention.length
      ? `<div class="supervisor-pipeline-list">
          <button type="button" class="supervisor-pipeline-step ${hasTasks ? 'is-done' : 'is-current'}" data-attention-page="schedule">
            <span class="supervisor-pipe-num">${hasTasks ? '✓' : '1'}</span>
            <span class="supervisor-pipe-body"><strong>创建巡检任务</strong><small>${hasTasks ? `已添加 ${state.tasks.length} 条巡检道路` : '从下沙路网点选或地图选点添加'}</small></span>
            <span class="hs-status ${hasTasks ? 'success' : ''}">${hasTasks ? '增删任务' : '去创建'}</span>
          </button>
          <button type="button" class="supervisor-pipeline-step ${isConfirmed ? 'is-done' : (hasTasks ? 'is-current' : '')}" data-attention-page="schedule">
            <span class="supervisor-pipe-num">${isConfirmed ? '✓' : '2'}</span>
            <span class="supervisor-pipe-body"><strong>排班对比与下发</strong><small>${isConfirmed ? strategyLabel(state.dailyPlan.plan?.selected_strategy) : '4 套方案对比 · 1~3 人协同下发'}</small></span>
            <span class="hs-status ${isConfirmed ? 'success' : ''}">${isConfirmed ? '已下发' : (hasSchedule ? '待下发' : '去排班')}</span>
          </button>
          <a class="supervisor-pipeline-step ${isConfirmed && doneCnt < totalCnt ? 'is-current' : isConfirmed && doneCnt > 0 && doneCnt === totalCnt ? 'is-done' : ''}" href="/worker/">
            <span class="supervisor-pipe-num">${doneCnt > 0 && doneCnt === totalCnt ? '✓' : '3'}</span>
            <span class="supervisor-pipe-body"><strong>现场导航打卡</strong><small>${isConfirmed ? `完单 ${doneCnt}/${totalCnt}` : '3 条遮阴路线对比与到站打卡'}</small></span>
            <span class="hs-status ${doneCnt > 0 ? 'success' : ''}">${isConfirmed ? '去作业端' : '打开终端'}</span>
          </a>
        </div>`
      : '';
    const attentionMarkup = attention.length
      ? attention.map((item) => `<button type="button" class="supervisor-attention-item hs-list-item" data-attention-page="${escapeHtml(item.page || 'schedule')}" data-attention-task="${escapeHtml(item.taskId || '')}"><span><strong>${escapeHtml(item.title)}</strong><span>${escapeHtml(item.text)}</span></span><span aria-hidden="true">›</span></button>`).join('')
      : (pipelineMarkup || '<div class="hs-empty">无待处理事项</div>');
    list.innerHTML = attentionMarkup;
    list.querySelectorAll('[data-attention-page]').forEach((node) => node.addEventListener('click', () => {
      setPage(node.dataset.attentionPage);
      window.setTimeout(() => {
        const target = node.dataset.attentionTask
          ? [...($('#supervisor-schedule-task-list')?.querySelectorAll('[data-task-row]') || [])]
            .find((item) => item.dataset.taskRow === node.dataset.attentionTask)
          : $('#supervisor-preparation');
        target?.scrollIntoView({ behavior: 'smooth', block: 'start' });
      }, 60);
    }));
  }
  setText('#supervisor-map-source', state.map?.__hsCitywide
    ? '杭州全城道路'
    : state.heatRoadCount > 0
      ? '钱塘道路热暴露' : '当前道路暂无评分');
  if (state.map?.__hsCitywide) {
    setText('#supervisor-map-source', state.heatRoadCount > 0 ? `${state.heatRoadCount} 段已评分` : '杭州道路');
  }
  if (state.map) {
    setMapPoints(state.map, taskPoints());
    const ovRoutes = overviewMapRoutes();
    setMapRoutes(state.map, ovRoutes, ovRoutes.length ? '__all__' : null);
    const extentKey = JSON.stringify({
      points: state.tasks.map((task) => [task.location.longitude, task.location.latitude]),
      roadBounds: state.roadBounds,
      planConfirmed: state.dailyPlan?.plan?.selected_at || '',
    });
    if (state.map.__hsTaskExtent !== extentKey) {
      state.map.__hsTaskExtent = extentKey;
      fitSupervisorMap();
    }
  }
}

async function togglePatrolRoad(roadKey) {
  if (state.scheduleWatching || pendingScheduleJob()) return;
  const spec = XIASHA_PATROL_ROADS.find((r) => r.key === roadKey);
  if (!spec) return;
  const existingTask = state.tasks.find(
    (t) => t.location?.name === spec.road_name || t.title === spec.road_name || t.title.endsWith(`· ${spec.road_name}`),
  );
  await enqueueTaskMutation(async () => {
    try {
      let out;
      if (existingTask) {
        out = await api(endpoints.deleteTodayTask(existingTask.id), { method: 'DELETE' }, 12000);
      } else {
        out = await postJson(endpoints.addTodayTasks, {
          tasks: [{
            title: spec.title,
            road_name: spec.road_name,
            longitude: spec.longitude,
            latitude: spec.latitude,
            road_id: spec.road_id,
            duration_minutes: 30,
          }],
        }, 12000);
      }
      applyTaskPayloadFromMutation(out);
    } catch (error) {
      showSupervisorToast(`操作失败：${mapError(error, 'supervisor')}`);
    }
  });
}

async function batchAddPatrolRoads(mode = 'core6') {
  if (state.scheduleWatching || pendingScheduleJob()) return;
  const isAll10 = mode === 'all10';
  const roads = isAll10 ? XIASHA_PATROL_ROADS : XIASHA_PATROL_ROADS.filter((r) => r.core6);
  const dur = isAll10 ? 25 : 30;
  const shiftEnd = isAll10 ? '17:45' : '18:30';
  if (isAll10 && !state.workerCountUserSet && state.workerCount < 2) {
    state.workerCount = 2;
    const wcSel = $('#supervisor-worker-count');
    if (wcSel) wcSel.value = '2';
  }
  await enqueueTaskMutation(async () => {
    try {
      const out = await postJson(endpoints.addTodayTasks, {
        replace: true,
        shift_start: '13:00',
        shift_end: shiftEnd,
        worker_count: state.workerCount,
        tasks: roads.map((r) => ({
          title: r.title,
          road_name: r.road_name,
          longitude: r.longitude,
          latitude: r.latitude,
          road_id: r.road_id,
          duration_minutes: dur,
        })),
      }, 15000);
      state.temporaryTasks = [];
      saveTemporaryTasks();
      applyTaskPayloadFromMutation(out);
      showSupervisorToast(`已添加 ${roads.length} 条巡检道路，点击「生成方案」即可开始排班对比`);
    } catch (error) {
      showSupervisorToast(`添加失败：${mapError(error, 'supervisor')}`);
    }
  });
}

async function clearAllPatrolTasks() {
  if (state.scheduleWatching || pendingScheduleJob()) return;
  await enqueueTaskMutation(async () => {
    try {
      const out = await api(endpoints.clearTodayTasks, { method: 'POST' }, 12000);
      state.temporaryTasks = [];
      saveTemporaryTasks();
      applyTaskPayloadFromMutation(out);
      showSupervisorToast('已清空今日任务清单，可从 0 重新点选或添加');
    } catch (error) {
      showSupervisorToast(`清空失败：${mapError(error, 'supervisor')}`);
    }
  });
}

function renderStreetPicker() {
  const picker = $('#supervisor-street-picker');
  if (!picker) return;
  const busy = state.scheduleWatching || Boolean(pendingScheduleJob());
  const selectedNames = new Set(
    state.tasks.map((t) => String(t.location?.name || t.title || '').trim()),
  );
  const chipsHtml = XIASHA_PATROL_ROADS.map((road) => {
    const active = selectedNames.has(road.road_name);
    return `<button type="button" class="supervisor-road-chip ${active ? 'is-selected' : ''}" data-toggle-road="${escapeHtml(road.key)}" aria-pressed="${active}" ${busy ? 'disabled' : ''}>
      <span class="chip-mark" aria-hidden="true">${active ? '✓' : '＋'}</span>
      <strong>${escapeHtml(road.road_name)}</strong>
      <small>${escapeHtml(road.tag)}</small>
    </button>`;
  }).join('');
  picker.innerHTML = `
    <div class="supervisor-picker-head">
      <div>
        <strong>选择今日巡检道路</strong>
        <span class="supervisor-picker-sub">点击下沙重点道路标签即可从 0 添加或移除任务</span>
      </div>
      <div class="supervisor-picker-actions">
        <button type="button" class="supervisor-picker-link" data-batch-roads="core6" ${busy ? 'disabled' : ''}>全选主干道(6条)</button>
        <button type="button" class="supervisor-picker-link" data-batch-roads="all10" ${busy ? 'disabled' : ''}>全选片区(10条)</button>
        <button type="button" class="supervisor-picker-link" data-open-kb="1">知识查询</button>
        ${state.tasks.length ? `<button type="button" class="supervisor-picker-link is-danger" data-clear-roads="1" ${busy ? 'disabled' : ''}>清空重选</button>` : ''}
      </div>
    </div>
    <div class="supervisor-road-chips">${chipsHtml}</div>
  `;
  picker.querySelectorAll('[data-toggle-road]').forEach((btn) => {
    btn.addEventListener('click', () => void togglePatrolRoad(btn.dataset.toggleRoad));
  });
  picker.querySelectorAll('[data-batch-roads]').forEach((btn) => {
    btn.addEventListener('click', () => void batchAddPatrolRoads(btn.dataset.batchRoads));
  });
  picker.querySelector('[data-open-kb]')?.addEventListener('click', () => openSupervisorKbDialog());
  picker.querySelector('[data-clear-roads]')?.addEventListener('click', () => void clearAllPatrolTasks());
}

function renderScheduleTaskList() {
  renderStreetPicker();
  const target = $('#supervisor-schedule-task-list');
  const footer = $('#supervisor-prep-footer');
  const clearBtn = $('#supervisor-clear-tasks');
  if (clearBtn) clearBtn.hidden = !state.tasks.length;
  setText('#supervisor-task-set-count', `${state.tasks.length} 项任务`);
  const endInput = $('#supervisor-schedule-end');
  if (endInput) { endInput.value = state.taskPayload?.shift_end || '18:30'; endInput.disabled = !state.tasks.length || state.scheduleWatching || Boolean(pendingScheduleJob()); }
  const startVal = $('#supervisor-schedule-start')?.value || state.taskPayload?.shift_start || '13:00';
  const endVal = endInput?.value || state.taskPayload?.shift_end || '18:30';
  const extraTags = [
    state.includeRest ? '含清凉休整点' : '',
  ].filter(Boolean);
  setText('#supervisor-window-pill', `班次时段 ${startVal}–${endVal}${extraTags.length ? ` · ${extraTags.join(' · ')}` : ''}`);
  if (!target) return;
  const busy = state.scheduleWatching || Boolean(pendingScheduleJob());
  if (!state.tasks.length) {
    target.innerHTML = `<div class="supervisor-task-zero-hint">当前共 <strong>0 项</strong>巡检任务 — 请点击上方道路标签逐个添加，或点击左侧「＋ 搜索 / 地图选点」新建自定义地点。</div>`;
    if (footer) { footer.hidden = true; footer.innerHTML = ''; }
    return;
  }
  const byConfirmed = confirmedTaskMap();
  target.innerHTML = state.tasks.map((task) => {
    const cTask = byConfirmed.get(String(task.id));
    const done = cTask?.execution_status === 'COMPLETED';
    const inProg = cTask?.execution_status === 'IN_PROGRESS';
    const statusBadge = !task.location.resolved
      ? '<span class="hs-status danger">地点待确认</span>'
      : done ? `<span class="hs-status success">✓ 已完成${cTask?.completed_at ? ` ${escapeHtml(cTask.completed_at)}` : ''}</span>`
        : inProg ? '<span class="hs-status warning">进行中</span>' : '';
    const removeBtn = !done
      ? `<button type="button" class="hs-button supervisor-task-remove" data-remove-task="${escapeHtml(task.id)}" ${busy ? 'disabled' : ''}>移除</button>`
      : '';
    const locText = managementLocationLabel(task);
    const showLoc = Boolean(locText) && locText !== task.title;
    return `<div class="hs-list-item supervisor-task-card ${done ? 'is-completed-task' : ''}" data-task-row="${escapeHtml(task.id)}"><div class="hs-row-between"><span class="supervisor-task-primary"><strong>${escapeHtml(task.title)}</strong></span><span class="hs-actions" style="gap:6px">${statusBadge}${removeBtn}</span></div>${showLoc ? `<div class="supervisor-task-location">${escapeHtml(locText)}</div>` : ''}<div class="supervisor-task-footer"><span class="supervisor-task-window">${escapeHtml(task.start)}–${escapeHtml(task.end)}${done ? ' · 已锁定' : ''}</span><label class="supervisor-task-duration"><span>时长</span><input class="hs-input" type="number" min="1" max="180" step="1" value="${escapeHtml(task.duration)}" data-task-duration="${escapeHtml(task.id)}" aria-label="${escapeHtml(task.title)}预计作业分钟" ${busy || done ? 'disabled' : ''}><span>分</span></label></div></div>`;
  }).join('');
  target.querySelectorAll('[data-remove-task]').forEach((btn) => btn.addEventListener('click', () => {
    void removeTemporaryTask(btn.dataset.removeTask);
  }));
  if (footer) {
    footer.hidden = false;
    footer.innerHTML = `
      <span class="supervisor-prep-footer-meta">已选 <strong>${state.tasks.length} 项</strong>巡检任务 · 班组 <strong>${state.workerCount} 名队员</strong></span>
      <button type="button" class="hs-button primary" data-prep-run-schedule ${busy ? 'disabled' : ''}>${state.schedule?.available ? '重新生成排班方案' : '生成 4 套排班对比方案 →'}</button>
    `;
    footer.querySelector('[data-prep-run-schedule]')?.addEventListener('click', () => void runSchedule());
  }
  target.querySelectorAll('[data-task-duration]').forEach((input) => input.addEventListener('change', () => {
    const duration = Number(input.value);
    if (!Number.isInteger(duration) || duration < 1 || duration > 180) { input.reportValidity(); return; }
    const overrides = readDurationOverrides();
    overrides[input.dataset.taskDuration] = duration;
    try { sessionStorage.setItem(scopedTaskSettingKey('heatshield-task-durations-v1'), JSON.stringify({ date: state.taskPayload?.date, scenarioId, values: overrides })); } catch { /* optional storage */ }
    applyDurationOverrides(overrides);
    forgetCompletedScheduleJob();
    state.schedule = null;
    state.scheduleJob = null;
    if (state.dailyPlan?.status === 'CONFIRMED') state.dailyPlan = { status: 'STALE', plan: null, stale_reason: 'task_content_changed' };
    taskUpdatePromise = taskUpdatePromise.then(() => syncDailyPlanTaskSet({ taskContentChanged: true }));
    state.dailyPlanNotice = { tone: '', text: '时长已更新，请重新排程。' };
    renderSchedule();
    renderOverview();
  }));
}

function readDurationOverrides() {
  try {
    const saved = readScopedTaskSetting('heatshield-task-durations-v1');
    return saved?.date === state.taskPayload?.date && saved?.scenarioId === scenarioId && saved.values && typeof saved.values === 'object' ? saved.values : {};
  } catch { return {}; }
}

function scopedTaskSettingKey(key) {
  return scenarioId ? `${key}:${scenarioId}` : key;
}

function readScopedTaskSetting(key) {
  return JSON.parse(sessionStorage.getItem(scopedTaskSettingKey(key)) || sessionStorage.getItem(key));
}

function applyDurationOverrides(overrides = readDurationOverrides()) {
  state.tasksRaw = state.tasksRaw.map((task) => {
    const duration = Number(overrides[task.task_id]);
    return Number.isInteger(duration) && duration >= 1 && duration <= 180
      ? { ...task, service_minutes: duration, provenance: { ...task.provenance, planned_duration_override_minutes: duration, duration_basis: 'SUPERVISOR_SCENARIO_ASSUMPTION' } } : task;
  });
  state.tasks = state.tasksRaw.map(supervisorTaskView);
}

function applyWindowOverride(value = null) {
  if (!value) {
    try {
      const saved = readScopedTaskSetting('heatshield-task-window-v1');
      if (saved?.date === state.taskPayload?.date && saved.scenarioId === scenarioId) value = saved.end;
    } catch { /* optional storage */ }
  }
  if (!/^\d{2}:\d{2}$/.test(value || '') || value <= (state.taskPayload?.shift_start || '00:00')) return;
  state.taskPayload = { ...state.taskPayload, shift_end: value };
  state.tasksRaw = state.tasksRaw.map((task) => ({ ...task, latest: value, latest_finish: value,
    provenance: { ...task.provenance, finish_window_override: value, window_basis: 'SUPERVISOR_SCENARIO_ASSUMPTION' } }));
  state.tasks = state.tasksRaw.map(supervisorTaskView);
}

function renderSchedule() {
  renderScheduleTaskList();
  renderWorkflow();
  const summary = state.schedule;
  const stale = state.dailyPlan?.status === 'STALE';
  const confirmedPlan = state.dailyPlan?.status === 'CONFIRMED' && !summary?.available ? state.dailyPlan.plan : null;
  const confirmedTasks = Array.isArray(confirmedPlan?.tasks)
    ? confirmedPlan.tasks.slice().sort((left, right) => Number(left.order) - Number(right.order)) : [];
  const preparation = $('#supervisor-preparation');
  if (preparation) {
    preparation.open = true;
  }
  setText('#supervisor-schedule-title', '方案比较');
  setText('#supervisor-schedule-completion', summary?.available && !stale ? `${summary.rows.length} 套` : '');
  $('#supervisor-schedule-completion').hidden = !summary?.available || stale;
  $('#supervisor-metric-notes').hidden = !summary?.available || stale;
  $('#supervisor-comparison-details').hidden = !state.tasks.length && !summary;
  $('.supervisor-comparison-card').hidden = !state.tasks.length && !summary && !confirmedPlan;
  const status = $('#supervisor-schedule-status');
  if (status) {
    const tone = stale ? 'danger' : state.dailyPlanNotice?.tone || (state.errors.schedule ? 'danger' : '');
    status.className = `hs-notice ${tone === 'warning' ? 'danger' : tone}`;
    const statusText = stale ? '任务已变化，请重新排程。' : state.dailyPlanNotice?.text || state.errors.schedule
      || (summary?.available ? '' : summary ? '部分任务未安排，请检查地点与作业时段。' : '');
    status.textContent = statusText;
    status.hidden = !statusText;
  }
  renderDailyPlanSummary();
  const chosen = stale ? null : selectedScheduleVariant(summary);
  const chosenMetrics = chosen?.metrics || {};
  const canConfirm = variantCanBeConfirmed(chosen);
  const benefit = $('#supervisor-selected-benefit');
  if (benefit) {
    benefit.hidden = !chosen && !confirmedPlan;
    const quickDisabled = state.scheduleWatching || Boolean(pendingScheduleJob()) || stale || !summary?.available || !summary.scheduleRunId || !summary.currentSelectionMethod || !canConfirm;
    const quickLabel = state.dailyPlan?.status === 'CONFIRMED' ? '更新下发' : '确认下发';
    benefit.innerHTML = chosen ? `<div class="hs-row-between supervisor-benefit-bar"><div class="hs-row"><strong class="supervisor-chosen-title">${escapeHtml(strategyLabel(chosen.method))}</strong><span class="hs-status ${canConfirm ? 'success' : 'danger'}">${canConfirm ? '预计全部按时' : '暂不可下发'}</span></div><button type="button" class="hs-button primary supervisor-quick-confirm" data-quick-confirm ${quickDisabled ? 'disabled' : ''}>${escapeHtml(quickLabel)}</button></div>`
      : confirmedPlan ? `<div class="hs-row-between"><strong>${escapeHtml(strategyLabel(confirmedPlan.selected_strategy))}</strong><span class="hs-status success">已下发</span></div>` : '';
    benefit.querySelector('[data-quick-confirm]')?.addEventListener('click', confirmDailyPlan);
  }
  $('.supervisor-schedule-result').hidden = !chosen && !confirmedPlan;
  const exceptionPanel = $('#supervisor-schedule-exceptions');
  if (exceptionPanel) {
    const issues = scheduleTaskIssues(chosen, state.tasks);
    const bound = serviceWindowConstraint(state.tasks, $('#supervisor-schedule-start')?.value,
      state.taskPayload?.shift_end);
    exceptionPanel.hidden = !chosen || canConfirm;
    exceptionPanel.innerHTML = chosen && !canConfirm ? `<strong>请核对任务与时限</strong>${bound ? `<p>作业需 ${escapeHtml(minutes(bound.serviceMinutes))}，可用时段 ${escapeHtml(minutes(bound.windowMinutes))}。</p>` : ''}<div class="hs-list">${issues.map((issue) => {
      const deadline = /^\d{2}:\d{2}$/.test(String(issue.deadline || '')) ? issue.deadline : utcLocalTime(issue.deadline, '待核对');
      const late = issue.latenessMinutes === null ? '超时分钟待核对'
        : issue.latenessMinutes > 0 ? `预计超时 ${number(issue.latenessMinutes, 1)} 分钟` : '记录超时 0 分钟';
      return `<div class="hs-list-item"><strong>${escapeHtml(issue.title)}</strong><span class="hs-status warning">${escapeHtml(issue.reason)}</span><p class="hs-small">计划完工 ${escapeHtml(utcLocalTime(issue.finishUtc, '暂无完成记录'))} · 截止 ${escapeHtml(deadline || '待核对')} · ${escapeHtml(late)}</p></div>`;
    }).join('') || '<p>时限记录不完整，请重新排程。</p>'}</div>` : '';
  }
  const metrics = $('#supervisor-schedule-metrics');
  if (metrics) {
    const data = chosen ? [
      ['预计完成 / 按时', `${integer(chosen.completed?.length)} / ${chosen.onTime === null ? '未知' : integer(chosen.onTime)} 项`, `共 ${integer(summary.total)} 项任务`],
      ['总耗时', metricValue(chosenMetrics.elapsed_minutes, minutes), `移动 ${metricValue(chosenMetrics.travel_minutes, minutes)} · 作业 ${metricValue(chosenMetrics.service_minutes, minutes)} · 等待 ${metricValue(chosenMetrics.waiting_minutes, minutes)}`],
      ['总距离', metricValue(chosenMetrics.distance_km, distance), comparisonDelta(chosen, 'distance_km', distance)],
      ['累计 RHES 代理', metricValue(chosenMetrics.total_exposure), comparisonDelta(chosen, 'total_exposure', (value) => number(value, 1), { percent: true })],
    ] : [];
    metrics.innerHTML = data.map(([label, value, support]) => `<div class="hs-metric"><span class="hs-label">${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong><span class="hs-small hs-muted">${escapeHtml(support)}</span></div>`).join('');
  }
  renderVisualPreview(chosen, summary);
  const order = $('#supervisor-recommended-order');
  const sequence = chosen?.sequence || confirmedTasks.map((task) => task.task_id);
  $('.supervisor-order-block').hidden = stale || !sequence.length;
  const orderLabel = $('#supervisor-order-label');
  if (orderLabel) orderLabel.textContent = stale ? ''
    : confirmedPlan ? '已确认并下发的任务顺序'
    : '任务顺序';
  if (order) order.innerHTML = stale ? ''
    : sequence.length ? sequence.map((id, index) => {
      const confirmedTask = confirmedTasks.find((task) => String(task.task_id) === String(id));
      const name = confirmedTask ? taskDisplayName(confirmedTask, index)
        : state.tasks.find((task) => String(task.id) === String(id))?.title || `任务地点 ${index + 1}`;
      return `<span class="supervisor-order-step">${escapeHtml(name)}</span>${index < sequence.length - 1 ? '<span class="supervisor-order-arrow">→</span>' : ''}`;
    }).join('') : '';
  const timeline = $('#supervisor-schedule-timeline');
  if (timeline) {
    const events = chosen?.timeline || [];
    timeline.innerHTML = events.length ? events.map((event) => {
      const late = finiteNumber(event.lateness_minutes);
      const timing = String(event.status || '').toLowerCase() !== 'done' ? '未安排'
        : late === null ? '时限状态未知'
          : late > 0 ? late < 1 ? '预计超时不足 1 分钟' : `预计迟到 ${minutes(late)}` : '预计按时';
      const tone = Number.isFinite(late) && late > 0 ? 'warning' : '';
      const isRest = Boolean(event.kind);
      const taskName = isRest
        ? '模拟降温休息点（非真实驿站）'
        : (state.tasks.find((task) => String(task.id) === String(event.task_id))?.title || '任务地点');
      const workerPrefix = event.worker_label && (chosen?.nWorkers || 1) > 1 ? `${event.worker_label} · ` : '';
      const arrival = utcLocalTime(event.arrival_utc, '暂不可用');
      const start = utcLocalTime(event.service_start_utc, '暂不可用');
      const finish = utcLocalTime(event.departure_utc, '暂不可用');
      const task = state.tasks.find((item) => String(item.id) === String(event.task_id));
      const deadline = isRest ? '实验休息节点' : (task?.end || '待核对');
      return `<div class="hs-list-item supervisor-timeline-item"><span class="supervisor-timeline-time">${escapeHtml(start)}</span><div><div class="hs-row-between"><strong>${escapeHtml(workerPrefix + taskName)}</strong><span class="hs-status ${isRest ? '' : tone}">${escapeHtml(isRest ? '模拟降温' : timing.replace('迟到', '超时'))}</span></div><p class="hs-small hs-muted">${escapeHtml(start)}–${escapeHtml(finish)} · ${escapeHtml(isRest ? deadline : `截止 ${deadline}`)}${Number.isFinite(Number(event.rhes_at_arrival)) ? ` · 到站 RHES ${number(event.rhes_at_arrival, 1)}` : ''}</p><details class="supervisor-timeline-details"><summary>耗时明细</summary><div class="supervisor-timeline-parts"><span>到达 ${escapeHtml(arrival)}</span><span>移动 ${escapeHtml(metricValue(event.travel_minutes, minutes))}</span><span>${isRest ? '休息' : '作业'} ${escapeHtml(metricValue(event.service_minutes, minutes))}</span><span>等待 ${escapeHtml(metricValue(event.waiting_minutes, minutes))}</span></div></details></div></div>`;
    }).join('') : confirmedTasks.length ? confirmedTasks.map((task, index) => {
      const start = task.planned_start_utc ? utcLocalTime(task.planned_start_utc, '暂不可用') : localTime(task.planned_start, '暂不可用');
      const finish = task.planned_finish_utc ? utcLocalTime(task.planned_finish_utc, '暂不可用') : localTime(task.planned_finish, '暂不可用');
      const location = managementLocationLabel({ location: {
        name: task.location_name || task.location?.name,
        resolved: finiteNumber(task.lon ?? task.location?.longitude) !== null && finiteNumber(task.lat ?? task.location?.latitude) !== null,
      } });
      return `<div class="hs-list-item supervisor-timeline-item"><span class="supervisor-timeline-time">${escapeHtml(start)}</span><div><div class="hs-row-between"><strong>${escapeHtml(taskDisplayName(task, index))}</strong><span class="hs-status">已确认时段</span></div><p class="hs-small hs-muted">计划开工 ${escapeHtml(start)} → 完工 ${escapeHtml(finish)}</p><div class="supervisor-timeline-parts"><span>作业 ${escapeHtml(metricValue(task.duration_minutes, minutes))}</span><span>${escapeHtml(location)}</span></div></div></div>`;
    }).join('') : '<p class="hs-small hs-muted">尚无可查看的作业时间线。</p>';
  }
  const rest = $('#supervisor-rest-summary');
  if (rest) {
    const restCount = finiteNumber(chosen?.metrics?.rest_periods) || 0;
    rest.innerHTML = chosen && restCount > 0 ? `<strong>${escapeHtml(variantRestText(chosen))}</strong>` : '';
  }
  renderComparison();
  const confirm = $('#supervisor-daily-plan-confirm');
  if (confirm) {
    confirm.textContent = state.dailyPlan?.status === 'CONFIRMED' ? '更新下发' : '确认下发';
    confirm.disabled = state.scheduleWatching || Boolean(pendingScheduleJob()) || stale || !summary?.available || !summary.scheduleRunId || !summary.currentSelectionMethod || !canConfirm;
  }
  const selectionStatus = $('#supervisor-selection-status');
  if (selectionStatus) {
    selectionStatus.textContent = confirmedPlan ? '已下发 · 仍有效'
      : summary?.currentSelectionMethod ? canConfirm ? '待下发' : '请处理时限问题'
      : summary?.available ? '请选择方案' : '';
  }
}

function rhesToneColor(rhes) {
  const v = Number(rhes);
  if (!Number.isFinite(v)) return '#64748b';
  if (v < 45) return '#2b8cbe';
  if (v < 58) return '#4f9a93';
  if (v < 68) return '#7fbc41';
  if (v < 76) return '#e6ab02';
  if (v < 83) return '#d95f02';
  return '#b32424';
}

const WORKER_STROKE_COLORS = ['#1677ff', '#52c41a', '#722ed1', '#fa8c16'];

function renderVisualPreview(chosen, summary) {
  const container = $('#supervisor-visual-preview');
  if (!container) return;
  if (!chosen || state.dailyPlan?.status === 'STALE') {
    container.hidden = true;
    container.innerHTML = '';
    return;
  }
  container.hidden = false;

  const depot = state.taskPayload?.depot_lonlat;
  const legs = Array.isArray(chosen.legs) ? chosen.legs : [];
  const restStops = Array.isArray(chosen.restStops) ? chosen.restStops : [];
  const timelineEvents = (chosen.timeline || []).filter((e) => e.status === 'done' && !e.kind);
  const byTaskId = new Map(state.tasks.map((t) => [String(t.id), t]));
  const eventByTaskId = new Map(timelineEvents.map((e) => [String(e.task_id), e]));

  // Gather coordinates for SVG trajectory map
  const allLonLat = [];
  if (Array.isArray(depot) && depot.length === 2 && Number.isFinite(Number(depot[0]))) {
    allLonLat.push([Number(depot[0]), Number(depot[1])]);
  }
  legs.forEach((lg) => {
    (lg.coords || []).forEach((pt) => {
      if (Array.isArray(pt) && pt.length === 2) allLonLat.push([Number(pt[0]), Number(pt[1])]);
    });
  });
  state.tasks.forEach((t) => {
    if (t.location?.resolved) allLonLat.push([Number(t.location.longitude), Number(t.location.latitude)]);
  });
  restStops.forEach((st) => {
    if (Number.isFinite(Number(st.lon)) && Number.isFinite(Number(st.lat))) {
      allLonLat.push([Number(st.lon), Number(st.lat)]);
    }
  });

  let svgMarkup = '<div class="supervisor-preview-empty">暂无轨迹坐标</div>';
  if (allLonLat.length >= 2) {
    const lons = allLonLat.map((p) => p[0]);
    const lats = allLonLat.map((p) => p[1]);
    const minLon = Math.min(...lons), maxLon = Math.max(...lons);
    const minLat = Math.min(...lats), maxLat = Math.max(...lats);
    const W = 380, H = 248, pad = 28;
    const cosLat = Math.cos(((minLat + maxLat) * 0.5 * Math.PI) / 180);
    const spanX = Math.max((maxLon - minLon) * cosLat, 0.002);
    const spanY = Math.max(maxLat - minLat, 0.002);
    const scale = Math.min((W - 2 * pad) / spanX, (H - 2 * pad) / spanY);
    const offsetX = (W - spanX * scale) * 0.5;
    const offsetY = (H - spanY * scale) * 0.5;
    const proj = (lon, lat) => [
      (offsetX + (lon - minLon) * cosLat * scale).toFixed(1),
      (H - offsetY - (lat - minLat) * scale).toFixed(1),
    ];

    const polylines = legs.map((lg, idx) => {
      const pts = Array.isArray(lg.coords) && lg.coords.length >= 2 ? lg.coords : [];
      if (!pts.length) return '';
      const wIdx = Math.max(0, (Number(lg.worker_id) || 1) - 1) % WORKER_STROKE_COLORS.length;
      const stroke = WORKER_STROKE_COLORS[wIdx];
      const d = pts.map(([lo, la], i) => `${i === 0 ? 'M' : 'L'}${proj(lo, la).join(',')}`).join(' ');
      return `<path d="${d}" fill="none" stroke="#ffffff" stroke-width="5.2" stroke-linecap="round" stroke-linejoin="round" opacity="0.9"/><path d="${d}" fill="none" stroke="${stroke}" stroke-width="2.9" stroke-linecap="round" stroke-linejoin="round" opacity="${0.92 - Math.min(idx * 0.03, 0.2)}"/>`;
    }).join('');

    let depotMarker = '';
    if (Array.isArray(depot) && depot.length === 2) {
      const [dx, dy] = proj(Number(depot[0]), Number(depot[1]));
      depotMarker = `<g class="supervisor-svg-depot"><rect x="${(Number(dx) - 7).toFixed(1)}" y="${(Number(dy) - 7).toFixed(1)}" width="14" height="14" rx="3" fill="#172536" stroke="#ffffff" stroke-width="2"/><title>集结起点</title></g>`;
    }

    const restMarkers = restStops.map((st, idx) => {
      if (!Number.isFinite(Number(st.lon)) || !Number.isFinite(Number(st.lat))) return '';
      const [rx, ry] = proj(Number(st.lon), Number(st.lat));
      return `<g><polygon points="${rx},${Number(ry) - 8} ${Number(rx) + 8},${ry} ${rx},${Number(ry) + 8} ${Number(rx) - 8},${ry}" fill="#0ea5e9" stroke="#ffffff" stroke-width="1.8"/><title>${escapeHtml(st.label || `模拟降温点 ${idx + 1}`)}</title></g>`;
    }).join('');

    const seqList = chosen.sequence || [];
    const taskNodes = seqList.map((tid, idx) => {
      const task = byTaskId.get(String(tid));
      if (!task?.location?.resolved) return '';
      const ev = eventByTaskId.get(String(tid));
      const rhes = ev?.rhes_at_arrival;
      const fill = rhesToneColor(rhes);
      const [tx, ty] = proj(Number(task.location.longitude), Number(task.location.latitude));
      const shortName = String(task.location.name || task.title || tid).slice(0, 6);
      const labelY = Number(ty) < 38 ? Number(ty) + 21 : Number(ty) - 13;
      return `<g><circle cx="${tx}" cy="${ty}" r="10.5" fill="${fill}" stroke="#ffffff" stroke-width="2.2"/><text x="${tx}" y="${(Number(ty) + 3.8).toFixed(1)}" text-anchor="middle" fill="#ffffff" font-size="10.5" font-weight="700">${idx + 1}</text><text x="${tx}" y="${labelY.toFixed(1)}" text-anchor="middle" fill="#1e293b" font-size="10.5" font-weight="650" paint-order="stroke" stroke="#ffffff" stroke-width="3" stroke-linejoin="round">${escapeHtml(shortName)}</text><title>${escapeHtml(`${idx + 1}. ${task.title}${Number.isFinite(Number(rhes)) ? ` · 到站 RHES ${number(rhes, 1)}` : ''}`)}</title></g>`;
    }).join('');

    const workerLegend = chosen.nWorkers > 1
      ? `<div class="supervisor-svg-legend">${chosen.workerPlans.map((wp, idx) => `<span><i style="background:${WORKER_STROKE_COLORS[idx % WORKER_STROKE_COLORS.length]}"></i>${escapeHtml(wp.worker_label || `${idx + 1}号队员`)}</span>`).join('')}<span><i class="is-depot"></i>起点</span></div>`
      : `<div class="supervisor-svg-legend"><span><i class="is-depot"></i>起点</span><span><i style="background:#2b8cbe"></i>低热林荫</span><span><i style="background:#d95f02"></i>高温暴晒</span>${restStops.length ? '<span><i style="background:#0ea5e9"></i>模拟降温点</span>' : ''}</div>`;

    svgMarkup = `<svg class="supervisor-route-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="巡检路网轨迹与顺序示意图">${polylines}${depotMarker}${restMarkers}${taskNodes}</svg>${workerLegend}`;
  }

  // Exposure breakdown: Baseline vs Chosen
  const baseline = summary?.variants?.[summary?.baselineMethod];
  const baseTravelExpo = finiteNumber(baseline?.metrics?.travel_exposure) ?? 0;
  const baseTaskExpo = finiteNumber(baseline?.metrics?.task_exposure) ?? 0;
  const baseTotalExpo = Math.max(baseTravelExpo + baseTaskExpo, 1);
  const curTravelExpo = finiteNumber(chosen.metrics?.travel_exposure) ?? 0;
  const curTaskExpo = finiteNumber(chosen.metrics?.task_exposure) ?? 0;
  const curTotalExpo = curTravelExpo + curTaskExpo;
  const maxTotalExpo = Math.max(baseTotalExpo, curTotalExpo, 1);
  const savedPct = baseTotalExpo > 1 ? ((1 - curTotalExpo / baseTotalExpo) * 100) : 0;

  const stopBars = (chosen.sequence || []).map((tid, idx) => {
    const task = byTaskId.get(String(tid));
    const ev = eventByTaskId.get(String(tid));
    const rhes = finiteNumber(ev?.rhes_at_arrival);
    const widthPct = rhes !== null ? Math.max(12, Math.min(100, rhes)) : 0;
    const timeText = ev?.service_start_utc ? utcLocalTime(ev.service_start_utc, '') : '';
    const workerTag = chosen.nWorkers > 1 && ev?.worker_label ? `<em class="supervisor-worker-tag">${escapeHtml(ev.worker_label)}</em>` : '';
    const roadTitle = task?.location?.name || task?.title || tid;
    return `<div class="supervisor-stop-bar-row"><div class="supervisor-stop-bar-meta"><span><strong>${idx + 1}. ${escapeHtml(roadTitle)}</strong>${workerTag}</span><span>${timeText ? `${escapeHtml(timeText)} · ` : ''}RHES <strong>${rhes !== null ? number(rhes, 1) : '—'}</strong></span></div><div class="supervisor-stop-bar-track"><span style="width:${widthPct.toFixed(1)}%;background:${rhesToneColor(rhes)}"></span></div></div>`;
  }).join('');

  const workerFairnessBlock = chosen.nWorkers > 1 && chosen.workerPlans.length
    ? `<div class="supervisor-fairness-box"><div class="hs-row-between"><strong>班组热负荷均衡分配（Min-Max 协同）</strong><span class="hs-status success">队员极差 ${number(chosen.metrics?.exposure_imbalance_pct ?? 0, 1)}%</span></div><div class="supervisor-fairness-bars">${(() => {
      const maxW = Math.max(...chosen.workerPlans.map((w) => Number(w.total_exposure) || 0), 1);
      return chosen.workerPlans.map((wp, idx) => {
        const wExpo = Number(wp.total_exposure) || 0;
        const pct = Math.max(10, (wExpo / maxW) * 100);
        const stroke = WORKER_STROKE_COLORS[idx % WORKER_STROKE_COLORS.length];
        return `<div class="supervisor-fairness-row"><div class="hs-row-between"><span><strong>${escapeHtml(wp.worker_label)}</strong> · ${escapeHtml((wp.sequence || []).join('→'))}</span><span>${escapeHtml(distance(wp.distance_km))} · ${escapeHtml(minutes(wp.elapsed_minutes))} · <strong>${number(wExpo, 0)}</strong></span></div><div class="supervisor-stop-bar-track"><span style="width:${pct.toFixed(1)}%;background:${stroke}"></span></div></div>`;
      }).join('');
    })()}</div></div>`
    : '';

  container.innerHTML = `
    <div class="supervisor-preview-card">
      <div class="hs-row-between"><p class="hs-label">真实路网巡检轨迹预览</p><span class="hs-small hs-muted">${chosen.nWorkers > 1 ? `${chosen.nWorkers}人并行班组` : '按到站时段着色'}</span></div>
      ${svgMarkup}
    </div>
    <div class="supervisor-preview-card">
      <div class="hs-row-between"><p class="hs-label">热暴露构成与错峰时序拆解</p>${savedPct > 0.05 ? `<span class="supervisor-saving-pill">较基准降低 ${number(savedPct, 1)}%</span>` : ''}</div>
      <div class="supervisor-stack-compare">
        ${baseline && baseline.method !== chosen.method ? `<div class="supervisor-stack-row"><div class="hs-row-between"><span>常规最短距离基准</span><strong>${number(baseTotalExpo, 1)}</strong></div><div class="supervisor-stack-track"><span class="is-travel" style="width:${((baseTravelExpo / maxTotalExpo) * 100).toFixed(1)}%" title="行进暴露 ${number(baseTravelExpo, 1)}"></span><span class="is-service" style="width:${((baseTaskExpo / maxTotalExpo) * 100).toFixed(1)}%" title="驻点作业暴露 ${number(baseTaskExpo, 1)}"></span></div></div>` : ''}
        <div class="supervisor-stack-row"><div class="hs-row-between"><span>${escapeHtml(strategyLabel(chosen.method))}（当前选中）</span><strong>${number(curTotalExpo, 1)}</strong></div><div class="supervisor-stack-track"><span class="is-travel" style="width:${((curTravelExpo / maxTotalExpo) * 100).toFixed(1)}%" title="行进暴露 ${number(curTravelExpo, 1)}"></span><span class="is-service" style="width:${((curTaskExpo / maxTotalExpo) * 100).toFixed(1)}%" title="驻点作业暴露 ${number(curTaskExpo, 1)}"></span></div><div class="supervisor-stack-legend"><span><i class="is-travel"></i>行进暴露 ${number(curTravelExpo, 0)}</span><span><i class="is-service"></i>作业暴露 ${number(curTaskExpo, 0)}</span></div></div>
      </div>
      <div class="supervisor-stop-bars">${stopBars}</div>
      ${workerFairnessBlock}
    </div>
  `;
}

function renderComparison() {
  const table = $('#supervisor-comparison-table');
  const rows = state.schedule?.rows || [];
  if (!table) return;
  if (state.dailyPlan?.status === 'STALE') {
    table.innerHTML = '<caption class="supervisor-comparison-empty">任务已变动，请重新排程。</caption>';
    return;
  }
  if (state.dailyPlan?.status === 'CONFIRMED' && !state.schedule?.available) {
    table.innerHTML = '<caption class="supervisor-comparison-empty">已下发，点击「生成方案」可重新对比</caption>';
    return;
  }
  if (!rows.length) { table.innerHTML = '<caption class="supervisor-comparison-empty">暂无方案</caption>'; return; }
  table.innerHTML = `<thead><tr><th scope="col">方案</th><th scope="col">完成 / 按时</th><th scope="col">总耗时</th><th scope="col">距离</th><th scope="col">累计 RHES</th><th scope="col">休息</th></tr></thead><tbody>${rows.map((row) => {
    const variant = state.schedule.variants[row.method];
    const metrics = variant?.metrics || {};
    const recommended = row.method === state.schedule?.systemRecommendedMethod;
    const selected = row.method === state.schedule?.currentSelectionMethod;
    const adopted = state.dailyPlan?.status === 'CONFIRMED'
      && row.method === state.dailyPlan.plan?.selected_strategy;
    const violation = variantViolations(variant);
    const resultText = `${variant?.completed?.length ?? row.completed} / ${variant?.onTime == null ? '未知' : variant.onTime} 项`;
    return `<tr class="${selected ? 'is-user-selected' : ''}" data-strategy="${escapeHtml(row.method)}">
      <td data-label="方案"><label class="supervisor-strategy-choice"><input type="radio" name="supervisor-strategy" value="${escapeHtml(row.method)}" aria-label="选择${escapeHtml(row.label)}" ${selected ? 'checked' : ''}><span>${escapeHtml(row.label)}</span>${adopted ? '<span class="supervisor-adopted-badge">已下发</span>' : recommended ? '<span class="supervisor-strategy-badge">推荐</span>' : ''}</label></td>
      <td data-label="完成 / 按时"><strong>${escapeHtml(resultText)}</strong>${violation === null ? '<small>时限未知</small>' : violation > 0 ? `<small class="hs-error">${escapeHtml(violation)} 项超时</small>` : ''}</td>
      <td data-label="总耗时"><strong>${escapeHtml(metricValue(metrics.elapsed_minutes, minutes))}</strong><small>${escapeHtml(comparisonDelta(variant, 'elapsed_minutes', minutes))}</small></td>
      <td data-label="距离"><strong>${escapeHtml(metricValue(metrics.distance_km, distance))}</strong><small>${escapeHtml(comparisonDelta(variant, 'distance_km', distance))}</small></td>
      <td data-label="累计 RHES"><strong>${escapeHtml(metricValue(metrics.total_exposure))}</strong><small>${escapeHtml(comparisonDelta(variant, 'total_exposure', (value) => number(value, 1), { percent: true }))}</small></td>
      <td data-label="休息"><strong class="supervisor-rest-value">${escapeHtml(variantRestText(variant))}</strong></td>
    </tr>`;
  }).join('')}</tbody>`;
  table.querySelectorAll('[data-strategy]').forEach((row) => {
    const choose = () => {
      if (!state.schedule?.variants?.[row.dataset.strategy]) return;
      const restoreFocus = document.activeElement === row.querySelector('input');
      state.dailyPlanNotice = null;
      state.schedule.currentSelectionMethod = row.dataset.strategy;
      saveScheduleSelection(state.scheduleJob?.job_id, row.dataset.strategy);
      renderSchedule();
      if (restoreFocus) table.querySelector('input:checked')?.focus({ preventScroll: true });
    };
    row.addEventListener('click', (event) => {
      if (event.target.closest('input,button,a')) return;
      choose();
    });
    row.querySelector('input')?.addEventListener('change', choose);
  });
}

function trendChart(label, rows, metric, unit) {
  if (rows.length < 2) return '<div class="analysis-trend-empty">暂无趋势数据</div>';
  const values = rows.map((row) => row[metric]);
  const low = Math.min(...values), high = Math.max(...values), span = high - low || 1;
  const bars = rows.map((row) => {
    const value = row[metric];
    const height = 18 + ((value - low) / span) * 72;
    const shown = unit === '%' ? String(Math.round(value)) : value.toFixed(1);
    return `<span class="analysis-trend-bar" style="--bar-height:${height.toFixed(1)}%" title="${escapeHtml(`${row.time} ${label} ${shown}${unit}`)}"></span>`;
  }).join('');
  const ticks = [0, Math.floor((rows.length - 1) / 3), Math.floor((rows.length - 1) * 2 / 3), rows.length - 1];
  const axis = [...new Set(ticks)].map((index) => `<span>${escapeHtml(rows[index].time)}</span>`).join('');
  const format = (value) => unit === '%' ? String(Math.round(value)) : value.toFixed(1);
  return `<div class="analysis-trend"><div class="analysis-trend-head"><strong>${escapeHtml(label)}</strong><span>${format(low)}${unit}–${format(high)}${unit}</span></div><div class="analysis-trend-bars" role="img" aria-label="未来24小时${escapeHtml(label)}趋势">${bars}</div><div class="analysis-trend-axis">${axis}</div></div>`;
}

function renderDailyPlanSummary() {
  const planState = state.dailyPlan || { status: 'UNSCHEDULED' };
  const isStale = planState.status === 'STALE';
  const computedReady = Boolean(state.schedule?.available) && !isStale;
  const runBtn = $('#supervisor-run-schedule');
  if (runBtn) {
    runBtn.textContent = computedReady ? '重新生成' : isStale ? '重新排程' : '生成方案';
    runBtn.classList.toggle('primary', !computedReady);
    runBtn.classList.toggle('is-spotlight', !computedReady && state.tasks.length > 0 && !state.scheduleWatching);
  }
  const target = $('#supervisor-daily-plan-summary');
  if (!target) return;
  const busy = state.scheduleWatching || Boolean(pendingScheduleJob());

  if (planState.status === 'STALE') {
    target.className = 'supervisor-daily-plan-summary hs-card is-stale-banner';
    target.innerHTML = `<div class="hs-row-between supervisor-next-bar"><div class="hs-row"><span class="supervisor-step-pill is-warn">需重排</span><h2>任务已变动</h2></div><button type="button" class="hs-button primary is-spotlight" data-inline-run-schedule ${busy ? 'disabled' : ''}>重新生成方案</button></div>`;
    target.querySelector('[data-inline-run-schedule]')?.addEventListener('click', () => void runSchedule());
    return;
  }

  if (planState.status === 'CONFIRMED' && planState.plan) {
    const plan = planState.plan;
    const order = plan.tasks?.map((task, index) => taskDisplayName(task, index)).join(' → ') || '';
    const updated = plan.selected_at ? utcLocalTime(plan.selected_at, '刚刚') : '';
    const workerTag = Number(plan.worker_count) > 1 ? ` · ${plan.worker_count}人班组` : '';
    const execSum = plan.execution_summary;
    const execBadge = execSum && execSum.total_count > 0
      ? ` · 完单 ${execSum.completed_count}/${execSum.total_count}`
      : '';
    target.className = 'supervisor-daily-plan-summary hs-card is-confirmed-handoff';
    target.innerHTML = `
      <div class="hs-row-between supervisor-next-bar">
        <div class="hs-row">
          <span class="supervisor-step-pill is-done">已下发</span>
          <h2>${escapeHtml(strategyLabel(plan.selected_strategy) + workerTag)}</h2>
        </div>
        <a class="hs-button primary supervisor-handoff-cta" href="/worker/">前往现场作业端 →</a>
      </div>
      ${order ? `<p class="supervisor-plan-order"><strong>${escapeHtml(order)}</strong><span class="hs-small hs-muted"> · ${escapeHtml(updated)}${escapeHtml(execBadge)}</span></p>` : ''}
    `;
    return;
  }

  const summary = state.schedule;
  const chosen = selectedScheduleVariant(summary);
  const canConfirm = Boolean(summary?.available && summary.scheduleRunId && summary.currentSelectionMethod && variantCanBeConfirmed(chosen));
  if (canConfirm) {
    target.className = 'supervisor-daily-plan-summary hs-card is-ready-confirm';
    target.innerHTML = `<div class="hs-row-between supervisor-next-bar"><div class="hs-row"><span class="supervisor-step-pill">第 2 / 3 步</span><h2>已预选推荐：${escapeHtml(strategyLabel(summary.currentSelectionMethod))}</h2></div><button type="button" class="hs-button primary is-spotlight" data-inline-confirm ${busy ? 'disabled' : ''}>确认下发</button></div>`;
    target.querySelector('[data-inline-confirm]')?.addEventListener('click', confirmDailyPlan);
    return;
  }

  if (summary?.available) {
    const switchCrewHint = state.workerCount < 2
      ? `<button type="button" class="hs-button primary is-spotlight" data-inline-upgrade-crew ${busy ? 'disabled' : ''}>切换 2 人协同并重排</button>`
      : `<button type="button" class="hs-button" data-inline-run-schedule ${busy ? 'disabled' : ''}>重新排程</button>`;
    target.className = 'supervisor-daily-plan-summary hs-card is-stale-banner';
    target.innerHTML = `<div class="hs-row-between supervisor-next-bar"><div class="hs-row"><span class="supervisor-step-pill is-warn">时限冲突</span><h2>当前人数无法准点完单</h2></div>${switchCrewHint}</div>`;
    target.querySelector('[data-inline-upgrade-crew]')?.addEventListener('click', () => {
      state.workerCountUserSet = true;
      state.workerCount = 2;
      const wc = $('#supervisor-worker-count');
      if (wc) wc.value = '2';
      void runSchedule();
    });
    target.querySelector('[data-inline-run-schedule]')?.addEventListener('click', () => void runSchedule());
    return;
  }

  if (state.tasks.length > 0 && state.tasks.every((t) => t.location.resolved)) {
    target.className = 'supervisor-daily-plan-summary hs-card is-ready-run';
    target.innerHTML = `<div class="hs-row-between supervisor-next-bar"><div class="hs-row"><span class="supervisor-step-pill">第 1 / 3 步</span><h2>已就绪 ${state.tasks.length} 项任务</h2></div><button type="button" class="hs-button primary is-spotlight" data-inline-run-schedule ${busy ? 'disabled' : ''}>生成方案</button></div>`;
    target.querySelector('[data-inline-run-schedule]')?.addEventListener('click', () => void runSchedule());
    return;
  }

  const status = planState.status === 'UNAVAILABLE' ? '暂不可用' : '待载入任务';
  const tone = planState.status === 'UNAVAILABLE' ? 'danger' : '';
  target.className = 'supervisor-daily-plan-summary hs-card';
  target.innerHTML = `<div class="hs-row-between"><h2>下发状态</h2><span class="hs-status ${tone}">${escapeHtml(status)}</span></div>`;
}

function currentProvenanceText(environment, nowMs = Date.now()) {
  return environment?.available
    ? `来源：${environment.source || '当前环境'} · ${freshnessLabel(environment.freshness, freshnessAgeSeconds(state.currentRaw?.retrieved_at_utc, nowMs))} · 观测 ${environment.observedAt || '时间未知'} · 取回 ${environment.retrievedAt || '时间未知'} · 有效时间 ${environment.validTime || '时间未知'}`
    : '当前环境来源暂不可用';
}

function forecastProvenanceText(nowMs = Date.now()) {
  const forecastRows = state.forecast?.forecast || [];
  return state.forecast?.available
    ? `预报来源：${sourceLabel(state.forecast.source)} · ${freshnessLabel(state.forecast.status, freshnessAgeSeconds(state.forecast.retrieved_at_utc, nowMs))} · 取回 ${utcLocalTime(state.forecast.retrieved_at_utc) || '时间未知'} · 覆盖 ${forecastRows[0]?.local_time || '时间未知'}–${forecastRows.at(-1)?.local_time || '时间未知'}`
    : '未来预报暂不可用';
}

function renderAnalysis(nowMs = Date.now()) {
  const target = $('#supervisor-analysis-summary');
  if (!target) return;
  const view = managementAnalysisVM();
  const planStale = state.dailyPlan?.status === 'STALE';
  const forecastRows = state.forecast?.forecast || [];
  const currentProvenance = currentProvenanceText(view.environment, nowMs);
  const forecastProvenance = forecastProvenanceText(nowMs);
  const baseline = publicBaselineInfo(state.currentRaw, state.forecast);
  const temperatureChart = trendChart('温度', view.forecast, 'temperature', '°C');
  const humidityChart = trendChart('湿度', view.forecast, 'humidity', '%');
  const taskRows = view.tasks.map((task) => `<div class="analysis-data-row"><span><strong>${escapeHtml(task.title)}</strong><small>${escapeHtml(task.time)}</small></span><span>${escapeHtml(task.location)}</span></div>`).join('');
  const locationRows = view.locations.map((place) => `<div class="analysis-data-row"><span>${escapeHtml(place.name)}</span><strong>${escapeHtml(`${place.count}项`)}</strong></div>`).join('');
  const attentionRows = view.attention.length
    ? view.attention.map((item) => `<div class="analysis-data-row"><span><strong>${escapeHtml(item.taskTitle || item.title)}</strong><small>${escapeHtml(item.text)}</small></span>${item.taskTitle ? `<span class="hs-status warning">${escapeHtml(item.title)}</span>` : ''}</div>`).join('')
    : '<div class="analysis-trend-empty">暂无需要处理的系统事项</div>';
  const scheduleRows = view.schedule?.rows || [];
  const comparison = planStale
    ? '<p class="hs-notice warning">今日任务已变化，旧方案已失效，请重新生成安排。</p>'
    : scheduleRows.length
    ? `<div class="hs-table-wrap"><table class="hs-table"><thead><tr><th>方案</th><th>完成</th><th>总距离</th><th>总行程</th><th>累计相对热暴露</th><th>峰值相对热暴露</th></tr></thead><tbody>${scheduleRows.map((row) => `<tr class="${row.method === state.dailyPlan?.plan?.selected_strategy ? 'is-user-selected' : ''}"><td>${escapeHtml(row.label)}${row.method === state.schedule?.systemRecommendedMethod ? ' · 系统建议' : ''}${row.method === state.dailyPlan?.plan?.selected_strategy ? ' · 今日采用' : ''}</td><td>${escapeHtml(`${row.completed}/${view.schedule.total}`)}</td><td>${escapeHtml(distance(row.distance))}</td><td>${escapeHtml(minutes(row.travel))}</td><td>${escapeHtml(number(row.exposure, 1))}</td><td>${escapeHtml(number(row.peak, 1))}</td></tr>`).join('')}</tbody></table></div>`
    : '<div class="analysis-trend-empty">尚无方案</div>';
  let differenceText = '';
  if (view.difference) {
    const distanceDelta = view.difference.distance;
    const exposureDelta = view.difference.exposure;
    const distanceText = Number.isFinite(distanceDelta)
      ? `总距离${distanceDelta < 0 ? '减少' : distanceDelta > 0 ? '增加' : '持平'}${distance(Math.abs(distanceDelta))}` : '';
    const exposureText = Number.isFinite(exposureDelta)
      ? `累计相对热暴露${exposureDelta < 0 ? '减少' : exposureDelta > 0 ? '增加' : '持平'}${number(Math.abs(exposureDelta), 1)}` : '';
    differenceText = [distanceText, exposureText].filter(Boolean).join('，');
  }
  target.innerHTML = `
    <article class="hs-card supervisor-analysis-card supervisor-analysis-wide">
      <div class="hs-row-between"><div><p class="hs-label">今日环境趋势</p><h2>${escapeHtml(view.environment.available ? view.environment.weather : '—')}</h2></div><span class="hs-status ${view.environment.available ? 'success' : 'warning'}">${view.environment.available ? '当前环境' : '暂不可用'}</span></div>
      <div class="analysis-current-metrics"><div><span>温度</span><strong>${escapeHtml(view.environment.temperature)}</strong></div><div><span>湿度</span><strong>${escapeHtml(view.environment.humidity)}</strong></div><div><span>相对热暴露态势</span><strong>${escapeHtml(view.environment.roadHeat)}</strong></div></div>
      <p class="hs-label">未来24小时</p>
      <div class="analysis-forecast-grid">${view.forecast.length < 2 ? '<div class="analysis-trend-empty analysis-forecast-empty">暂无趋势数据</div>' : `<div>${temperatureChart}</div><div>${humidityChart}</div>`}</div>
    </article>
    <article class="hs-card supervisor-analysis-card"><p class="hs-label">今日任务分析</p><h2>${escapeHtml(`${view.taskCount}项任务`)}</h2><div class="analysis-line"><span>需要处理</span><strong>${escapeHtml(`${view.attention.length}项`)}</strong></div><div class="analysis-line"><span>今日安排</span><strong>${escapeHtml(planStale ? '需重新安排' : view.adoptedStrategy)}</strong></div><div class="analysis-data-list">${taskRows || '<div class="analysis-trend-empty">暂无任务</div>'}</div></article>
    <article class="hs-card supervisor-analysis-card"><p class="hs-label">任务地点分布</p><h2>${escapeHtml(`${view.locations.length}处`)}</h2><div class="analysis-data-list">${locationRows || '<div class="analysis-trend-empty">暂无地点信息</div>'}</div><div class="analysis-attention-list"><strong>处理原因</strong>${attentionRows}</div></article>
    <article class="hs-card supervisor-analysis-card supervisor-analysis-wide"><p class="hs-label">调度方案比较</p><h2>${planStale ? '安排已失效' : view.schedule ? escapeHtml(`${view.schedule.completed}/${view.schedule.total}项已安排`) : '尚未生成安排'}</h2>${comparison}${!planStale && differenceText ? `<p class="analysis-comparison-summary">${escapeHtml(`${view.difference.label}较最短距离方案：${differenceText}。`)}</p>` : ''}</article>
  `;
  const city = state.map?.__hsCityStatus || {};
  const viewport = state.map?.__hsCityMeta?.statusMeta || {};
  const statusCounts = viewport.status_counts || {};
  const viewportCount = Object.values(statusCounts).reduce((sum, value) => sum + (Number(value) || 0), 0);
  const temporalName = String(viewport.temporal_class || '').includes('FORECAST') ? '未来预报'
    : String(viewport.temporal_class || '').includes('CURRENT') ? '当前环境' : '道路状态';
  const cityCard = document.createElement('article');
  cityCard.className = 'hs-card supervisor-analysis-card supervisor-analysis-wide';
  cityCard.innerHTML = `
    <p class="hs-label">杭州全城道路数据</p>
    <div class="analysis-data-list">
      <div class="analysis-data-row"><span>源道路 / 分析分段</span><strong>${escapeHtml(`${integer(city.source_roads)} / ${integer(city.analysis_segments)}`)}</strong></div>
      <div class="analysis-data-row"><span>完整静态输入</span><strong>${escapeHtml(integer(city.complete_required_inputs))}</strong></div>
      <div class="analysis-data-row"><span>链一致性核验</span><strong>${escapeHtml(integer(statusCounts.VALIDATED))}</strong></div>
      <div class="analysis-data-row"><span>实验性评估</span><strong>${escapeHtml(integer(statusCounts.EXPERIMENTAL_TRANSFER))}</strong></div>
      <div class="analysis-data-row"><span>输入齐全、暂无评分</span><strong>${escapeHtml(integer(statusCounts.UNSCORED_COMPLETE_INPUTS))}</strong></div>
      <div class="analysis-data-row"><span>必要输入缺失</span><strong>${escapeHtml(integer(statusCounts.MISSING_INPUT))}</strong></div>
      <div class="analysis-data-row"><span>计算失败</span><strong>${escapeHtml(integer(statusCounts.CALCULATION_FAILED))}</strong></div>
    </div>
    <p class="hs-small hs-muted">${viewportCount ? `统计范围：当前视窗（${temporalName}，有效时间 ${escapeHtml(localTime(viewport.valid_time || '', '未请求街道级评分'))}），不代表全城覆盖。` : '当前为城市概览，尚未请求街道级评分；灰色道路暂无评分，不代表低热暴露。'}</p>`;
  const technicalDetails = document.createElement('details');
  technicalDetails.className = 'hs-details supervisor-technical-details';
  technicalDetails.innerHTML = `<summary>数据与更新</summary>
    <p class="hs-small hs-muted supervisor-current-provenance">${escapeHtml(currentProvenance)}</p>
    <p class="hs-small hs-muted supervisor-forecast-provenance">${escapeHtml(forecastProvenance)}</p>
    <p class="hs-small hs-muted">RHES 是相对热暴露决策指标，不等同于医学或职业安全阈值。分数不是逐路传感器实测；西湖、淳安及未完成独立验证的区域仅作实验性评估。</p>${baseline.enabled ? `<p class="hs-small hs-muted">${escapeHtml(baseline.detail)} 运行配置：${escapeHtml(baseline.runtimeProfile)}。</p>` : ''}`;
  technicalDetails.append(cityCard);
  target.insertBefore(technicalDetails, target.children[1] || null);
}

function renderWorkflow() {
  const tasksReady = state.tasks.length > 0 && state.tasks.every((task) => task.location.resolved);
  const computed = state.schedule?.available === true;
  const confirmed = state.dailyPlan?.status === 'CONFIRMED';
  const steps = [
    { title: '任务', done: tasksReady },
    { title: '比较', done: computed || confirmed },
    { title: '下发', done: confirmed },
  ];
  const stepMarkup = steps.map((step, index) => `<li class="${step.done ? 'is-done' : ''}"><span class="supervisor-workflow-number" aria-hidden="true">${step.done ? '✓' : index + 1}</span><strong>${escapeHtml(step.title)}</strong></li>`).join('');
  const scheduleSteps = $('#supervisor-schedule-steps');
  if (scheduleSteps) scheduleSteps.innerHTML = stepMarkup;
  setText('#supervisor-workflow-action', confirmed ? '查看今日排班' : tasksReady ? '前往排班对比' : '＋ 新建巡检任务');
}

function scheduleInputSignature() {
  return JSON.stringify([scenarioId, state.taskPayload?.date, state.workerCount, state.includeRest, state.tasks.map((task) => ({
    id: task.id, location: task.location, duration: task.serviceMinutes,
    raw: state.tasksRaw.find((raw) => String(raw.task_id) === String(task.id)),
  }))]);
}

function renderScheduleJob(job = state.scheduleJob) {
  state.scheduleJob = job;
  const card = $('#supervisor-job-progress');
  if (!card) return;
  const pending = pendingScheduleJob();
  for (const selector of ['#supervisor-run-schedule', '#supervisor-add-task-open', '#supervisor-schedule-start', '#supervisor-worker-count', '#supervisor-include-rest']) {
    const node = $(selector);
    if (node) node.disabled = state.scheduleWatching || Boolean(pending);
  }
  const confirm = $('#supervisor-daily-plan-confirm');
  if (confirm && (state.scheduleWatching || pending)) confirm.disabled = true;
  card.hidden = !state.scheduleWatching && !pending;
  if (card.hidden) return;
  const completed = job?.completed_methods || [];
  const phase = job?.phase;
  const titles = { SUBMITTING: '正在提交任务', RECONNECTING: '正在恢复连接',
    CANCELLING: '正在停止后续方案计算', CANCELLED: '本次计算已取消',
    SUCCEEDED: '四套方案已完成', PARTIAL: '部分方案已完成', FAILED: '计算未完成' };
  setText('#supervisor-job-title', titles[job?.status] || `正在计算${STRATEGY_LABELS[phase] || '作业方案'}`);
  setText('#supervisor-job-count', `${completed.length} / 4 套方案`);
  setText('#supervisor-job-elapsed', Number.isFinite(job?.elapsed_seconds)
    ? `已用时 ${Math.floor(job.elapsed_seconds / 60)}分${Math.floor(job.elapsed_seconds % 60)}秒` : '');
  const steps = $('#supervisor-job-steps');
  if (steps) steps.innerHTML = Object.entries(STRATEGY_LABELS).map(([key, label]) =>
    `<li class="${completed.includes(key) ? 'is-done' : phase === key ? 'is-current' : ''}"><span aria-hidden="true">${completed.includes(key) ? '✓' : '○'}</span>${escapeHtml(label)}</li>`).join('');
  const cancel = $('#supervisor-job-cancel');
  if (cancel) { cancel.hidden = !pending; cancel.disabled = ['SUBMITTING', 'CANCELLING'].includes(job?.status); }
  const resume = $('#supervisor-job-resume');
  if (resume) resume.hidden = state.scheduleWatching || !pending;
}

async function runSchedule(resume = null) {
  if (await taskUpdatePromise === false) {
    state.errors.schedule = '任务变更暂未同步，请刷新后重新比较方案。';
    renderSchedule();
    return;
  }
  if (state.scheduleWatching) return;
  // Click handlers supply an Event; only a saved job record is a resume request.
  resume = resume?.id ? resume : pendingScheduleJob();
  if (resume && (resume.date !== shanghaiDate() || resume.scenarioId !== scenarioId)) return;
  const button = $('#supervisor-run-schedule');
  const status = $('#supervisor-schedule-status');
  function showStatus(text) {
    if (!status) return;
    status.textContent = text;
    status.hidden = false;
  }
  if (!resume && !state.tasks.length) { showStatus('请先添加任务。'); return; }
  if (!resume && state.taskPayload?.date !== shanghaiDate()) {
    showStatus('只能为今日任务排程。');
    return;
  }
  if (!resume && state.tasks.some((task) => !task.location.resolved)) { showStatus('请先确认任务地点。'); return; }
  if (resume?.completedAt && resume.inputSignature !== scheduleInputSignature()) {
    forgetCompletedScheduleJob(resume.id);
    return;
  }
  state.scheduleWatching = true;
  if (button) button.disabled = true;
  if (status) { status.className = 'hs-notice'; status.hidden = true; }
  state.errors.schedule = null;
  state.dailyPlanNotice = null;
  const startedAt = performance.now();
  const timestamp = new Date().toISOString();
  let httpStatus = 0;
  let scheduleStart = null;
  let resultStatus = null;
  try {
    let result;
    const inputSignature = resume?.inputSignature || scheduleInputSignature();
    if (resume) {
      if (resume.startValue && $('#supervisor-schedule-start')) $('#supervisor-schedule-start').value = resume.startValue;
      result = await watchScheduleJob(resume, renderScheduleJob);
    } else {
      const planSource = scenarioId ? state.taskPayload : {
        ...state.taskPayload,
        start_utc: `${shanghaiDate()}T00:00:00+08:00`,
      };
      const basePlan = taskPlanVM(state.tasks, { ...planSource, worker_count: state.workerCount });
      const plan = applyScheduleStart(basePlan, $('#supervisor-schedule-start')?.value,
        state.forecast, new Date(), state.currentRaw, state.taskPayload?.replay);
      plan.worker_count = state.workerCount;
      const byConfirmed = confirmedTaskMap();
      let lockedCompletedCount = 0;
      if (byConfirmed.size && Array.isArray(plan.tasks)) {
        plan.tasks = plan.tasks.map((pt) => {
          const cTask = byConfirmed.get(String(pt.task_id));
          if (cTask?.execution_status === 'COMPLETED') {
            lockedCompletedCount += 1;
            return {
              ...pt,
              constraints: {
                ...(pt.constraints || {}),
                execution_status: 'COMPLETED',
                completed_order: Number(cTask.completed_order || cTask.order || lockedCompletedCount),
                ...(cTask.completed_worker_id || cTask.worker_id
                  ? { completed_worker_id: Number(cTask.completed_worker_id || cTask.worker_id) }
                  : {}),
              },
            };
          }
          return pt;
        });
      }
      scheduleStart = plan.shift_start;
      result = await startScheduleJob({ plan, compare_methods: true, include_rest: state.includeRest }, {
        inputSignature, startValue: $('#supervisor-schedule-start')?.value,
        workerCount: state.workerCount, includeRest: state.includeRest,
        scenarioId, date: shanghaiDate(), temporaryTasks: state.temporaryTasks,
      }, renderScheduleJob);
      if (lockedCompletedCount > 0) {
        state.dailyPlanNotice = {
          tone: 'success',
          text: `动态增量重排完成：已锁定前 ${lockedCompletedCount} 项完工站点，从队员当前位置重排剩余 ${plan.tasks.length - lockedCompletedCount} 项任务。`,
        };
      }
    }
    httpStatus = 200;
    resultStatus = result?.status || null;
    const runTaskIds = (result?.plan?.tasks || []).map((task) => String(task.task_id)).sort();
    const currentTaskIds = state.tasks.map((task) => String(task.id)).sort();
    if (JSON.stringify(runTaskIds) !== JSON.stringify(currentTaskIds)
        || inputSignature !== scheduleInputSignature()) {
      forgetCompletedScheduleJob(state.scheduleJob?.job_id);
      throw new Error('调度计算期间任务集合已变化，请重新生成今日安排。');
    }
    state.schedule = managementScheduleVM(result);
    if (state.dailyPlan?.status === 'STALE') state.dailyPlan = { status: 'UNSCHEDULED', plan: null, stale_reason: null };
    if (state.schedule.available && !state.schedule.scheduleRunId) {
      throw new Error('调度响应未附带可确认的方案快照，请重新生成。');
    }
    if (resume?.selectedMethod && state.schedule.variants?.[resume.selectedMethod]) {
      state.schedule.currentSelectionMethod = resume.selectedMethod;
    }
    if (resume?.completedAt && state.dailyPlan?.status !== 'CONFIRMED') state.dailyPlanNotice = { tone: '', text: '已恢复上次方案' };
    recordScheduleObservation({ timestamp, startedAt, httpStatus, resultStatus,
      reasonCode: result?.reason_code || null, scheduleStart });
  } catch (error) {
    httpStatus = Number(error?.status) || httpStatus;
    recordScheduleObservation({ timestamp, startedAt, httpStatus, error,
      resultStatus, reasonCode: error?.code || null, scheduleStart });
    state.errors.schedule = ['CANCELLED', 'JOB_WAIT_PAUSED', 'SCHEDULE_JOB_EXPIRED'].includes(error?.code)
      ? error.message : mapScheduleError(error);
    if (error.code === 'SCHEDULE_JOB_EXPIRED') state.scheduleJob = null;
    state.schedule = null;
  } finally {
    state.scheduleWatching = false;
    if (button) button.disabled = false;
  }
  renderSchedule();
  renderOverview();
  renderScheduleJob();
}

async function cancelCurrentSchedule() {
  const saved = pendingScheduleJob();
  const id = saved?.id || state.scheduleJob?.job_id;
  if (!id) return;
  try {
    renderScheduleJob(await cancelScheduleJob(id));
    // A previous connection failure may have stopped the watcher. Cancellation
    // is cooperative, so continue following the same job until it has stopped.
    if (!state.scheduleWatching && saved) await runSchedule(saved);
  } catch (error) {
    if (error.status === 404) state.scheduleJob = null;
    state.errors.schedule = error.code === 'SCHEDULE_JOB_EXPIRED' ? error.message : mapError(error, 'supervisor');
    renderSchedule();
    renderScheduleJob();
  }
}

async function confirmDailyPlan() {
  const summary = state.schedule;
  const method = summary?.currentSelectionMethod;
  const button = $('#supervisor-daily-plan-confirm');
  const status = $('#supervisor-schedule-status');
  if (state.scheduleWatching || pendingScheduleJob() || !summary?.scheduleRunId || !method
      || state.dailyPlan?.status === 'STALE' || !variantCanBeConfirmed(selectedScheduleVariant(summary))) return;
  if (button) button.disabled = true;
  state.dailyPlanNotice = { tone: '', text: '正在保存今日安排…' };
  if (status) { status.className = 'hs-notice'; status.textContent = '正在保存今日安排…'; }
  try {
    state.dailyPlan = await postJson(endpoints.dailyPlanSelect, {
      schedule_run_id: summary.scheduleRunId,
      selected_strategy: method,
      ...(scenarioId ? { scenario_id: scenarioId } : {}),
    });
    state.errors.dailyPlan = null;
    state.dailyPlanNotice = { tone: 'success', text: '今日安排已更新。' };
  } catch (error) {
    state.errors.dailyPlan = mapError(error, 'supervisor');
    state.dailyPlanNotice = { tone: 'warning', text: `今日安排未能保存：${state.errors.dailyPlan}` };
  } finally {
    renderSchedule();
    renderOverview();
    renderAnalysis();
  }
}

function updateTempLocation() {
  setText('#supervisor-temp-location-name', state.tempLocation?.name || '请先设置任务地点');
  setText('#supervisor-temp-location-status', state.tempLocation
    ? '地点已设置，可加入本次调度。' : state.tempPickMode ? '请在概览地图上点选任务地点。' : '可搜索地点，或在概览地图上选点。');
}

function chooseTempLocation(location) {
  state.tempLocation = { ...location, resolved: true };
  state.tempPickMode = false;
  if ($('#supervisor-temp-task-error')) $('#supervisor-temp-task-error').hidden = true;
  $('#supervisor-temp-place-results')?.replaceChildren();
  updateTempLocation();
  if (state.map) fitMapToPoints(state.map, [state.tempLocation], 64);
}

function handleSupervisorMapPick(point) {
  if (!state.tempPickMode) return false;
  const returnPage = state.tempPickReturnPage;
  chooseTempLocation({ ...point, name: '正在识别最近道路…' });
  state.tempPickReturnPage = null;
  if (returnPage === 'schedule') {
    setPage('schedule');
    const form = $('#supervisor-temp-task-form');
    if (form) form.hidden = false;
    form?.scrollIntoView({ block: 'start', behavior: 'smooth' });
  }
  setText('#supervisor-temp-location-status', '正在吸附最近公开具名路网节点…');
  void api(`${endpoints.placesReverse}?lon=${encodeURIComponent(point.longitude)}&lat=${encodeURIComponent(point.latitude)}`, {}, 8000)
    .then((rev) => {
      if (!rev?.available) return;
      const roadLabel = safeName(rev.label, '地图选定位置');
      chooseTempLocation({
        longitude: Number.isFinite(Number(rev.longitude)) ? Number(rev.longitude) : point.longitude,
        latitude: Number.isFinite(Number(rev.latitude)) ? Number(rev.latitude) : point.latitude,
        name: roadLabel,
        road_id: rev.road_id || null,
      });
      const titleInput = $('#supervisor-temp-title');
      if (titleInput && !titleInput.value.trim()) {
        titleInput.value = `道路环境临时巡查 · ${roadLabel}`;
      }
      setText('#supervisor-temp-location-status', `已自动吸附至「${roadLabel}」（距节点 ${number(rev.snap_distance_m ?? 0, 1)}m · 树冠率 ${Math.round(Number(rev.tree_cover_ratio_20m || 0) * 100)}%）。`);
    })
    .catch(() => {
      chooseTempLocation({ ...point, name: '地图选定位置' });
      setText('#supervisor-temp-location-status', '地图位置已设置，可加入本次调度。');
    });
  return true;
}

async function removeTemporaryTask(taskId) {
  if (!taskId || state.scheduleWatching || pendingScheduleJob()) return;
  const isLocalOnly = state.temporaryTasks.some((t) => String(t.task_id) === String(taskId));
  if (isLocalOnly) {
    state.temporaryTasks = state.temporaryTasks.filter((t) => String(t.task_id) !== String(taskId));
    saveTemporaryTasks();
  }
  await enqueueTaskMutation(async () => {
    try {
      const out = await api(endpoints.deleteTodayTask(taskId), { method: 'DELETE' }, 12000);
      applyTaskPayloadFromMutation(out);
    } catch {
      state.tasksRaw = state.tasksRaw.filter((t) => String(t.task_id) !== String(taskId));
      forgetCompletedScheduleJob();
      state.tasks = state.tasksRaw.map(supervisorTaskView);
      state.schedule = null;
      await syncDailyPlanTaskSet();
      renderSchedule();
      renderOverview();
    }
  });
}

async function searchTemporaryPlaces() {
  const query = String($('#supervisor-temp-place-query')?.value || '').trim();
  const results = $('#supervisor-temp-place-results');
  const button = $('#supervisor-temp-place-search');
  if (!results || !button) return;
  if (!query) { results.textContent = '请输入地点名称。'; return; }
  button.disabled = true;
  results.textContent = '正在搜索地点…';
  try {
    const data = await api(`${endpoints.places}?q=${encodeURIComponent(query)}&limit=5`, {}, 30000);
    if (!data?.available) throw new Error('place search unavailable');
    results.replaceChildren();
    for (const raw of data.results || []) {
      const longitude = Number(raw.longitude);
      const latitude = Number(raw.latitude);
      if (raw.longitude == null || raw.latitude == null || !Number.isFinite(longitude) || !Number.isFinite(latitude)) continue;
      const row = document.createElement('div');
      row.className = 'hs-list-item';
      const name = document.createElement('strong');
      name.textContent = safeName(raw.name, '未命名地点');
      const address = document.createElement('small');
      address.textContent = safeName(raw.address, '地址未提供');
      const detail = document.createElement('span');
      detail.append(name, address);
      const select = document.createElement('button');
      select.className = 'hs-button';
      select.type = 'button';
      select.textContent = '选择地点';
      select.addEventListener('click', () => chooseTempLocation({
        name: safeName(raw.name, '未命名地点'), address: safeName(raw.address, ''), longitude, latitude,
      }));
      row.append(detail, select);
      results.append(row);
    }
    if (!results.children.length) results.textContent = '没有找到匹配地点，请换个名称或地图选点。';
  } catch (error) {
    results.textContent = mapError(error, 'places');
  } finally {
    button.disabled = false;
  }
}

async function addTemporaryTask(event) {
  event.preventDefault();
  const title = String($('#supervisor-temp-title')?.value || '').trim();
  const duration = Number($('#supervisor-temp-duration')?.value || 30);
  const error = $('#supervisor-temp-task-error');
  if (!title || !Number.isFinite(duration) || duration <= 0) {
    if (error) { error.textContent = '请填写任务名称和有效的预计时长。'; error.hidden = false; }
    return;
  }
  if (!state.tempLocation?.resolved) {
    if (error) { error.textContent = '请先设置任务地点。'; error.hidden = false; }
    setText('#supervisor-temp-location-status', '请先设置任务地点。');
    return;
  }
  const loc = { ...state.tempLocation };
  await enqueueTaskMutation(async () => {
    try {
      const out = await postJson(endpoints.addTodayTasks, {
        tasks: [{
          title,
          road_name: loc.name,
          longitude: loc.longitude,
          latitude: loc.latitude,
          road_id: loc.road_id || null,
          duration_minutes: duration,
        }],
      }, 12000);
      state.tempLocation = null;
      const form = $('#supervisor-temp-task-form');
      if (form) form.hidden = true;
      if (error) error.hidden = true;
      if ($('#supervisor-temp-title')) $('#supervisor-temp-title').value = '';
      if ($('#supervisor-temp-place-query')) $('#supervisor-temp-place-query').value = '';
      updateTempLocation();
      applyTaskPayloadFromMutation(out);
      showSupervisorToast(`已添加巡检任务：${loc.name || title}`);
    } catch (err) {
      if (error) {
        error.textContent = mapError(err, 'supervisor');
        error.hidden = false;
      }
    }
  });
}

async function loadDailyPlan() {
  try {
    state.dailyPlan = await api(dailyPlanUrl, {}, 15000);
    state.errors.dailyPlan = null;
  } catch (error) {
    state.dailyPlan = { status: 'UNAVAILABLE', plan: null, stale_reason: null };
    state.errors.dailyPlan = mapError(error, 'supervisor');
  }
  renderDailyPlanSummary();
  renderOverview();
  renderSchedule();
}

function renderScheduleStartLabel(date) {
  const day = /^\d{4}-\d{2}-\d{2}$/.test(date || '') ? date : shanghaiDate();
  $$('[data-work-date]').forEach((node) => {
    node.dateTime = day;
    node.textContent = `${day} · 杭州钱塘`;
  });
}

async function refreshLiveData(event) {
  const button = event?.currentTarget;
  if (button) button.disabled = true;
  try {
    const before = JSON.stringify(state.tasks.map((task) => [task.id, task.title, task.location.longitude, task.location.latitude, task.duration, task.start, task.end]));
    await loadData();
    const after = JSON.stringify(state.tasks.map((task) => [task.id, task.title, task.location.longitude, task.location.latitude, task.duration, task.start, task.end]));
    if (before !== after) {
      state.schedule = null;
      forgetCompletedScheduleJob();
    }
    await loadDailyPlan();
    if (state.tasks.length) await syncDailyPlanTaskSet();
    await loadHeat();
    if (state.map?.__hsCitywide) await refreshCitywideViewport(state.map);
  } finally {
    if (button?.isConnected) button.disabled = false;
  }
}

async function syncDailyPlanTaskSet({ taskContentChanged = false } = {}) {
  if (!state.tasks.length) return;
  try {
    state.dailyPlan = await postJson(endpoints.dailyPlanInvalidate, {
      task_ids: state.tasks.map((task) => task.id),
      ...(taskContentChanged ? { task_content_changed: true } : {}),
      ...(scenarioId ? { scenario_id: scenarioId } : {}),
    }, 15000);
    state.errors.dailyPlan = null;
  } catch (error) {
    state.errors.dailyPlan = mapError(error, 'supervisor');
    if (state.dailyPlan?.status === 'CONFIRMED') {
      state.dailyPlan = { status: 'UNAVAILABLE', plan: null, stale_reason: 'task_set_sync_failed' };
    }
  }
  renderDailyPlanSummary();
  renderOverview();
  return !state.errors.dailyPlan;
}

function updateMapBasemapStatus({ available }) {
  const node = $('#supervisor-map-basemap-notice');
  if (node) node.hidden = Boolean(available);
}

function updateMapRhesStatusLegacy({ available, featureCount = 0, citywide = false, statusFeatureCount = 0, validTime = null }) {
  state.heatRoadCount = Number(featureCount) || 0;
  const node = $('#supervisor-map-rhes-notice');
  if (citywide) {
    if (node) node.hidden = true;
    setText('#supervisor-map-source', '杭州全城道路');
  } else {
    if (node) node.hidden = Boolean(available);
    setText('#supervisor-map-source', available ? '钱塘道路热暴露' : '当前道路暂无评分');
  }
  renderOverview();
  renderAnalysis();
}

function updateMapRhesStatus({ available, featureCount = 0, citywide = false,
  statusFeatureCount = 0, validTime = null, validatedCount = 0,
  experimentalCount = 0, missingCount = 0, calculationFailedCount = 0 }) {
  state.heatRoadCount = Number(featureCount) || 0;
  const node = $('#supervisor-map-rhes-notice');
  if (citywide) {
    if (node) { node.hidden = Boolean(available); node.textContent = '当前区域暂无评分'; }
    setText('#supervisor-map-source', available ? `${featureCount} 段已评分` : '杭州道路');
    renderOverview();
    renderAnalysis();
    return;
  }
  if (node) node.hidden = Boolean(available);
  setText('#supervisor-map-source', available ? '钱塘道路热暴露' : '当前道路暂无评分');
  renderOverview();
  renderAnalysis();
}

function updateRoadCoverageStatus({ available, bounds, citywide = false }) {
  if (citywide) return;
  state.roadBounds = available && Array.isArray(bounds) && bounds.length === 4
    && bounds.every((value) => Number.isFinite(Number(value))) ? bounds.map(Number) : null;
  if (state.map) {
    state.map.__hsTaskExtent = null;
    renderOverview();
  }
}

async function loadData(forceRefresh = false) {
  state.referenceUtc = new Date().toISOString();
  const refresh = forceRefresh ? '&refresh=true' : '';
  const tasksPromise = explicitScenarioId
    ? api(endpoints.demoScenario(explicitScenarioId), {}, 15000)
    : api(endpoints.todayTasks, {}, 15000);
  const forecastRequest = api(endpoints.forecast, {}, 8000);
  forecastRequest.catch(() => {});

  // Settle tasks first so local / replay Supervisor UI never waits on external weather timeouts.
  const taskSettled = (await Promise.allSettled([tasksPromise]))[0];
  state.taskPayload = taskSettled.status === 'fulfilled' ? taskSettled.value : null;
  state.errors.tasks = taskSettled.status === 'rejected' ? mapError(taskSettled.reason, 'supervisor') : null;
  if (!explicitScenarioId && taskSettled.status === 'fulfilled') {
    setActiveScenario(state.taskPayload?.scenario_id || null);
  }
  if (state.taskPayload?.replay?.departure_utc) {
    try {
      state.currentRaw = await api(
        `${endpoints.current}?ts=${encodeURIComponent(state.taskPayload.replay.departure_utc)}&mode=historical`,
        {}, 10000,
      );
      state.errors.current = null;
    } catch (error) {
      state.errors.current = mapError(error, 'supervisor');
    }
    void forecastRequest.then((fc) => {
      state.forecast = fc;
      state.errors.forecast = null;
      citywideTemporalControls?.updateForecast(state.forecast);
      if (state.page === 'analysis') renderAnalysis();
    }).catch((error) => {
      state.errors.forecast = mapError(error, 'supervisor');
    });
  } else {
    const currentRequest = api(`${endpoints.current}?ts=${encodeURIComponent(state.referenceUtc)}${refresh}`, {}, 8000);
    const results = await Promise.allSettled([currentRequest, forecastRequest]);
    state.currentRaw = results[0].status === 'fulfilled' ? results[0].value : null;
    state.forecast = results[1].status === 'fulfilled' ? results[1].value : null;
    state.errors.current = results[0].status === 'rejected' ? mapError(results[0].reason, 'supervisor') : null;
    state.errors.forecast = results[1].status === 'rejected' ? mapError(results[1].reason, 'supervisor') : null;
    citywideTemporalControls?.updateForecast(state.forecast);
  }
  if (state.taskPayload) {
    const taskScope = `${state.taskPayload.date || shanghaiDate()}/${scenarioId || 'today'}`;
    const stored = temporaryTaskDrafts()[scenarioId || 'today'];
    if (Array.isArray(stored) || taskScope !== state.temporaryTaskScope) {
      state.temporaryTasks = validTemporaryTasks(stored);
    }
    state.temporaryTaskScope = taskScope;
    if (state.temporaryTasks.length) {
      state.taskPayload = {
        ...state.taskPayload,
        tasks: mergeTasksAfterDemoExit(state.taskPayload, null, state.temporaryTasks),
      };
    }
  }
  const startInput = $('#supervisor-schedule-start');
  if (startInput && (scenarioId || !startInput.value)) {
    startInput.value = state.taskPayload?.replay ? state.taskPayload.shift_start : defaultScheduleStart(
      state.forecast, new Date(), state.taskPayload?.date,
      state.taskPayload?.shift_start || '08:00', state.currentRaw,
    );
  }
  renderScheduleStartLabel(state.taskPayload?.date);
  state.tasksRaw = state.taskPayload?.tasks || [];
  if (!state.workerCountUserSet && Number(state.taskPayload?.worker_count) >= 1) {
    state.workerCount = Math.max(1, Math.min(4, Number(state.taskPayload.worker_count)));
    const wcSel = $('#supervisor-worker-count');
    if (wcSel) wcSel.value = String(state.workerCount);
  }
  applyWindowOverride();
  applyDurationOverrides();
  renderDemoEntry();
  state.environment = managementEnvironmentVM(state.currentRaw);
  updateServiceStatus();
  renderOverview();
  renderSchedule();
  renderAnalysis();
}

let heatRequest = null;

function loadHeat() {
  const referenceUtc = state.referenceUtc;
  const snapshot = state.currentRaw;
  if (heatRequest?.referenceUtc === referenceUtc && heatRequest?.snapshot === snapshot) {
    return heatRequest.promise;
  }
  const request = { referenceUtc, snapshot };
  heatRequest = request;
  request.promise = loadHeatSnapshot(request).finally(() => {
    if (heatRequest === request) heatRequest = null;
  });
  return request.promise;
}

async function loadHeatSnapshot(request) {
  const replayUtc = state.taskPayload?.replay?.departure_utc || null;
  if (!state.environment.available && !replayUtc) {
    state.heatRows = [];
    state.heatRoadCount = 0;
    if (state.map) setHeatField(state.map, []);
    updateServiceStatus();
    renderOverview();
    renderAnalysis();
    return;
  }
  try {
    const heatUrl = replayUtc
      ? `${endpoints.heatmap}?ts=${encodeURIComponent(replayUtc)}&environment_mode=historical`
      : `${endpoints.heatmap}?ts=${encodeURIComponent(request.referenceUtc)}`;
    const data = await api(heatUrl, {}, 30000);
    if (heatRequest !== request || state.referenceUtc !== request.referenceUtc
        || state.currentRaw !== request.snapshot) return;
    if (!replayUtc && currentSnapshotIsHistorical(data)) throw new Error('当前道路数据暂不可用');
    state.heatRows = data?.roads || data?.data || [];
    state.errors.heat = null;
    const values = state.heatRows.map((row) => finiteNumber(row.rhes)).filter((value) => value !== null);
    const mean = values.length ? values.reduce((sum, value) => sum + value, 0) / values.length : null;
    state.environment = managementEnvironmentVM(state.currentRaw, mean, { allowHistorical: Boolean(replayUtc) });
    if (state.map) setHeatField(state.map, state.heatRows);
  } catch (error) {
    if (heatRequest !== request || state.referenceUtc !== request.referenceUtc
        || state.currentRaw !== request.snapshot) return;
    state.errors.heat = mapError(error, 'rhes');
    state.heatRows = [];
    state.heatRoadCount = 0;
    if (state.map) setHeatField(state.map, []);
    state.environment = managementEnvironmentVM(state.currentRaw);
  }
  updateServiceStatus();
  renderOverview();
  renderAnalysis();
}

function updateServiceStatus(nowMs = Date.now()) {
  const node = $('#supervisor-service-status');
  if (!node) return;
  if (isReplayActive() && state.environment.available) {
    node.textContent = `气象在线 · ${state.environment.temperature}`;
    node.classList.add('is-live');
    return;
  }
  const currentAvailable = state.environment.available;
  const freshness = state.environment.freshness;
  node.textContent = currentAvailable
    ? `天气${weatherStatus(freshness)}`
    : '天气暂不可用';
  node.classList.toggle('is-live', currentAvailable && freshness === 'LIVE');
}

function refreshFreshnessDisplay(nowMs = Date.now()) {
  updateServiceStatus(nowMs);
  renderOverview(nowMs);
  if (state.page === 'analysis') {
    const currentProvenance = $('#supervisor-analysis-summary .supervisor-current-provenance');
    const forecastProvenance = $('#supervisor-analysis-summary .supervisor-forecast-provenance');
    if (currentProvenance) currentProvenance.textContent = currentProvenanceText(state.environment, nowMs);
    if (forecastProvenance) forecastProvenance.textContent = forecastProvenanceText(nowMs);
  }
}

async function initMap() {
  state.map = await createHeatMap({
    container: $('#supervisor-map'), onMapClick: handleSupervisorMapPick,
    onBasemapStatus: updateMapBasemapStatus, onRhesStatus: updateMapRhesStatus, citywide: true,
    onRoadStatus: updateRoadCoverageStatus,
    onViewportLoading: (loading) => { const node = $('#supervisor-map-loading'); if (node) node.hidden = !loading; },
  });
  if (!state.map) return;
  citywideTemporalControls = bindCitywideTemporalControls(state.map, {
    modeSelect: $('#supervisor-map-time-mode'),
    timeSelect: $('#supervisor-map-forecast-time'),
    statusNode: $('#supervisor-map-time-status'),
    forecast: state.forecast,
  });
  await state.map.__hsReady;
  renderCitywideStatusLegend();
  setHeatField(state.map, state.heatRows);
  setMapPoints(state.map, taskPoints());
  fitSupervisorMap();
}

function renderCitywideStatusLegend() {
  const wrapper = document.querySelector('.supervisor-map-wrap');
  if (!wrapper) return;
  let legend = wrapper.querySelector('.citywide-map-legend');
  if (!legend) {
    legend = document.createElement('div');
    legend.className = 'citywide-map-legend';
    legend.setAttribute('role', 'note');
    legend.setAttribute('aria-label', '热暴露程度与数据状态图例');
    legend.innerHTML = [
      '<div class="legend-heat-block"><strong>热暴露</strong><span class="legend-heat-scale"><i class="legend-heat-low"></i>低<span aria-hidden="true">→</span><i class="legend-heat-mid"></i>中<i class="legend-heat-high"></i>较高<i class="legend-heat-very-high"></i>高</span></div>',
      '<details class="legend-status-details"><summary>评分状态</summary><div class="legend-status-list"><span data-legend-solid><i class="legend-status-validated"></i>评分范围待确认（实线）</span><span data-legend-experimental><i class="legend-status-experimental"></i>实验性评估（未独立验证）</span><span><i class="legend-status-unscored"></i>暂无评分（灰色不代表低热）</span><span><i class="legend-status-failed"></i>计算异常</span></div></details>',
    ].join('');
    wrapper.append(legend);
  }
  const baseline = publicBaselineInfo(state.currentRaw, state.forecast);
  const solid = legend.querySelector('[data-legend-solid]');
  const label = baseline.enabled ? '样本区天气基线（未独立验证）'
    : state.currentRaw || state.forecast ? '已验证范围（实线）' : '评分范围待确认（实线）';
  if (solid) {
    solid.innerHTML = `<i class="${baseline.enabled ? 'legend-status-baseline' : 'legend-status-validated'}"></i>${escapeHtml(label)}`;
    solid.style.gridColumn = baseline.enabled ? '1 / -1' : '';
  }
  const experimental = legend.querySelector('[data-legend-experimental]');
  if (experimental) {
    experimental.hidden = baseline.enabled;
    experimental.style.display = baseline.enabled ? 'none' : '';
  }
  const heading = legend.querySelector('.legend-heat-block > strong');
  if (heading) heading.textContent = baseline.enabled ? '样本区天气基线' : '热暴露';
}

function wire() {
  $('#supervisor-map-workarea')?.addEventListener('click', () => {
    state.map?.easeTo({ center: [120.375, 30.299], zoom: 12.8, duration: 400 });
  });
  $('#supervisor-map-city')?.addEventListener('click', () => {
    const b = state.map?.__hsCityBoundaryBounds;
    if (b) state.map.fitBounds([[b[0], b[1]], [b[2], b[3]]], { padding: 30, duration: 400 });
  });
  $('#supervisor-heat-toggle')?.addEventListener('click', (event) => {
    const visible = event.currentTarget.getAttribute('aria-pressed') !== 'true';
    event.currentTarget.setAttribute('aria-pressed', String(visible));
    setHeatLayerVisibility(state.map, visible);
  });
  $('#supervisor-heat-opacity')?.addEventListener('input', (event) => {
    const opacity = Number(event.target.value) / 100;
    for (const id of ['heat', 'cohort-heat', 'citywide-experimental-status']) {
      if (state.map?.getLayer(id)) state.map.setPaintProperty(id, 'line-opacity', opacity);
    }
  });

  $$('[data-supervisor-nav]').forEach((node) => node.addEventListener('click', () => setPage(node.dataset.supervisorNav)));
  $('#supervisor-run-schedule')?.addEventListener('click', runSchedule);
  $('#supervisor-job-cancel')?.addEventListener('click', cancelCurrentSchedule);
  $('#supervisor-job-resume')?.addEventListener('click', () => runSchedule(pendingScheduleJob()));
  $('#supervisor-schedule-start')?.addEventListener('change', () => {
    if (state.scheduleWatching || pendingScheduleJob()) return;
    forgetCompletedScheduleJob();
    state.schedule = null;
    state.scheduleJob = null;
    state.dailyPlanNotice = null;
    renderSchedule();
    renderOverview();
    renderScheduleJob();
  });
  $('#supervisor-schedule-end')?.addEventListener('change', (event) => {
    const value = event.target.value;
    if (state.scheduleWatching || pendingScheduleJob() || !/^\d{2}:\d{2}$/.test(value) || value <= (state.taskPayload?.shift_start || '00:00')) return;
    try { sessionStorage.setItem(scopedTaskSettingKey('heatshield-task-window-v1'), JSON.stringify({ date: state.taskPayload.date, scenarioId, end: value })); } catch { /* optional storage */ }
    applyWindowOverride(value);
    forgetCompletedScheduleJob(); state.schedule = null; state.scheduleJob = null;
    if (state.dailyPlan?.status === 'CONFIRMED') state.dailyPlan = { status: 'STALE', plan: null, stale_reason: 'task_content_changed' };
    taskUpdatePromise = taskUpdatePromise.then(() => syncDailyPlanTaskSet({ taskContentChanged: true }));
    state.dailyPlanNotice = { tone: '', text: '完工时限已更新，请重新排程。' };
    renderSchedule(); renderOverview();
  });
  $('#supervisor-worker-count')?.addEventListener('change', (event) => {
    if (state.scheduleWatching || pendingScheduleJob()) return;
    state.workerCountUserSet = true;
    state.workerCount = Math.max(1, Math.min(4, Number(event.target.value) || 1));
    state.autoScheduleSig = null;
    forgetCompletedScheduleJob();
    state.schedule = null;
    state.scheduleJob = null;
    state.dailyPlanNotice = null;
    renderSchedule();
    renderOverview();
    if (state.tasks.length && state.page === 'schedule') void runSchedule();
  });
  $('#supervisor-include-rest')?.addEventListener('change', (event) => {
    if (state.scheduleWatching || pendingScheduleJob()) return;
    state.includeRest = Boolean(event.target.checked);
    forgetCompletedScheduleJob();
    state.schedule = null;
    state.scheduleJob = null;
    state.dailyPlanNotice = { tone: '', text: state.includeRest ? '已开启模拟降温休息点试算，请重新生成方案。' : '已关闭模拟降温休息点试算，请重新生成方案。' };
    renderSchedule();
  });
  $('#supervisor-workflow-action')?.addEventListener('click', () => setPage('schedule'));
  $('#supervisor-refresh-data')?.addEventListener('click', refreshLiveData);
  $('#supervisor-daily-plan-confirm')?.addEventListener('click', confirmDailyPlan);
  $('#supervisor-add-task-open')?.addEventListener('click', () => {
    const form = $('#supervisor-temp-task-form');
    if (!form) return;
    form.hidden = !form.hidden;
    if (!form.hidden) { form.scrollIntoView({ block: 'start', behavior: 'smooth' }); $('#supervisor-temp-title')?.focus({ preventScroll: true }); }
  });
  $('#supervisor-clear-tasks')?.addEventListener('click', () => void clearAllPatrolTasks());
  $('#supervisor-temp-cancel')?.addEventListener('click', () => {
    const form = $('#supervisor-temp-task-form');
    if (form) form.hidden = true;
    state.tempLocation = null;
    state.tempPickMode = false;
    state.tempPickReturnPage = null;
    updateTempLocation();
  });
  $('#supervisor-temp-place-search')?.addEventListener('click', searchTemporaryPlaces);
  $('#supervisor-temp-place-query')?.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') { event.preventDefault(); searchTemporaryPlaces(); }
  });
  $('#supervisor-temp-pick-location')?.addEventListener('click', () => {
    state.tempPickReturnPage = state.page;
    state.tempPickMode = true;
    setPage('overview');
    updateTempLocation();
  });
  $('#supervisor-temp-task-form')?.addEventListener('submit', addTemporaryTask);
  $('#supervisor-export-csv')?.addEventListener('click', exportWorkOrderCsv);
  $('#supervisor-print-order')?.addEventListener('click', printWorkOrder);
  $('#supervisor-rag-submit')?.addEventListener('click', () => {
    void runSupervisorRagQuery($('#supervisor-rag-input')?.value);
  });
  $('#supervisor-rag-input')?.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') {
      event.preventDefault();
      void runSupervisorRagQuery(event.currentTarget.value);
    }
  });
  $$('[data-rag-preset]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const q = btn.dataset.ragPreset || '';
      const input = $('#supervisor-rag-input');
      if (input) input.value = q;
      void runSupervisorRagQuery(q);
    });
  });
  $('#supervisor-scrubber-play')?.addEventListener('click', toggleScrubberPlay);
  $('#supervisor-scrubber-range')?.addEventListener('input', (event) => {
    stopScrubberPlay();
    void applyScrubberIndex(Number(event.target.value));
  });
  const kbDialog = $('#supervisor-kb-dialog');
  $('#supervisor-kb-open')?.addEventListener('click', () => openSupervisorKbDialog());
  kbDialog?.addEventListener('click', (event) => {
    if (event.target === kbDialog) kbDialog.close();
  });
  const guideDialog = $('#supervisor-guide-dialog');
  $('#supervisor-guide-open')?.addEventListener('click', () => {
    const started = launchSupervisorTour(true);
    if (!started && guideDialog?.showModal) guideDialog.showModal();
  });
  $('#supervisor-guide-go-schedule')?.addEventListener('click', () => {
    guideDialog?.close?.();
    setPage('schedule');
  });
  guideDialog?.addEventListener('click', (event) => {
    if (event.target === guideDialog) guideDialog.close();
  });
  document.addEventListener('click', (event) => {
    const mapMore = $('#supervisor-map-more');
    if (mapMore?.open && !mapMore.contains(event.target)) mapMore.open = false;
  });
  document.addEventListener('keydown', (event) => {
    if (event.altKey && !event.ctrlKey && !event.metaKey) {
      if (event.key === '1') { event.preventDefault(); setPage('overview'); }
      else if (event.key === '2') { event.preventDefault(); setPage('schedule'); }
      else if (event.key === '3') { event.preventDefault(); setPage('analysis'); }
    }
  });
}

function openSupervisorKbDialog() {
  const dlg = $('#supervisor-kb-dialog');
  if (dlg?.showModal) {
    dlg.showModal();
    const resHost = $('#supervisor-rag-result');
    if (resHost && resHost.hidden) {
      void runSupervisorRagQuery($('#supervisor-rag-input')?.value);
    }
  }
}

async function runSupervisorRagQuery(rawQuery) {
  const host = $('#supervisor-rag-result');
  const submitBtn = $('#supervisor-rag-submit');
  if (!host) return;
  const q = String(rawQuery || '').trim() || '午间13:00下沙哪些林荫路适合先巡检？哪些开阔路最晒需要错峰？';
  host.hidden = false;
  host.innerHTML = '<div class="rag-loading">正在查询…</div>';
  if (submitBtn) submitBtn.disabled = true;
  try {
    const activeRoadNames = state.tasks.map((t) => t.location?.name).filter(Boolean);
    const tempVal = finiteNumber(state.currentRaw?.temperature_c) ?? 32.3;
    const res = await postJson(endpoints.ragQuery, {
      query: q,
      temperature_c: tempVal,
      active_road_names: activeRoadNames,
      top_k: 4,
    }, 10000);
    renderSupervisorRagResult(res);
  } catch (err) {
    host.innerHTML = `<div class="hs-notice danger">查询失败：${escapeHtml(mapError(err, 'supervisor'))}</div>`;
  } finally {
    if (submitBtn) submitBtn.disabled = false;
  }
}

function renderSupervisorRagResult(res) {
  const host = $('#supervisor-rag-result');
  if (!host || !res) return;
  const chunks = (Array.isArray(res.chunks) ? res.chunks : []).slice(0, 3);
  const recRoads = Array.isArray(res.recommended_roads) ? res.recommended_roads : [];

  const rowsHtml = chunks.map((ch) => {
    const roadBtn = ch.road_name && Number.isFinite(Number(ch.lon)) && Number.isFinite(Number(ch.lat))
      ? `<button type="button" class="supervisor-picker-link" data-rag-add-single="${escapeHtml(ch.road_name)}" data-rag-lon="${escapeHtml(ch.lon)}" data-rag-lat="${escapeHtml(ch.lat)}" data-rag-rid="${escapeHtml(ch.road_id || '')}">＋ 加入</button>`
      : '';
    return `<div class="rag-compact-row">
      <div class="rag-compact-main">
        <div class="rag-compact-title"><strong>${escapeHtml(ch.title)}</strong><span class="hs-status">${escapeHtml(ch.collection_label)}</span></div>
        <p>${escapeHtml(ch.content)}</p>
      </div>
      ${roadBtn}
    </div>`;
  }).join('');

  const recBarHtml = recRoads.length
    ? `<div class="rag-action-bar">
        <span>推荐道路：<strong>${escapeHtml(recRoads.map((r) => r.road_name).join('、'))}</strong></span>
        <button type="button" class="hs-button primary" data-rag-add-all="1">＋ 一键加入任务（${recRoads.length}条）</button>
      </div>`
    : '';

  host.hidden = false;
  host.innerHTML = `<div class="rag-compact-list">${rowsHtml}</div>${recBarHtml}`;

  host.querySelector('[data-rag-add-all]')?.addEventListener('click', async (event) => {
    const btn = event.currentTarget;
    btn.disabled = true;
    await enqueueTaskMutation(async () => {
      try {
        const out = await postJson(endpoints.addTodayTasks, {
          tasks: recRoads.map((r) => ({
            title: r.title,
            road_name: r.road_name,
            longitude: r.longitude,
            latitude: r.latitude,
            road_id: r.road_id,
            duration_minutes: 30,
          })),
        }, 12000);
        applyTaskPayloadFromMutation(out);
        $('#supervisor-kb-dialog')?.close?.();
        showSupervisorToast(`已添加 ${recRoads.length} 条巡检道路`);
      } catch (err) {
        showSupervisorToast(`添加失败：${mapError(err, 'supervisor')}`);
      } finally {
        if (btn.isConnected) btn.disabled = false;
      }
    });
  });

  host.querySelectorAll('[data-rag-add-single]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const roadName = btn.dataset.ragAddSingle;
      const lon = Number(btn.dataset.ragLon);
      const lat = Number(btn.dataset.ragLat);
      const rid = btn.dataset.ragRid || null;
      btn.disabled = true;
      await enqueueTaskMutation(async () => {
        try {
          const out = await postJson(endpoints.addTodayTasks, {
            tasks: [{
              title: `道路环境巡检与记录 · ${roadName}`,
              road_name: roadName,
              longitude: lon,
              latitude: lat,
              road_id: rid,
              duration_minutes: 30,
            }],
          }, 12000);
          applyTaskPayloadFromMutation(out);
          showSupervisorToast(`已添加道路：${roadName}`);
        } catch (err) {
          showSupervisorToast(`添加失败：${mapError(err, 'supervisor')}`);
        } finally {
          if (btn.isConnected) btn.disabled = false;
        }
      });
    });
  });
}

async function initScrubber() {
  try {
    const res = await api(`${endpoints.overviewSeries}?day=2026-07-20`, {}, 15000);
    state.scrubberSeries = Array.isArray(res?.series) ? res.series : [];
    const range = $('#supervisor-scrubber-range');
    if (range && state.scrubberSeries.length) {
      range.max = String(state.scrubberSeries.length - 1);
      range.value = '5'; // 05:00 UTC = 13:00 Asia/Shanghai
      updateScrubberReadout(5);
    }
  } catch { /* non-fatal */ }
}

function updateScrubberReadout(idx) {
  const row = state.scrubberSeries[idx];
  if (!row) return;
  const localClock = utcLocalTime(row.ts.endsWith('Z') ? row.ts : `${row.ts}Z`, row.ts);
  setText('#supervisor-scrubber-clock', localClock);
  setText('#supervisor-scrubber-kpi', `均值 ${number(row.mean_rhes, 1)} · 高暴露 ${integer(row.high_exposure_roads)} 段`);
}

let scrubberInflight = 0;

async function applyScrubberIndex(idx) {
  const row = state.scrubberSeries[idx];
  if (!row) return;
  updateScrubberReadout(idx);
  const tsIso = row.ts.endsWith('Z') || row.ts.includes('+') ? row.ts : `${row.ts}Z`;
  const seq = ++scrubberInflight;
  let roads = state.scrubberHeatCache.get(tsIso);
  if (!roads) {
    try {
      const heat = await api(`${endpoints.heatmap}?ts=${encodeURIComponent(tsIso)}&environment_mode=historical`, {}, 15000);
      roads = heat?.roads || [];
      if (state.scrubberHeatCache.size >= 24) {
        const firstKey = state.scrubberHeatCache.keys().next().value;
        state.scrubberHeatCache.delete(firstKey);
      }
      state.scrubberHeatCache.set(tsIso, roads);
    } catch { return; }
  }
  if (seq !== scrubberInflight || !state.map) return;
  setHeatField(state.map, roads);
}

function stopScrubberPlay() {
  state.scrubberPlaying = false;
  if (state.scrubberTimer) {
    window.clearInterval(state.scrubberTimer);
    state.scrubberTimer = null;
  }
  const btn = $('#supervisor-scrubber-play');
  if (btn) {
    btn.setAttribute('aria-pressed', 'false');
    btn.textContent = '▶ 动态回放 24h 热浪';
  }
}

function toggleScrubberPlay() {
  if (!state.scrubberSeries.length) return;
  if (state.scrubberPlaying) {
    stopScrubberPlay();
    return;
  }
  state.scrubberPlaying = true;
  const btn = $('#supervisor-scrubber-play');
  if (btn) {
    btn.setAttribute('aria-pressed', 'true');
    btn.textContent = '⏸ 暂停热浪回放';
  }
  state.scrubberTimer = window.setInterval(() => {
    const range = $('#supervisor-scrubber-range');
    if (!range) return;
    const nextIdx = (Number(range.value) + 1) % state.scrubberSeries.length;
    range.value = String(nextIdx);
    void applyScrubberIndex(nextIdx);
  }, 950);
}

async function loadRoadAnalytics() {
  if (state.roadAnalytics) {
    renderAnalysisCharts();
    return;
  }
  try {
    state.roadAnalytics = await api(`${endpoints.roadDistribution}?day=2026-07-20`, {}, 15000);
    renderAnalysisCharts();
  } catch { /* non-fatal */ }
}

function renderAnalysisCharts() {
  const host = $('#supervisor-analysis-charts');
  if (!host) return;
  const data = state.roadAnalytics;
  if (!data) {
    host.innerHTML = '';
    return;
  }
  const hourly = Array.isArray(data.hourly_series) ? data.hourly_series : [];
  const cohorts = Array.isArray(data.morphology_cohorts) ? data.morphology_cohorts : [];
  const hist = Array.isArray(data.histogram) ? data.histogram : [];

  let curveSvg = '';
  if (hourly.length >= 2) {
    const W = 520;
    const H = 176;
    const padL = 34;
    const padR = 16;
    const padT = 18;
    const padB = 26;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const pts = hourly.map((h, i) => {
      const x = padL + (i / Math.max(1, hourly.length - 1)) * plotW;
      const rhesVal = Math.max(0, Math.min(100, Number(h.mean_rhes) || 0));
      const y = padT + (1 - rhesVal / 100) * plotH;
      return { x: x.toFixed(1), y: y.toFixed(1), hour: h.local_hour, rhes: rhesVal, temp: h.temperature_c };
    });
    const lineD = pts.map((p, i) => `${i === 0 ? 'M' : 'L'}${p.x},${p.y}`).join(' ');
    const areaD = `${lineD} L${pts[pts.length - 1].x},${padT + plotH} L${pts[0].x},${padT + plotH} Z`;
    const ticks = pts.filter((_, i) => i % 4 === 0 || i === pts.length - 1);
    curveSvg = `<svg viewBox="0 0 ${W} ${H}" class="analysis-svg" role="img" aria-label="24小时全城均值RHES演变曲线">
      <defs><linearGradient id="hsAreaGrad" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#d95f02" stop-opacity="0.34"/><stop offset="100%" stop-color="#2b8cbe" stop-opacity="0.04"/></linearGradient></defs>
      <line x1="${padL}" y1="${padT + plotH * 0.3}" x2="${W - padR}" y2="${padT + plotH * 0.3}" stroke="#e2e8f0" stroke-dasharray="3 3"/>
      <text x="4" y="${padT + plotH * 0.3 + 4}" font-size="10" fill="#64748b">70</text>
      <line x1="${padL}" y1="${padT + plotH * 0.6}" x2="${W - padR}" y2="${padT + plotH * 0.6}" stroke="#e2e8f0" stroke-dasharray="3 3"/>
      <text x="4" y="${padT + plotH * 0.6 + 4}" font-size="10" fill="#64748b">40</text>
      <path d="${areaD}" fill="url(#hsAreaGrad)"/>
      <path d="${lineD}" fill="none" stroke="#c2410c" stroke-width="2.4" stroke-linecap="round"/>
      ${ticks.map((t) => `<circle cx="${t.x}" cy="${t.y}" r="3.2" fill="#c2410c"/><text x="${t.x}" y="${H - 7}" text-anchor="middle" font-size="10" fill="#475569">${escapeHtml(t.hour)}</text>`).join('')}
    </svg>`;
  }

  const cohortBars = cohorts.map((c, idx) => {
    const val = Number(c.mean_rhes) || 0;
    const tone = idx === 0 ? '#0f766e' : idx === 1 ? '#d97706' : '#c2410c';
    return `<div class="analysis-bar-row">
      <div class="hs-row-between"><strong>${escapeHtml(c.label)}</strong><span>均值 RHES <strong>${escapeHtml(number(val, 1))}</strong> · P90 ${escapeHtml(number(c.p90_rhes, 1))}（${escapeHtml(integer(c.count))} 段）</span></div>
      <div class="analysis-bar-track"><div class="analysis-bar-fill" style="width:${Math.min(100, val)}%;background:${tone}"></div></div>
    </div>`;
  }).join('');

  const maxBin = Math.max(1, ...hist.map((b) => Number(b.road_count) || 0));
  const histCols = hist.map((b, i) => {
    const pct = Math.max(4, Math.round(((Number(b.road_count) || 0) / maxBin) * 100));
    const colors = ['#2b8cbe', '#3b9ab2', '#4f9a93', '#8ab17d', '#e9c46a', '#f4a261', '#e76f51', '#c2410c'];
    return `<div class="analysis-hist-col" title="${escapeHtml(b.label)}：${b.road_count} 段（${b.length_km} km）">
      <span class="analysis-hist-val">${escapeHtml(integer(b.road_count))}</span>
      <div class="analysis-hist-bar-wrap"><div class="analysis-hist-bar" style="height:${pct}%;background:${colors[i % colors.length]}"></div></div>
      <span class="analysis-hist-lbl">${escapeHtml(b.label)}</span>
    </div>`;
  }).join('');

  host.innerHTML = `
    <article class="hs-card analysis-chart-card">
      <div class="hs-row-between"><span class="hs-label">${escapeHtml(data.day)}</span><span class="hs-status">峰值均值 ${escapeHtml(number(data.mean_rhes, 1))}</span></div>
      <h2>24h 全城道路热暴露趋势</h2>
      ${curveSvg}
    </article>
    <article class="hs-card analysis-chart-card">
      <div class="hs-row-between"><span class="hs-label">${escapeHtml(integer(data.total_roads))} 段 · ${escapeHtml(number(data.total_length_km, 1))} km</span><span class="hs-status">P10 ${escapeHtml(number(data.p10_rhes, 1))} / P90 ${escapeHtml(number(data.p90_rhes, 1))}</span></div>
      <h2>树冠遮阴分组与 RHES 分布</h2>
      <div class="analysis-cohort-stack">${cohortBars}</div>
      <div class="analysis-hist-grid">${histCols}</div>
    </article>
  `;
}

function currentExportRows() {
  if (state.dailyPlan?.status === 'CONFIRMED' && Array.isArray(state.dailyPlan.plan?.tasks)) {
    return state.dailyPlan.plan.tasks.map((t) => ({
      order: t.order,
      worker: t.worker_label || '1号队员',
      taskId: t.task_id,
      title: t.title,
      street: t.location_name,
      window: `${t.planned_start || ''}–${t.planned_finish || ''}`,
      duration: t.duration_minutes,
      rhes: t.rhes_at_arrival != null ? Number(t.rhes_at_arrival).toFixed(1) : '—',
      status: t.execution_status === 'COMPLETED' ? `已完成(${t.completed_at || ''})` : t.execution_status === 'IN_PROGRESS' ? '进行中' : '待执行',
    }));
  }
  return state.tasks.map((t, idx) => ({
    order: idx + 1,
    worker: '待分配',
    taskId: t.id,
    title: t.title,
    street: t.location?.name || '',
    window: `${t.start}–${t.end}`,
    duration: t.duration,
    rhes: '—',
    status: '未确认下发',
  }));
}

function exportWorkOrderCsv() {
  const rows = currentExportRows();
  if (!rows.length) {
    showSupervisorToast('当前暂无可导出的任务清单。');
    return;
  }
  const header = ['序号', '执行队员', '任务编号', '巡检任务', '道路位置', '计划时段', '预计分钟', '到站RHES', '当前状态'];
  const csvLines = [
    header.join(','),
    ...rows.map((r) => [r.order, r.worker, r.taskId, r.title, r.street, r.window, r.duration, r.rhes, r.status]
      .map((cell) => `"${String(cell ?? '').replace(/"/g, '""')}"`).join(',')),
  ];
  const blob = new Blob([`\uFEFF${csvLines.join('\r\n')}`], { type: 'text/csv;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `HeatShield-派工单-${state.taskPayload?.date || shanghaiDate()}.csv`;
  document.body.append(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
  showSupervisorToast('已导出 CSV 派工单。');
}

function printWorkOrder() {
  const rows = currentExportRows();
  if (!rows.length) {
    showSupervisorToast('当前暂无可打印的派工单。');
    return;
  }
  const strategy = state.dailyPlan?.status === 'CONFIRMED'
    ? strategyLabel(state.dailyPlan.plan?.selected_strategy)
    : '待确认草稿';
  const popup = window.open('', '_blank', 'width=960,height=720');
  if (!popup) {
    window.print();
    return;
  }
  popup.document.write(`<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>HeatShield 高温错峰巡检派工单</title>
    <style>body{font:14px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;color:#172536;padding:28px;max-width:900px;margin:auto}h1{margin:0 0 6px;font-size:22px}p.meta{margin:0 0 18px;color:#52636d}table{width:100%;border-collapse:collapse;margin-bottom:18px}th,td{border:1px solid #cbd5e1;padding:8px 10px;text-align:left}th{background:#f1f5f9}.foot{font-size:12px;color:#64748b;border-top:1px solid #e2e8f0;padding-top:10px}</style>
    </head><body>
    <h1>HeatShield · 城市道路高温错峰巡检派工单</h1>
    <p class="meta">日期：${escapeHtml(state.taskPayload?.date || shanghaiDate())} · 采用策略：${escapeHtml(strategy)} · 班组人数：${escapeHtml(String(state.dailyPlan?.plan?.worker_count || state.workerCount))} 人</p>
    <table><thead><tr><th>序号</th><th>队员</th><th>编号</th><th>任务名称</th><th>道路</th><th>计划时段</th><th>时长</th><th>到站 RHES</th><th>执行状态</th></tr></thead>
    <tbody>${rows.map((r) => `<tr><td>${escapeHtml(r.order)}</td><td>${escapeHtml(r.worker)}</td><td>${escapeHtml(r.taskId)}</td><td>${escapeHtml(r.title)}</td><td>${escapeHtml(r.street)}</td><td>${escapeHtml(r.window)}</td><td>${escapeHtml(r.duration)} 分钟</td><td>${escapeHtml(r.rhes)}</td><td>${escapeHtml(r.status)}</td></tr>`).join('')}</tbody></table>
    <p class="foot">声明：RHES（0–100）为基于公开气象与城市形态构建的相对热暴露排序代理指标，不等同于 WBGT 或职业医学安全限值；现场作业须遵守国家防暑降温管理规定。</p>
    <script>window.onload=()=>setTimeout(()=>window.print(),180);<\/script></body></html>`);
  popup.document.close();
}

async function loadFieldAlerts() {
  try {
    const res = await api(endpoints.fieldDistress, { cache: 'no-store' }, 8000);
    renderFieldAlertBanner(Array.isArray(res?.alerts) ? res.alerts : []);
  } catch { /* non-fatal */ }
}

function renderFieldAlertBanner(alerts) {
  const banner = $('#supervisor-sos-banner');
  if (!banner) return;
  if (!alerts.length) {
    banner.hidden = true;
    banner.innerHTML = '';
    return;
  }
  const latest = alerts[0];
  const st = latest.nearest_station;
  const stationHint = st
    ? `推荐参考补给点（开放状态由主管确认）：${st.title}${st.distance_m != null ? `（距当前约 ${Math.round(Number(st.distance_m))}m）` : ''}`
    : '已提示该队员立即停止户外作业并就近纳凉补水';
  banner.hidden = false;
  banner.innerHTML = `
    <div class="supervisor-sos-content">
      <div class="supervisor-sos-info">
        <strong>🚨 现场高温不适求助：${escapeHtml(latest.worker_label || '现场队员')} / ${escapeHtml(latest.task_title || '巡检中')}（${escapeHtml(latest.symptom || '高温不适')}，${escapeHtml(latest.created_at_local || '')}）</strong>
        <p>${escapeHtml(stationHint)}</p>
      </div>
      <div class="hs-actions">
        <button type="button" class="hs-button supervisor-sos-reassign-btn" data-sos-reassign="${escapeHtml(latest.alert_id)}">一键转派剩余任务并重排</button>
        <button type="button" class="hs-button" data-sos-dismiss="${escapeHtml(latest.alert_id)}">已电话确认</button>
      </div>
    </div>
  `;
  banner.querySelector('[data-sos-reassign]')?.addEventListener('click', (event) => {
    void handleDistressReassign(latest, event.currentTarget);
  });
  banner.querySelector('[data-sos-dismiss]')?.addEventListener('click', (event) => {
    void handleDistressDismiss(latest.alert_id, event.currentTarget);
  });
}

async function handleDistressDismiss(alertId, btn) {
  if (btn) btn.disabled = true;
  try {
    await postJson(endpoints.resolveFieldDistress(alertId), { action: 'DISMISS' }, 8000);
    showSupervisorToast('已记录电话确认并关闭求助告警');
    await loadFieldAlerts();
  } catch (err) {
    showSupervisorToast(`处理失败：${mapError(err, 'supervisor')}`);
  } finally {
    if (btn?.isConnected) btn.disabled = false;
  }
}

async function handleDistressReassign(alert, btn) {
  if (btn) btn.disabled = true;
  const prevWorkerCount = state.workerCount;
  const prevUserSet = state.workerCountUserSet;
  const relievedLabel = alert.worker_label || `${alert.worker_id || 1}号队员`;
  try {
    if (!state.tasks.length) {
      await postJson(endpoints.resolveFieldDistress(alert.alert_id), {
        action: 'REASSIGN',
        note: `已响应 ${relievedLabel} 求助并通知就近休整（当前任务清单为空）`,
      }, 8000);
      await loadFieldAlerts();
      showSupervisorToast('已通知队员前往参考补给点休整（当前任务清单为空）');
      return;
    }
    const wasSingleCrew = prevWorkerCount <= 1;
    if (prevWorkerCount > 1) {
      state.workerCount = Math.max(1, prevWorkerCount - 1);
      state.workerCountUserSet = true;
      const wcSel = $('#supervisor-worker-count');
      if (wcSel) wcSel.value = String(state.workerCount);
    }
    forgetCompletedScheduleJob();
    state.schedule = null;
    state.autoScheduleSig = null;
    setPage('schedule');
    showSupervisorToast(
      wasSingleCrew
        ? `已锁定已完站点，正在为替班队员增量重排 ${relievedLabel} 剩余任务…`
        : `已排除退岗队员「${relievedLabel}」并锁定已完站点，正在重排至其余 ${state.workerCount} 名在岗队员…`
    );
    await runSchedule();
    if (!state.schedule?.available) {
      throw new Error('重排未返回可用方案，告警保持待处理状态');
    }
    await postJson(endpoints.resolveFieldDistress(alert.alert_id), {
      action: 'REASSIGN',
      note: wasSingleCrew
        ? `主管已响应 ${relievedLabel}（ID=${alert.worker_id || 1}）求助并完成替班重排，待确认下发`
        : `主管已响应 ${relievedLabel}（ID=${alert.worker_id || 1}）退岗求助并完成减员重排（其余 ${state.workerCount} 名在岗队员接替，待确认下发）`,
    }, 8000);
    await loadFieldAlerts();
    state.dailyPlanNotice = {
      tone: 'success',
      text: wasSingleCrew
        ? `已响应「${relievedLabel}」高温求助并完成替班剩余任务滚动重排，点击「确认下发」即可同步！`
        : `已响应「${relievedLabel}」退岗求助并完成其余 ${state.workerCount} 名在岗队员减员重排，确认接班人后点击「确认下发」即可同步！`,
    };
    renderSchedule();
    $('#supervisor-comparison-table')?.scrollIntoView({ behavior: 'smooth', block: 'center' });
  } catch (err) {
    state.workerCount = prevWorkerCount;
    state.workerCountUserSet = prevUserSet;
    const wcSel = $('#supervisor-worker-count');
    if (wcSel) wcSel.value = String(prevWorkerCount);
    showSupervisorToast(`转派重排失败（求助告警仍保持待处理）：${mapError(err, 'supervisor')}`);
  } finally {
    if (btn?.isConnected) btn.disabled = false;
  }
}

async function boot() {
  wire();
  renderScheduleStartLabel();
  const requestedView = params.get('view');
  if (requestedView === 'schedule' || requestedView === 'analysis') setPage(requestedView, { syncUrl: false });
  const mapReady = initMap();
  void initScrubber();
  await loadData(false);
  const pending = pendingScheduleJob();
  const saved = completedScheduleJob();
  const completed = saved?.date === shanghaiDate() && saved.scenarioId === scenarioId ? saved : null;
  const recoverable = pending || completed;
  if (recoverable?.date === shanghaiDate() && recoverable.scenarioId === scenarioId
      && Array.isArray(recoverable.temporaryTasks)) {
    const temporary = validTemporaryTasks(recoverable.temporaryTasks);
    const drafts = new Map(temporary.map((task) => [task.task_id, task]));
    for (const task of state.temporaryTasks) drafts.set(task.task_id, task);
    state.temporaryTasks = [...drafts.values()];
    saveTemporaryTasks();
    const byId = new Map(state.tasksRaw.map((task) => [task.task_id, task]));
    for (const task of temporary) if (!byId.has(task.task_id)) byId.set(task.task_id, task);
    state.tasksRaw = [...byId.values()];
    applyWindowOverride();
    applyDurationOverrides();
  }
  await loadDailyPlan();
  await syncDailyPlanTaskSet();
  void loadFieldAlerts();
  renderOverview();
  renderSchedule();
  if (state.page === 'analysis') void loadRoadAnalytics();
  if (pending) await runSchedule(pending);
  else if (completed) await runSchedule(completed);
  else if (state.page === 'schedule') await maybeAutoRunSchedule();
  subscribeRealtimeEvents((evt) => {
    if (evt?.type === 'FIELD_DISTRESS') {
      showSupervisorToast(`🚨 现场高温求助：${evt.worker_label || '队员'}（${evt.task_title || ''} · ${evt.symptom || '高温不适'}）`);
      void loadFieldAlerts();
    } else if (evt?.type === 'FIELD_DISTRESS_RESOLVED') {
      void loadFieldAlerts();
    } else if (evt?.type === 'TASK_STATUS_UPDATED') {
      const statusText = evt.execution_status === 'COMPLETED' ? '已完成' : evt.execution_status === 'IN_PROGRESS' ? '开始巡检' : '重置为待办';
      showSupervisorToast(`现场回传：${evt.task_title || evt.task_id} ${statusText}（完单 ${evt.completed_count}/${evt.total_count}）`);
      void loadDailyPlan();
    } else if (evt?.type === 'DEMO_CHANGED') {
      if (Date.now() - (state.lastLocalTaskMutationAt || 0) < 3500) return;
      state.workerCountUserSet = false;
      state.autoScheduleSig = null;
      void refreshLiveData();
    } else if (evt?.type === 'PLAN_CONFIRMED') {
      void loadDailyPlan();
    }
  });
  await Promise.allSettled([loadHeat(), mapReady]);
  window.setTimeout(() => launchSupervisorTour(false), 500);
}

async function handleDateRollover() {
  if (explicitScenarioId || !isTodayDemoPayload(state.taskPayload)
      || state.taskPayload?.date === shanghaiDate()) return;
  const previousScenario = scenarioId;
  try { await api(`${endpoints.dailyPlan}?scenario_id=${encodeURIComponent(previousScenario)}`, {}, 10000); } catch { /* server retains fail-closed stale state */ }
  setActiveScenario(null);
  forgetCompletedScheduleJob();
  state.schedule = null;
  state.dailyPlan = { status: 'UNSCHEDULED', plan: null, stale_reason: null };
  state.dailyPlanNotice = { tone: 'danger', text: '已跨日，请重新排程。' };
  await loadData();
  await loadDailyPlan();
  renderOverview();
  renderSchedule();
}

boot().catch((error) => {
  state.errors.boot = mapError(error, 'supervisor');
  updateServiceStatus();
  renderOverview();
});

window.setInterval(() => { refreshFreshnessDisplay(); void handleDateRollover(); }, 30000);
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) refreshFreshnessDisplay();
});

if (new URLSearchParams(window.location.search).get('debug') === '1') {
  window.__heatshieldSupervisorDebug = {
    state, setPage, runSchedule, confirmDailyPlan, renderOverview, renderSchedule,
    refreshFreshnessDisplay,
  };
}
