import { api, endpoints, postJson, subscribeRealtimeEvents } from '../shared/api.js?v=desktop-v18';
import { startAntTour } from '../shared/ant-tour.js?v=desktop-v18';
import { speakZh, stopSpeaking } from '../shared/speech-guide.js?v=desktop-v18';
import { confirmedPlanKey, publicBaselineInfo } from '../shared/product-notices.js?v=e7-product-20261105-2';
import { mapEmpty, mapError } from '../shared/error-mapper.js';
import { weatherPolicy } from '../shared/weather-policy.js';
import {
  distance, escapeHtml, heatLevel, integer, localTime, minutes, number, finiteNumber,
  freshnessAgeSeconds, freshnessLabel, weatherStatus, routeLabel, routeMetric, routeResultsClose, safeName, sourceLabel, utcLocalTime,
} from '../shared/formatters.js';
import {
  bindCitywideTemporalControls, createHeatMap, fitMapToPoints, refreshCitywideViewport, setHeatField,
  setHeatLayerVisibility, setMapPoints, setMapRoutes,
} from '../shared/map-shared.js?v=desktop-v5';
import {
  workerEnvironmentVM, workerRouteVM, workerTaskVM,
} from '../shared/view-model.js?v=e7-product-20261105-2';

const explicitScenarioId = new URLSearchParams(window.location.search).get('scenario_id');
let scenarioId = explicitScenarioId;
let dailyPlanUrl = scenarioId
  ? `${endpoints.dailyPlan}?scenario_id=${encodeURIComponent(scenarioId)}`
  : endpoints.dailyPlan;
let dailyPlanRequestVersion = 0;
let sharedPlanRefreshPending = false;
let lastDailyPlanKey = null;
let tasksRequestVersion = 0;

const state = {
  page: 'home',
  currentRaw: null,
  environment: workerEnvironmentVM(null),
  replayRaw: null,
  replayEnvironment: workerEnvironmentVM(null),
  forecast: null,
  plan: null,
  planLoading: false,
  routeRequest: 0,
  routeLoading: false,
  routeStatus: '',
  heatRows: [],
  tasksRaw: [],
  tasks: [],
  dailyPlan: null,
  dailyPlanStatus: 'UNSCHEDULED',
  confirmedPlanKey: null,
  workerCount: 1,
  selectedWorkerId: 0,
  taskPayload: null,
  selectedTaskId: null,
  selectionRevision: 0,
  originRevision: 0,
  destinationRevision: 0,
  origin: null,
  destination: null,
  routeData: {},
  routeOptions: [],
  selectedRouteKey: null,
  recommendedRouteKey: null,
  alongPlaces: [],
  shadeHighlights: [],
  checkInBusy: false,
  map: null,
  mapInitializing: false,
  pickMode: null,
  mapLayerOn: sessionStorage.getItem('heatshield-map-layer') !== 'false',
  errors: {},
  prefs: {
    sunlight: localStorage.getItem('heatshield-sunlight-mode') === 'true',
    largeText: localStorage.getItem('heatshield-large-text') === 'true',
    dark: localStorage.getItem('heatshield-dark') === 'true',
    voice: localStorage.getItem('heatshield-voice') === 'true',
  },
};
let citywideTemporalControls = null;
let mapInitPromise = null;
let mapNoticeTimer = null;
let routeDraftReady = false;
let routingBounds = null;
const ROUTE_DRAFT_KEY = 'heatshield-route-draft-v1';

function restoreRouteDraft() {
  try {
    const draft = JSON.parse(sessionStorage.getItem(ROUTE_DRAFT_KEY));
    const validPoint = (p) => p?.resolved && Number.isFinite(p.longitude) && Number.isFinite(p.latitude)
      && Math.abs(p.longitude) <= 180 && Math.abs(p.latitude) <= 90;
    const samePlan = !state.confirmedPlanKey || draft?.confirmedPlanKey === state.confirmedPlanKey;
    if (draft?.date === shanghaiToday() && draft.scenarioId === scenarioId && samePlan
        && (!draft.taskId || state.tasks.some((task) => task.id === draft.taskId))) {
      if (draft.originManual && validPoint(draft.origin)) { state.origin = draft.origin; state.originRevision += 1; }
      if (draft.destinationManual && validPoint(draft.destination)) { state.destination = draft.destination; state.destinationRevision += 1; }
      if (draft.taskManual && draft.taskId) { state.selectedTaskId = draft.taskId; state.selectionRevision += 1; }
    }
  } catch { /* local selection recovery is optional */ }
  routeDraftReady = true;
}

function saveRouteDraft() {
  if (!routeDraftReady) return;
  try { sessionStorage.setItem(ROUTE_DRAFT_KEY, JSON.stringify({
    date: shanghaiToday(), scenarioId, confirmedPlanKey: state.confirmedPlanKey,
    taskId: state.selectedTaskId, taskManual: state.selectionRevision > 0,
    origin: state.origin, destination: state.destination,
    originManual: state.originRevision > 0, destinationManual: state.destinationRevision > 0,
  })); } catch { /* never block routing if browser storage is disabled */ }
}

function swapRoutePoints() {
  const destination = state.destination || selectedTask()?.location;
  if (!state.origin?.resolved || !destination?.resolved) { setMapNotice('请先设置起点和终点。'); return; }
  const origin = state.origin;
  state.origin = { ...destination };
  state.destination = { ...origin };
  state.originRevision += 1;
  state.destinationRevision += 1;
  state.pickMode = null;
  invalidateRoutes();
  renderMap();
  saveRouteDraft();
  setMapNotice('起终点已交换，请重新规划路线。');
}

async function showRoutingCoverage() {
  const button = $('#worker-route-coverage');
  if (button) button.disabled = true;
  try {
    await ensureMapInitialized();
    if (!state.map) throw new Error('地图暂不可用');
    if (!routingBounds) {
      const roads = await api(endpoints.roads, {}, 30000);
      const bounds = [Infinity, Infinity, -Infinity, -Infinity];
      const visit = (coordinates) => {
        if (!Array.isArray(coordinates)) return;
        if (Number.isFinite(coordinates[0]) && Number.isFinite(coordinates[1])) {
          const [x, y] = coordinates;
          if (Math.abs(x) > 180 || Math.abs(y) > 90) return;
          bounds[0] = Math.min(bounds[0], x); bounds[1] = Math.min(bounds[1], y);
          bounds[2] = Math.max(bounds[2], x); bounds[3] = Math.max(bounds[3], y);
        } else coordinates.forEach(visit);
      };
      for (const feature of roads?.features || []) visit(feature.geometry?.coordinates);
      if (!bounds.every(Number.isFinite)) throw new Error('可规划路网范围暂不可用');
      routingBounds = [[bounds[0], bounds[1]], [bounds[2], bounds[3]]];
    }
    state.map.fitBounds(routingBounds, { padding: 60, maxZoom: 13, duration: 650 });
    setMapSheetSnap('peek');
    setMapNotice('已回到下沙，请在道路附近选点。');
  } catch (error) { setMapNotice(error?.message || '路网范围暂不可用'); }
  finally { if (button) button.disabled = false; }
}

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];

function el(tag, className = '', text = '') {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== '') node.textContent = text;
  return node;
}

function setText(selector, value) {
  const node = $(selector);
  if (node) node.textContent = value ?? '';
}

function show(selector, visible = true) {
  const node = $(selector);
  if (node) node.hidden = !visible;
}

function notify(message, duration = 4200) {
  const node = $('#worker-toast');
  if (!node) return;
  node.textContent = message;
  node.hidden = false;
  window.clearTimeout(notify.timer);
  notify.timer = window.setTimeout(() => { node.hidden = true; }, duration);
}

function setActiveScenario(id) {
  if (scenarioId !== (id || null)) {
    lastDailyPlanKey = null;
    dailyPlanRequestVersion += 1;
  }
  scenarioId = id || null;
  dailyPlanUrl = scenarioId
    ? `${endpoints.dailyPlan}?scenario_id=${encodeURIComponent(scenarioId)}`
    : endpoints.dailyPlan;
}

function applyPreferences() {
  document.documentElement.dataset.theme = state.prefs.dark ? 'dark' : 'light';
  document.documentElement.dataset.largeText = state.prefs.largeText ? 'true' : 'false';
  document.documentElement.dataset.sunlight = state.prefs.sunlight ? 'true' : 'false';
  document.body?.classList.toggle('is-sunlight-mode', Boolean(state.prefs.sunlight));
  const sunlight = $('#worker-sunlight-mode');
  const large = $('#worker-large-text');
  const dark = $('#worker-dark-mode');
  const voice = $('#worker-voice');
  if (sunlight) sunlight.checked = Boolean(state.prefs.sunlight);
  if (large) large.checked = state.prefs.largeText;
  if (dark) dark.checked = state.prefs.dark;
  if (voice) voice.checked = state.prefs.voice;
  const voicePill = $('#worker-voice-pill');
  if (voicePill) {
    voicePill.setAttribute('aria-pressed', String(Boolean(state.prefs.voice)));
    voicePill.classList.toggle('is-voice-on', Boolean(state.prefs.voice));
    voicePill.textContent = state.prefs.voice ? '🔊 语音开' : '🔇 语音';
  }
}

function savePreference(name, value) {
  state.prefs[name] = Boolean(value);
  const storageKey = {
    sunlight: 'heatshield-sunlight-mode',
    largeText: 'heatshield-large-text',
    dark: 'heatshield-dark',
    voice: 'heatshield-voice',
  }[name];
  if (storageKey) localStorage.setItem(storageKey, String(Boolean(value)));
  applyPreferences();
}

function selectedTask() {
  if (state.dailyPlanStatus === 'STALE') return null;
  if (state.selectionRevision === 0 && state.dailyPlanStatus === 'CONFIRMED') {
    return nextActionableTask() || state.tasks[0] || null;
  }
  const selected = state.tasks.find((task) => task.id === state.selectedTaskId) || state.tasks[0] || null;
  return state.selectionRevision === 0 && taskIsPast(selected) ? nextActionableTask() : selected;
}

function taskLocationSupport(task) {
  const name = String(task?.location?.name || '地点待确认');
  const internalRoadId = /[a-f0-9]{8,}[_-][a-z0-9_-]+\b|[a-f0-9]{8}-[a-f0-9-]{27}/i.test(name);
  if (!internalRoadId) return name;
  if (!task?.location?.resolved) return '地点待确认';
  return name.startsWith('未命名道路') ? '未命名道路' : '地图选定位置';
}

function shanghaiClock() {
  const replayMs = Date.parse(state.taskPayload?.replay?.departure_utc || '');
  const nowMs = Number.isFinite(replayMs) ? replayMs : Date.now();
  const parts = Object.fromEntries(new Intl.DateTimeFormat('en-CA', {
    timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
  }).formatToParts(new Date(nowMs)).map((part) => [part.type, part.value]));
  return { date: `${parts.year}-${parts.month}-${parts.day}`, minutes: Number(parts.hour) * 60 + Number(parts.minute), nowMs };
}

function taskIsPast(task, clock = shanghaiClock()) {
  if (state.dailyPlanStatus !== 'CONFIRMED' || !task) return false;
  const exactFinish = task.plannedFinishUtc ? Date.parse(task.plannedFinishUtc) : NaN;
  if (Number.isFinite(exactFinish) && Number.isFinite(clock.nowMs)) return clock.nowMs >= exactFinish;
  const planDate = String(state.dailyPlan?.date || state.dailyPlan?.plan?.date || state.taskPayload?.date || clock.date).slice(0, 10);
  if (planDate < clock.date) return true;
  if (planDate > clock.date) return false;
  const match = String(task.end || '').match(/^(\d{1,2}):(\d{2})$/);
  return Boolean(match && Number(match[1]) * 60 + Number(match[2]) <= clock.minutes);
}

function taskIsInProgress(task, clock = shanghaiClock()) {
  if (!task || state.dailyPlanStatus !== 'CONFIRMED' || taskIsPast(task, clock)) return false;
  const exactStart = task.plannedStartUtc ? Date.parse(task.plannedStartUtc) : NaN;
  if (Number.isFinite(exactStart) && Number.isFinite(clock.nowMs)) return clock.nowMs >= exactStart;
  const planDate = String(state.dailyPlan?.date || state.taskPayload?.date || clock.date).slice(0, 10);
  const match = String(task.start || '').match(/^(\d{1,2}):(\d{2})$/);
  return planDate === clock.date && Boolean(match && Number(match[1]) * 60 + Number(match[2]) <= clock.minutes);
}

function taskHasPlannedTime(task) {
  return /^(\d{1,2}):(\d{2})$/.test(String(task?.start || ''));
}

function taskHasPlannedWindow(task) {
  return taskHasPlannedTime(task) && /^(\d{1,2}):(\d{2})$/.test(String(task?.end || ''));
}

function visibleWorkerTasks(tasks = state.tasks) {
  if (state.dailyPlanStatus !== 'CONFIRMED' || state.workerCount <= 1 || !state.selectedWorkerId) {
    return tasks;
  }
  return tasks.filter((t) => Number(t.workerId) === Number(state.selectedWorkerId));
}

function nextActionableTask() {
  if (state.dailyPlanStatus !== 'CONFIRMED') return null;
  const clock = shanghaiClock();
  const pool = [...visibleWorkerTasks(state.tasks)].sort((a, b) => (a.planOrder || 0) - (b.planOrder || 0));
  return pool.find((task) => task.executionStatus !== 'COMPLETED' && taskHasPlannedTime(task) && !taskIsPast(task, clock))
    || pool.find((task) => task.executionStatus !== 'COMPLETED')
    || pool[0] || null;
}

function defaultLegOriginFor(task) {
  if (state.dailyPlanStatus === 'CONFIRMED' && task) {
    const pool = [...visibleWorkerTasks(state.tasks)].sort((a, b) => (a.planOrder || 0) - (b.planOrder || 0));
    const idx = pool.findIndex((item) => item.id === task.id);
    if (idx > 0) {
      const prev = pool[idx - 1];
      if (prev?.location?.resolved) {
        return {
          longitude: prev.location.longitude,
          latitude: prev.location.latitude,
          name: prev.location.name || prev.title,
          resolved: true,
        };
      }
    }
  }
  const depot = state.taskPayload?.depot_lonlat;
  if (Array.isArray(depot) && Number.isFinite(Number(depot[0])) && Number.isFinite(Number(depot[1]))) {
    return {
      longitude: Number(depot[0]),
      latitude: Number(depot[1]),
      name: state.dailyPlan?.start_location?.name?.split('·')?.pop()?.replace(/（.*$/, '')?.trim() || '集结点',
      resolved: true,
      replayDepot: true,
    };
  }
  return state.origin;
}

async function updateTaskExecutionStatus(task, executionStatus) {
  if (!task || state.checkInBusy || state.dailyPlanStatus !== 'CONFIRMED') return;
  state.checkInBusy = true;
  renderAll();
  try {
    await postJson(endpoints.dailyPlanTaskStatus, {
      task_id: task.id,
      execution_status: executionStatus,
      ...(scenarioId ? { scenario_id: scenarioId } : {}),
      ...(task.workerId ? { worker_id: Number(task.workerId) } : {}),
    }, 10000);
    lastDailyPlanKey = null;
    await updateDailyPlan({ refreshMap: true });
    if (executionStatus === 'COMPLETED') {
      state.selectionRevision = 0;
      state.originRevision = 0;
      state.destinationRevision = 0;
      const next = nextActionableTask();
      if (next && next.executionStatus !== 'COMPLETED') {
        state.selectedTaskId = next.id;
        state.origin = defaultLegOriginFor(next);
        state.destination = next.location?.resolved ? { ...next.location } : null;
        invalidateRoutes();
        const msg = `已完成「${task.title}」，自动切换至下一站「${next.title}」`;
        notify(msg);
        if (state.prefs.voice) speakZh(`已完成${task.title}打卡，自动切换至下一站${next.title}，请注意补水防暑。`);
      } else {
        const msg = `已完成「${task.title}」，今日排期任务已全部完工！`;
        notify(msg);
        if (state.prefs.voice) speakZh(`已完成${task.title}打卡，今日全部巡检任务已完工，辛苦了，请及时纳凉补水。`);
      }
    } else if (executionStatus === 'IN_PROGRESS') {
      notify(`已开始「${task.title}」现场巡检`);
      if (state.prefs.voice) speakZh(`已开始${task.title}现场巡检，请注意高温防暑。`);
    } else {
      notify(`已将「${task.title}」重置为待执行`);
    }
  } catch (error) {
    notify(mapError(error, 'general'));
  } finally {
    state.checkInBusy = false;
    renderAll();
  }
}

function renderWorkerFilterBar() {
  if (state.dailyPlanStatus !== 'CONFIRMED' || state.workerCount <= 1) return '';
  const options = [{ id: 0, label: `全部队员（${state.workerCount}人）` }];
  for (let w = 1; w <= state.workerCount; w += 1) {
    options.push({ id: w, label: `${w}号队员` });
  }
  return `<div class="worker-crew-pills" role="group" aria-label="切换班组队员视角">${options.map((opt) => `<button type="button" class="worker-crew-pill ${Number(state.selectedWorkerId) === opt.id ? 'is-active' : ''}" data-worker-crew="${opt.id}">${escapeHtml(opt.label)}</button>`).join('')}</div>`;
}

function bindWorkerFilterEvents(root) {
  root?.querySelectorAll('[data-worker-crew]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.selectedWorkerId = Number(btn.dataset.workerCrew) || 0;
      const pool = visibleWorkerTasks(state.tasks);
      if (pool.length && !pool.some((t) => t.id === state.selectedTaskId)) {
        setSelectedTask(pool[0].id);
        return;
      }
      renderAll();
    });
  });
}

function setSelectedTask(id) {
  const task = state.tasks.find((item) => item.id === id) || state.tasks[0] || null;
  state.selectionRevision += 1;
  state.destinationRevision += 1;
  state.selectedTaskId = task?.id || null;
  state.destination = task?.location?.resolved ? { ...task.location } : null;
  invalidateRoutes();
  saveRouteDraft();
  loadTodayPlan();
  renderAll();
}

function currentAlert() {
  if (state.dailyPlanStatus === 'STALE') return '今日任务已变化，等待重新安排。';
  if (state.dailyPlanStatus === 'UNAVAILABLE') return '今日安排暂不可用';
  if (state.errors.current) return state.errors.current;
  const unresolved = state.tasks.find((task) => !task.location.resolved);
  if (unresolved) return `${unresolved.title} 的地点未确认，请在地图中选点。`;
  if (state.environment.available && state.environment.heatKey === 'very-high') return '热暴露较高，查看路线并留意现场。';
  return '';
}

function forecastIsUsable() {
  return state.forecast?.available === true
    && state.forecast?.forecast_class === 'FORECAST'
    && state.forecast?.rhes_compatible === true;
}

function reminderItems() {
  const items = [];
  const alert = currentAlert();
  if (alert) items.push({ title: '作业提醒', text: alert, tone: 'warning' });
  const task = selectedTask();
  if (task && !task.location.resolved) items.push({ title: '任务地点', text: `${task.title} 的地点未确认。`, tone: 'warning' });
  if (state.dailyPlanStatus === 'CONFIRMED' && state.tasks.length) {
    const ordered = [...visibleWorkerTasks(state.tasks)].sort((a, b) => (a.planOrder || 0) - (b.planOrder || 0));
    const pendingList = ordered.filter((t) => t.executionStatus !== 'COMPLETED');
    if (pendingList.length >= 2) {
      items.push({
        title: '分段补水节奏',
        text: `完成「${pendingList[0].title}」与「${pendingList[1].title}」（约 ${pendingList[1].end}）后，建议在附近树荫走廊补水休整 10 分钟（规划辅助建议，非医学安全阈值）。`,
        tone: 'success',
      });
    }
    const highRhes = pendingList.find((t) => Number(t.rhesAtArrival) >= 68);
    if (highRhes) {
      items.push({
        title: '遮阴绕行建议',
        text: `「${highRhes.title}」（计划 ${highRhes.start}）周边道路相对热暴露较高（到站 RHES ${number(highRhes.rhesAtArrival, 1)}），前往时建议优先采用地图“低热路线”。`,
        tone: 'warning',
      });
    }
  }
  if (!state.taskPayload?.replay && state.forecast && !forecastIsUsable()) items.push({ title: '天气', text: '暂无可用预报。', tone: 'warning' });
  return items;
}

function recommendedRouteKey() {
  if (state.taskPayload?.replay) {
    const hv = state.replayEnvironment?.heatValue;
    return Number.isFinite(hv) && hv >= 65 ? 'low_heat' : 'balanced';
  }
  return weatherPolicy(state.currentRaw, state.environment.heatValue).recommended_key;
}

function updateHeader() {
  const replay = state.taskPayload?.replay;
  if (replay) {
    const env = state.replayEnvironment;
    const depClock = utcLocalTime(replay.departure_utc, '');
    if (env?.available) {
      const temp = env.temperature === '—' ? '' : ` · ${env.temperature}`;
      const rhesPart = env.heatValue != null
        ? ` · 均值 ${number(env.heatValue, 1)}`
        : '';
      setText('#worker-weather-line', `杭州钱塘${depClock ? ` · ${depClock}` : ''}${temp}${rhesPart}`);
    } else {
      setText('#worker-weather-line', `杭州钱塘${depClock ? ` · ${depClock}` : ''}`);
    }
    return;
  }
  const location = '杭州';
  if (!state.environment.available) {
    const loading = !state.currentRaw && state.errors.current === undefined;
    setText('#worker-weather-line', `${location} · ${loading ? '天气加载中' : '天气暂不可用'}`);
    return;
  }
  const weather = state.environment.weather;
  const temperature = state.environment.temperature === '—' ? '' : ` ${state.environment.temperature}`;
  const freshness = weatherStatus(state.environment.freshness);
  setText('#worker-weather-line', `${location} · ${weather}${temperature} · ${freshness}`);
}

function setPage(page, { syncUrl = true } = {}) {
  const valid = ['home', 'tasks', 'map', 'reminders', 'settings'];
  state.page = valid.includes(page) ? page : 'home';
  if (syncUrl) {
    const nextUrl = new URL(window.location.href);
    if (state.page === 'home') nextUrl.searchParams.delete('tab');
    else nextUrl.searchParams.set('tab', state.page);
    window.history.replaceState(null, '', `${nextUrl.pathname}${nextUrl.search}`);
  }
  $('#worker-app')?.classList.toggle('is-map-open', state.page === 'map');
  $$('[data-page]').forEach((node) => node.classList.toggle('is-active', node.dataset.page === state.page));
  $$('[data-nav]').forEach((node) => {
    const active = node.dataset.nav === state.page;
    node.classList.toggle('is-active', active);
    if (active) node.setAttribute('aria-current', 'page');
    else node.removeAttribute('aria-current');
  });
  if (state.page === 'map') {
    const curTask = selectedTask();
    if (state.dailyPlanStatus === 'CONFIRMED' && curTask?.location?.resolved && !state.routeOptions.length && !state.routeLoading) {
      if (state.originRevision === 0 || !state.origin?.resolved) {
        state.origin = defaultLegOriginFor(curTask);
      }
      if (state.destinationRevision === 0 || !state.destination?.resolved) {
        state.destination = { ...curTask.location };
      }
    }
    const readyPromise = ensureMapInitialized();
    renderMap();
    window.setTimeout(() => state.map?.resize(), 0);
    if (state.origin?.resolved && (state.destination?.resolved || curTask?.location?.resolved)
        && !state.routeOptions.length && !state.routeLoading) {
      void readyPromise.then(() => {
        if (state.page === 'map' && !state.routeOptions.length && !state.routeLoading) {
          return calculateRoutes();
        }
        return undefined;
      });
    }
  }
  if (state.page === 'reminders') renderReminders();
  if (state.page === 'settings') applyPreferences();
}

function ensureMapInitialized() {
  if (state.map) return Promise.resolve(state.map.__hsReady).then(() => state.map);
  if (!mapInitPromise) {
    state.mapInitializing = true;
    mapInitPromise = initMap().finally(() => {
      state.mapInitializing = false;
      mapInitPromise = null;
    });
  }
  return mapInitPromise;
}

function setLegendExpanded(expanded) {
  const legend = $('.worker-map-legend');
  const button = $('#worker-legend-toggle');
  if (!legend || !button) return;
  legend.dataset.expanded = String(Boolean(expanded));
  button.setAttribute('aria-expanded', String(Boolean(expanded)));
}

function setLayerMenuOpen(open) {
  const menu = $('#worker-layer-menu');
  const button = $('#worker-layer-menu-toggle');
  if (!menu || !button) return;
  menu.classList.toggle('is-open', Boolean(open));
  menu.classList.toggle('is-closed', !open);
  button.setAttribute('aria-expanded', String(Boolean(open)));
}

function setMapSheetSnap(snap) {
  const sheet = $('.worker-route-sheet');
  const handle = $('#worker-sheet-handle');
  if (!sheet || !['peek', 'half', 'full'].includes(snap)) return;
  sheet.dataset.sheetSnap = snap;
  const mapPage = $('#worker-page-map');
  if (mapPage) mapPage.dataset.sheetSnap = snap;
  if (handle) {
    const labels = { peek: '展开路线面板', half: '展开更多路线选项', full: '收起路线面板' };
    handle.setAttribute('aria-expanded', String(snap !== 'peek'));
    handle.setAttribute('aria-label', labels[snap]);
    setText('#worker-sheet-action', { peek: '路线设置', half: '展开', full: '收起' }[snap]);
  }
  if (snap !== 'peek') {
    setLegendExpanded(false);
    setLayerMenuOpen(false);
  }
  window.requestAnimationFrame(() => state.map?.resize());
}

function cycleMapSheetSnap() {
  const sheet = $('.worker-route-sheet');
  if (!sheet || !window.matchMedia('(max-width: 480px)').matches) return;
  const next = { peek: 'half', half: 'full', full: 'peek' }[sheet.dataset.sheetSnap] || 'peek';
  setMapSheetSnap(next);
}

function syncMobileMapPresentation() {
  const compact = window.matchMedia('(max-width: 480px)').matches;
  setLegendExpanded(!compact);
  setLayerMenuOpen(false);
  setMapSheetSnap(compact ? 'peek' : 'half');
}

function enterMapPickMode(mode) {
  if (mode !== 'origin' && mode !== 'destination') return;
  state.pickMode = mode;
  clearMapNotice();
  setLegendExpanded(false);
  setLayerMenuOpen(false);
  setMapSheetSnap('peek');
  renderMap();
}

function renderHome() {
  const target = $('#worker-home-content');
  if (!target) return;
  const task = nextActionableTask();
  const confirmed = state.dailyPlanStatus === 'CONFIRMED';
  const stale = state.dailyPlanStatus === 'STALE';
  const unavailable = state.dailyPlanStatus === 'UNAVAILABLE';
  const ordered = [...visibleWorkerTasks(state.tasks)].sort((a, b) => (a.planOrder || 0) - (b.planOrder || 0));
  const pending = !confirmed && !stale && ordered.length > 0;
  const next = task ? ordered[ordered.findIndex((item) => item.id === task.id) + 1] : null;
  const finished = confirmed && ordered.length > 0 && ordered.every((item) => taskIsPast(item));
  const nextRest = confirmed && (state.dailyPlan?.rest_plan?.events || state.dailyPlan?.breaks || []).find((event) => {
    const finish = event.departure_utc || event.end_utc;
    return (event.verified === true || event.facility_verified === true)
      && (!finish || Date.parse(finish) > shanghaiClock().nowMs);
  });

  const completedCount = ordered.filter((item) => item.executionStatus === 'COMPLETED').length;
  const allCompleted = confirmed && ordered.length > 0 && completedCount === ordered.length;
  const status = $('#worker-home-plan-status');
  if (status) {
    status.textContent = confirmed
      ? (completedCount > 0 ? `已完成 ${completedCount}/${ordered.length}` : '已下发')
      : stale ? '待重新安排' : unavailable ? '暂不可用' : '待下发';
    status.classList.toggle('success', confirmed);
    status.hidden = !ordered.length && !confirmed;
  }

  const isZeroTaskEmpty = !ordered.length && !confirmed && !stale && !unavailable && Boolean(state.taskPayload) && !explicitScenarioId;
  const emptyTitle = stale ? '安排待更新' : pending ? `已收到 ${ordered.length} 项任务`
    : unavailable || state.errors.tasks ? '暂时无法获取任务'
    : allCompleted ? '今日排程已全部完成' : finished ? '今日时段已结束' : confirmed && ordered.length ? '作业时间待确认'
      : !state.taskPayload ? '正在获取任务' : '当前暂无已下发任务';
  const emptyDetail = stale ? '请联系主管重新下发'
    : unavailable ? '暂时无法获取安排'
      : pending ? '待主管确认下发'
        : isZeroTaskEmpty ? '请先在主管调度台创建今日巡检任务并确认下发' : '';
  const taskLabel = task?.executionStatus === 'COMPLETED' ? '本站已完成'
    : (task?.executionStatus === 'IN_PROGRESS' || taskIsInProgress(task)) ? '当前作业中' : '待前往';
  const routeIcon = '<svg viewBox="0 0 24 24" width="21" height="21" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m21 3-6.7 18-3.7-7.6L3 9.7 21 3Z"/><path d="m10.6 13.4 5-5"/></svg>';
  const taskIcon = '<span class="worker-day-icon" aria-hidden="true"><svg viewBox="0 0 24 24" width="21" height="21" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M8 6h12M8 12h12M8 18h12M4 6h.01M4 12h.01M4 18h.01"/></svg></span>';
  const checkActions = confirmed && task ? `
    <div class="worker-checkin-bar">
      ${task.executionStatus === 'COMPLETED'
        ? `<button id="worker-checkin-reset" class="hs-button worker-checkin-btn is-outline" type="button" ${state.checkInBusy ? 'disabled' : ''}>撤销完成</button>`
        : `${task.executionStatus !== 'IN_PROGRESS' ? `<button id="worker-checkin-start" class="hs-button worker-checkin-btn is-outline" type="button" ${state.checkInBusy ? 'disabled' : ''}>开始本站作业</button>` : ''}
           <button id="worker-checkin-done" class="hs-button worker-checkin-btn is-complete" type="button" ${state.checkInBusy ? 'disabled' : ''}>✓ 完成本站${next ? ' · 切下一站' : ''}</button>`}
    </div>` : '';
  const zeroTaskActions = isZeroTaskEmpty ? `
    <div class="worker-empty-launchpad">
      <a class="hs-button primary worker-home-cta" href="/supervisor/?view=schedule"><span>前往主管调度台创建并下发任务</span><span class="worker-action-arrow" aria-hidden="true">›</span></a>
      <button id="worker-home-open-map" class="hs-button worker-empty-subbtn" type="button">直接进入地图选点导航</button>
    </div>` : '';
  const pendingSupervisorLink = pending ? '<a class="hs-button worker-goto-supervisor" href="/supervisor/?view=schedule">前往主管调度台下发 ›</a>' : '';
  const locSupport = task ? taskLocationSupport(task) : '';
  const showLocLine = task ? (Boolean(locSupport) && locSupport !== task.title) : Boolean(emptyDetail);
  target.innerHTML = `
    ${renderWorkerFilterBar()}
    <article class="hs-card worker-current-task ${task ? 'has-task' : ''}">
      ${task ? `<div class="hs-row-between"><span class="worker-current-kicker">${taskLabel}${task.workerLabel && state.workerCount > 1 ? ` · ${escapeHtml(task.workerLabel)}` : ''}</span><span class="worker-card-tools"><button id="worker-speak-task" class="worker-mini-voice-btn" type="button" title="语音播报本站任务">🔊 播报</button><span class="worker-task-position">${escapeHtml(integer(ordered.findIndex((x) => x.id === task.id) + 1 || task.planOrder))} / ${ordered.length}</span></span></div>` : ''}
      <h2>${escapeHtml(task?.title || emptyTitle)}</h2>
      ${showLocLine ? `<p class="worker-current-location">${escapeHtml(task ? locSupport : emptyDetail)}</p>` : ''}
      ${task ? `<dl class="worker-current-timing"><div><dt>作业时段</dt><dd>${escapeHtml(task.start)}–${escapeHtml(task.end)}</dd></div><div><dt>时长</dt><dd>${escapeHtml(minutes(task.duration))}</dd></div></dl>` : ''}
      ${!stale && ordered.length ? `<button id="worker-primary-cta" class="hs-button ${task?.location.resolved || pending ? 'primary' : ''} worker-home-cta" type="button">${task?.location.resolved ? `${routeIcon}<span>查看路线</span>` : '<span>查看全部任务</span>'}<span class="worker-action-arrow" aria-hidden="true">›</span></button>` : ''}
      ${pendingSupervisorLink}
      ${zeroTaskActions}
      ${checkActions}
    </article>
    ${pending ? `<section class="hs-card worker-day-list" aria-labelledby="worker-home-task-list">
      <h3 id="worker-home-task-list">待排程任务清单（${ordered.length} 项）</h3>
      ${ordered.map((item) => `
        <button class="worker-day-row" type="button" data-worker-home-task="${escapeHtml(item.id)}">
          ${taskIcon}
          <span class="worker-day-label"><strong>${escapeHtml(item.title)}</strong></span>
          ${item.duration != null ? `<span class="worker-day-duration">${escapeHtml(minutes(item.duration))}</span>` : ''}
          <span class="worker-action-arrow" aria-hidden="true">›</span>
        </button>`).join('')}
    </section>` : ''}
    ${confirmed && ordered.length ? `<section class="hs-card worker-day-list" aria-label="全班次排期总览">
      <h3>全班次任务排期（已完成 ${completedCount} / ${ordered.length} 项）</h3>
      ${ordered.map((item, idx) => {
        const isCurrent = task && item.id === task.id;
        const isDone = item.executionStatus === 'COMPLETED';
        const rowBadge = isDone ? `✓ 已完成${item.completedAt ? ` ${item.completedAt}` : ''}`
          : isCurrent ? '当前首站' : `第 ${idx + 1} 项`;
        return `<button class="worker-day-row ${isCurrent ? 'is-current-row' : ''} ${isDone ? 'is-done-row' : ''}" type="button" data-worker-home-task="${escapeHtml(item.id)}">
          ${taskIcon}
          <span class="worker-day-label"><span>${escapeHtml(rowBadge)}</span><strong>${escapeHtml(item.title)}</strong></span>
          <time>${escapeHtml(item.start)}–${escapeHtml(item.end)}</time><span class="worker-action-arrow" aria-hidden="true">›</span>
        </button>`;
      }).join('')}
      ${nextRest ? `<div class="worker-day-row">
        <span class="worker-day-icon" aria-hidden="true"><svg viewBox="0 0 24 24" width="21" height="21" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="8"/><path d="M12 7v5l3 2"/></svg></span>
        <span class="worker-day-label"><span>休息地点</span><strong>${escapeHtml(safeName(nextRest.name || nextRest.location_name, '地点待确认'))}</strong></span>
        <time>${escapeHtml(utcLocalTime(nextRest.start_utc || nextRest.arrival_utc, '待定'))}</time>
      </div>` : ''}
    </section>` : (!pending && !stale ? `<section class="hs-card worker-day-list" aria-label="快捷入口">
      <h3>快捷操作</h3>
      <a class="worker-day-row worker-setting-link" href="/supervisor/?view=schedule">
        ${taskIcon}
        <span class="worker-day-label"><span>调度协同</span><strong>前往主管调度台创建与下发任务</strong></span>
        <span class="worker-action-arrow" aria-hidden="true">›</span>
      </a>
      <button class="worker-day-row" type="button" id="worker-home-open-map-row">
        ${taskIcon}
        <span class="worker-day-label"><span>自由导航</span><strong>进入路线地图选点规划</strong></span>
        <span class="worker-action-arrow" aria-hidden="true">›</span>
      </button>
    </section>` : '')}
    ${state.environment.available && state.environment.heatKey === 'very-high' ? '<article class="worker-alert" role="status">热暴露较高，出发前请查看路线。</article>' : ''}
  `;
  $('#worker-home-open-map')?.addEventListener('click', () => setPage('map'));
  $('#worker-home-open-map-row')?.addEventListener('click', () => setPage('map'));
  $('#worker-checkin-start')?.addEventListener('click', () => { if (task) void updateTaskExecutionStatus(task, 'IN_PROGRESS'); });
  $('#worker-checkin-done')?.addEventListener('click', () => { if (task) void updateTaskExecutionStatus(task, 'COMPLETED'); });
  $('#worker-checkin-reset')?.addEventListener('click', () => { if (task) void updateTaskExecutionStatus(task, 'PENDING'); });
  $('#worker-speak-task')?.addEventListener('click', () => { if (task) speakCurrentTask(task); });
  $('#worker-primary-cta')?.addEventListener('click', () => {
    if (task?.location.resolved) void openTaskRoute(task);
    else {
      if (task) setSelectedTask(task.id);
      setPage('tasks');
    }
  });
  target.querySelectorAll('[data-worker-home-task]').forEach((node) => {
    node.addEventListener('click', () => showTaskDetails(node.dataset.workerHomeTask));
  });
  bindWorkerFilterEvents(target);
}

async function quickLoadWorkerDemo({ goSupervisor = false, trigger = null } = {}) {
  if (trigger) trigger.disabled = true;
  try {
    await api(`${endpoints.loadTodayDemoTasks}?weather=replay&preset=midday_6`, { method: 'POST' }, 15000);
    if (goSupervisor) {
      window.location.href = '/supervisor/?view=schedule';
      return;
    }
    await loadTasks();
    await loadDailyPlan();
    await loadHeat();
    notify('已载入下沙 6 站高温巡检任务，前往调度台下发后可打卡执行');
  } catch (error) {
    notify(mapError(error, 'worker'));
  } finally {
    if (trigger?.isConnected) trigger.disabled = false;
  }
}

function showTaskDetails(id) {
  setSelectedTask(id);
  setPage('tasks');
  if (window.matchMedia('(max-width: 700px)').matches) {
    const detail = $('#worker-task-detail');
    detail?.scrollIntoView({ block: 'start' });
    detail?.focus({ preventScroll: true });
  }
}

function renderDataNotes(nowMs = Date.now()) {
  const target = $('#worker-data-notes');
  if (!target) return;
  const forecastRows = state.forecast?.forecast || [];
  const baseline = publicBaselineInfo(state.currentRaw, state.forecast);
  const currentFields = state.environment.fieldSourceSummary || '字段来源暂未确认';
  const currentSource = state.environment.source || '来源未提供';
  const currentTimes = `${freshnessLabel(state.environment.freshness, freshnessAgeSeconds(state.currentRaw?.retrieved_at_utc, nowMs))} · 观测 ${state.environment.observedAt || '未知'} · 取回 ${state.environment.retrievedAt || '未知'} · 有效 ${state.environment.validTime || '未知'}`;
  const forecastInfo = forecastIsUsable()
    ? `${sourceLabel(state.forecast?.source)} · ${freshnessLabel(state.forecast?.status, freshnessAgeSeconds(state.forecast?.retrieved_at_utc, nowMs))} · 取回 ${utcLocalTime(state.forecast?.retrieved_at_utc) || '未知'} · 覆盖 ${forecastRows[0]?.local_time || '未知'}–${forecastRows.at(-1)?.local_time || '未知'}`
    : '暂无可用未来预报；不以历史数据代替。';
  const hasScoredRoads = state.heatRows.some((row) => row?.rhes != null && Number.isFinite(Number(row.rhes)));
  const heatScope = hasScoredRoads ? '当前热暴露值为可评分道路均值，不代表当前位置。' : '当前热暴露值依据当前环境数据计算，不代表当前位置实测。';
  target.innerHTML = `
    <p><strong>当前环境</strong> · ${escapeHtml(currentFields)}；${escapeHtml(currentSource)}；${escapeHtml(currentTimes)}。</p>
    <p><strong>未来预报</strong> · ${escapeHtml(forecastInfo)}</p>
    <p><strong>热暴露</strong> · ${escapeHtml(heatScope)} RHES 是相对热暴露决策指标，不等同于医学或职业安全阈值。</p>
    ${baseline.enabled ? `<p>${escapeHtml(baseline.detail)} 运行配置：${escapeHtml(baseline.runtimeProfile)}。</p>` : ''}
  `;
}

function refreshFreshnessDisplay(nowMs = Date.now()) {
  updateHeader();
  renderDataNotes(nowMs);
  renderHome();
  if (state.page === 'tasks') renderTasks();
}

function renderTasks() {
  const list = $('#worker-task-list');
  const detail = $('#worker-task-detail');
  setText('#worker-tasks-title', '今日任务');
  setText('#worker-task-count', state.dailyPlanStatus === 'STALE' ? '需重新安排'
    : state.tasks.length ? `${state.tasks.length}项任务` : '暂无');
  if (!list) return;
  if (state.dailyPlanStatus === 'STALE') {
    list.innerHTML = '<div class="hs-empty">安排待更新</div>';
    if (detail) detail.hidden = true;
    return;
  }
  if (!state.tasks.length) {
    if (state.dailyPlanStatus !== 'UNAVAILABLE' && !explicitScenarioId) {
      list.innerHTML = `<div class="hs-empty worker-tasks-empty"><strong>当前暂无已下发任务</strong><a class="hs-button primary" style="margin-top:12px" href="/supervisor/?view=schedule">前往调度台创建任务</a></div>`;
    } else {
      list.innerHTML = `<div class="hs-empty">${state.dailyPlanStatus === 'UNAVAILABLE' ? '暂时无法获取安排' : '暂无任务'}</div>`;
    }
    if (detail) detail.hidden = true;
    return;
  }
  const confirmed = state.dailyPlanStatus === 'CONFIRMED';
  const selectedId = selectedTask()?.id;
  const statusNotice = state.dailyPlanStatus === 'UNAVAILABLE'
      ? '<div class="hs-notice worker-plan-notice">暂时无法获取安排</div>'
      : '';
  const nextTask = nextActionableTask();
  const visible = visibleWorkerTasks(state.tasks);
  list.innerHTML = `${statusNotice}${renderWorkerFilterBar()}${visible.map((task) => {
    const location = taskLocationSupport(task);
    const next = confirmed && task === nextTask;
    const isDone = confirmed && task.executionStatus === 'COMPLETED';
    const past = !isDone && taskIsPast(task);
    const workerTag = confirmed && state.workerCount > 1 && task.workerLabel ? `<em class="worker-crew-badge">${escapeHtml(task.workerLabel)}</em>` : '';
    const rightLabel = !confirmed ? (task.duration == null ? '' : minutes(task.duration))
      : isDone ? '✓ 已完成' : past ? '已过时段'
      : next ? '当前安排' : taskHasPlannedTime(task) ? `第 ${task.planOrder} 项` : '时间待定';
    return `
      <button type="button" class="worker-task-item ${confirmed ? '' : 'is-unconfirmed'} ${task.id === selectedId ? 'is-selected' : ''} ${next ? 'is-next-task' : ''} ${past || isDone ? 'is-past-task' : ''}" data-task-id="${escapeHtml(task.id)}" aria-pressed="${task.id === selectedId}">
        ${confirmed ? `<span class="worker-task-time">${escapeHtml(task.start)}</span>` : ''}
        <span><strong class="worker-task-title">${escapeHtml(task.title)}${workerTag}</strong>${location === task.title ? '' : `<span class="worker-task-location">${escapeHtml(location)}</span>`}</span>
        <span class="worker-task-order">${escapeHtml(rightLabel)}</span>
      </button>`;
  }).join('')}`;
  bindWorkerFilterEvents(list);
  $$('.worker-task-item').forEach((node) => node.addEventListener('click', () => showTaskDetails(node.dataset.taskId)));
  renderTaskDetail();
}

function renderTaskDetail() {
  const detail = $('#worker-task-detail');
  const task = selectedTask();
  if (!detail || !task) { if (detail) detail.hidden = true; return; }
  detail.hidden = false;
  const route = state.selectedRouteKey ? state.routeData[state.selectedRouteKey] : null;
  const routeText = route ? `${routeLabel(state.selectedRouteKey)} · ${minutes(route.travel_minutes)} · ${distance(route.distance_km)}` : '尚未选择路线';
  const confirmed = state.dailyPlanStatus === 'CONFIRMED';
  const isDone = confirmed && task.executionStatus === 'COMPLETED';
  const location = taskLocationSupport(task);
  detail.innerHTML = `
    <div class="hs-row-between"><h2>${escapeHtml(task.title)}</h2>${confirmed ? `<span class="hs-status ${isDone ? 'success' : ''}">${isDone ? '✓ 已完成' : `第 ${escapeHtml(integer(task.planOrder))} 项`}</span>` : ''}</div>
    ${location === task.title ? '' : `<p class="worker-task-address">${escapeHtml(location)}</p>`}
    <div class="worker-detail-grid">
      <div class="worker-detail-item"><span>作业时段</span><strong>${escapeHtml(confirmed ? `${task.start}–${task.end}` : '待安排')}</strong></div>
      <div class="worker-detail-item"><span>时长 / 到站 RHES</span><strong>${escapeHtml(minutes(task.duration))}${task.rhesAtArrival != null ? ` · RHES ${escapeHtml(number(task.rhesAtArrival, 1))}` : ''}</strong></div>
    </div>
    ${route ? `<p class="worker-task-address">${escapeHtml(routeText)}</p>` : ''}
    ${task.location.resolved ? '<button id="worker-detail-route" class="hs-button primary worker-home-cta" type="button">查看路线 <span aria-hidden="true">›</span></button>' : ''}
    ${confirmed ? `<div class="hs-actions" style="margin-top:10px">
      ${isDone
        ? `<button id="worker-detail-reset" class="hs-button" type="button" ${state.checkInBusy ? 'disabled' : ''}>撤销完成</button>`
        : `<button id="worker-detail-start" class="hs-button" type="button" ${state.checkInBusy || task.executionStatus === 'IN_PROGRESS' ? 'disabled' : ''}>${task.executionStatus === 'IN_PROGRESS' ? '正在巡检中' : '开始巡检'}</button>
           <button id="worker-detail-done" class="hs-button primary" type="button" ${state.checkInBusy ? 'disabled' : ''}>✓ 标记完成</button>`}
    </div>` : ''}
  `;
  $('#worker-detail-route')?.addEventListener('click', () => void openTaskRoute(task));
  $('#worker-detail-start')?.addEventListener('click', () => void updateTaskExecutionStatus(task, 'IN_PROGRESS'));
  $('#worker-detail-done')?.addEventListener('click', () => void updateTaskExecutionStatus(task, 'COMPLETED'));
  $('#worker-detail-reset')?.addEventListener('click', () => void updateTaskExecutionStatus(task, 'PENDING'));
}

function renderReminders() {
  const target = $('#worker-reminder-list');
  if (!target) return;
  const items = reminderItems();
  const dot = $('#worker-reminder-dot');
  if (dot) dot.hidden = items.length === 0;
  if (!items.length) {
    target.innerHTML = `<div class="hs-empty">${escapeHtml(mapEmpty('reminders'))}</div>`;
    return;
  }
  target.innerHTML = `<div class="hs-list">${items.map((item) => `
    <div class="hs-list-item"><div class="hs-row"><span class="hs-status ${item.tone}">${escapeHtml(item.title)}</span></div><div>${escapeHtml(item.text)}</div></div>
  `).join('')}</div>`;
}

function renderMap() {
  saveRouteDraft();
  const task = state.dailyPlanStatus === 'STALE' ? null : selectedTask();
  const hasRoutes = state.dailyPlanStatus !== 'STALE' && state.routeOptions.length > 0;
  $('.worker-route-sheet')?.classList.toggle('is-route-result', hasRoutes);
  show('#worker-edit-route', hasRoutes);
  const mapTaskLabel = task ? task.title
    : state.dailyPlanStatus === 'STALE' ? '任务安排待更新'
      : state.dailyPlanStatus === 'UNAVAILABLE' ? '今日安排暂不可用'
        : '今日安排尚未确认';
  setText('#worker-map-task-name', mapTaskLabel);
  setText('#worker-map-task-peek', task?.title || mapTaskLabel);
  const destinationPoint = state.destination || task?.location;
  const originText = state.origin?.resolved ? taskLocationSupport({ location: state.origin }) : '';
  const destText = destinationPoint?.resolved ? taskLocationSupport({ location: destinationPoint }) : '';
  setText('#worker-origin-peek', state.pickMode === 'origin' ? '正在地图选点' : (originText || '未设置'));
  setText('#worker-destination-peek', state.pickMode === 'destination' ? '正在地图选点' : (destText || '未选择'));
  const origin = $('#worker-origin-name');
  const destination = $('#worker-destination-name');
  if (origin) origin.value = originText || '请选择起点';
  if (destination) destination.value = destText || '请选择任务';
  const hint = state.pickMode === 'origin' ? '点地图设置起点。'
    : state.pickMode === 'destination' ? '点地图设置终点。' : '';
  setText('#worker-pick-hint', hint);
  const policy = weatherPolicy(state.currentRaw, state.environment.heatValue);
  const replayDeparture = state.taskPayload?.replay?.departure_utc;
  show('#worker-map-time-controls', !replayDeparture);
  show('#worker-map-replay-time', Boolean(replayDeparture) && !hasRoutes);
  setText('#worker-map-replay-time', replayDeparture ? `出发时间 ${utcLocalTime(replayDeparture)}` : '');
  const weatherWarning = replayDeparture ? '' : policy.explanation?.includes('需要人工确认') ? '天气需人工确认'
    : policy.explanation?.includes('暂不可用') ? '天气暂不可用，请确认路线' : '';
  setText('#worker-weather-policy', weatherWarning);
  setText('#worker-route-status', state.routeStatus);
  const calculate = $('#worker-calculate-route');
  if (calculate) {
    calculate.disabled = state.routeLoading;
    calculate.textContent = state.routeLoading ? '正在规划路线…' : state.routeOptions.length ? '重新规划路线' : '规划路线';
    calculate.setAttribute('aria-busy', String(state.routeLoading));
  }
  const speakRouteBtn = $('#worker-speak-route');
  if (speakRouteBtn) speakRouteBtn.hidden = !state.routeOptions.length || state.routeLoading;
  renderRouteOptions();
  renderRouteThermalProfile();
  renderAlongPlaces();
  if (state.map) {
    const compactLabels = window.matchMedia('(max-width: 1100px)').matches;
    const visibleTasks = state.dailyPlanStatus === 'STALE' ? [] : state.tasks;
    const points = visibleTasks.filter((item) => item.location.resolved).map((item) => ({
      point: item.location,
      color: item.executionStatus === 'COMPLETED' ? '#0f766e' : item.id === state.selectedTaskId ? '#176b8f' : '#8fa6b3',
      radius: item.id === state.selectedTaskId ? 9 : 6.5,
      badge: item.planOrder ? (item.executionStatus === 'COMPLETED' ? `✓${item.planOrder}` : String(item.planOrder)) : '',
      label: item.title,
      description: taskLocationSupport(item),
      kind: 'task',
      showLabel: !compactLabels || item.id === state.selectedTaskId,
    }));
    const samePoint = (a, b) => a && b && Math.abs(Number(a.longitude) - Number(b.longitude)) < 0.00001
      && Math.abs(Number(a.latitude) - Number(b.latitude)) < 0.00001;
    if (state.origin?.resolved) points.push({
      point: state.origin, color: '#2e7658', radius: 8, badge: '起',
      label: originText || '起点', description: '路线起点', kind: 'origin', showLabel: true,
    });
    if (state.destination?.resolved && !samePoint(state.destination, selectedTask()?.location)) points.push({
      point: state.destination, color: '#b34444', radius: 8, badge: '终',
      label: destText || '终点', description: '路线终点', kind: 'destination', showLabel: true,
    });
    state.shadeHighlights.slice(0, 3).forEach((shade) => points.push({
      point: shade, color: '#0f766e', radius: 7, badge: '荫',
      label: shade.name,
      description: `公开遥感树冠覆盖率约 ${number(shade.tree_cover_pct, 0)}% · 低热绕行走廊`,
      kind: 'along',
      showLabel: !compactLabels,
    }));
    state.alongPlaces.slice(0, 4).forEach((place) => points.push({
      point: place, color: '#c4874d', radius: 6, badge: '驿', label: place.name,
      description: '公开参考驿站 · 是否开放及适合停留请现场确认。', kind: 'along', showLabel: !compactLabels,
    }));
    setMapPoints(state.map, points);
    setMapRoutes(state.map, state.routeOptions.map((option) => ({ key: option.key, route: option.raw, color: option.key === state.selectedRouteKey ? '#176b8f' : '#8fa6b3' })), state.selectedRouteKey);
  }
}

function renderRouteThermalProfile() {
  const host = $('#worker-route-profile');
  if (!host) return;
  const selKey = state.selectedRouteKey || state.recommendedRouteKey || 'low_heat';
  const selRoute = state.routeData?.[selKey];
  const fastRoute = state.routeData?.fastest;
  const selProf = Array.isArray(selRoute?.thermal_profile) ? selRoute.thermal_profile : [];
  const fastProf = Array.isArray(fastRoute?.thermal_profile) ? fastRoute.thermal_profile : [];
  if (selProf.length < 2) {
    host.hidden = true;
    host.replaceChildren();
    return;
  }
  const maxKm = Math.max(
    Number(selProf.at(-1)?.km) || 0.1,
    Number(fastProf.at(-1)?.km) || 0.1,
  );
  const W = 340;
  const H = 108;
  const padL = 26;
  const padR = 8;
  const padT = 12;
  const padB = 18;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const toPath = (pts) => pts.map((p, idx) => {
    const x = (padL + (Math.min(maxKm, Number(p.km) || 0) / maxKm) * plotW).toFixed(1);
    const y = (padT + (1 - Math.max(0, Math.min(100, Number(p.rhes) || 0)) / 100) * plotH).toFixed(1);
    return `${idx === 0 ? 'M' : 'L'}${x},${y}`;
  }).join(' ');
  const selPath = toPath(selProf);
  const selEndX = (padL + (Math.min(maxKm, Number(selProf.at(-1)?.km) || 0) / maxKm) * plotW).toFixed(1);
  const selArea = `${selPath} L${selEndX},${padT + plotH} L${padL},${padT + plotH} Z`;
  const fastPath = selKey !== 'fastest' && fastProf.length >= 2 ? toPath(fastProf) : '';
  const peakFast = fastRoute?.max_rhes != null ? number(fastRoute.max_rhes, 1) : '—';
  const peakSel = selRoute?.max_rhes != null ? number(selRoute.max_rhes, 1) : '—';
  host.hidden = false;
  host.innerHTML = `
    <div class="hs-row-between worker-profile-head">
      <strong>沿程逐段热暴露剖面</strong>
      <span class="hs-small hs-muted">峰值 RHES：${selKey !== 'fastest' ? `最快 ${escapeHtml(peakFast)} → ` : ''}当前 <b>${escapeHtml(peakSel)}</b></span>
    </div>
    <svg viewBox="0 0 ${W} ${H}" class="worker-profile-svg" role="img" aria-label="沿程距离与逐段RHES对比曲线">
      <defs><linearGradient id="workerProfFill" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#0f766e" stop-opacity="0.28"/><stop offset="100%" stop-color="#0f766e" stop-opacity="0.03"/></linearGradient></defs>
      <line x1="${padL}" y1="${padT + plotH * 0.25}" x2="${W - padR}" y2="${padT + plotH * 0.25}" stroke="#e2e8f0" stroke-dasharray="3 3"/>
      <text x="2" y="${padT + plotH * 0.25 + 3}" font-size="9" fill="#64748b">75</text>
      <line x1="${padL}" y1="${padT + plotH * 0.55}" x2="${W - padR}" y2="${padT + plotH * 0.55}" stroke="#e2e8f0" stroke-dasharray="3 3"/>
      <text x="2" y="${padT + plotH * 0.55 + 3}" font-size="9" fill="#64748b">45</text>
      <path d="${selArea}" fill="url(#workerProfFill)"/>
      ${fastPath ? `<path d="${fastPath}" fill="none" stroke="#d97706" stroke-width="1.6" stroke-dasharray="4 3"/>` : ''}
      <path d="${selPath}" fill="none" stroke="#0f766e" stroke-width="2.2" stroke-linecap="round"/>
      <text x="${padL}" y="${H - 4}" font-size="9" fill="#64748b">0 km</text>
      <text x="${W - padR}" y="${H - 4}" text-anchor="end" font-size="9" fill="#64748b">${escapeHtml(number(maxKm, 2))} km</text>
    </svg>
    ${fastPath ? '<div class="worker-profile-legend"><span><i style="background:#0f766e"></i>当前路线</span><span><i style="border-top:2px dashed #d97706;background:none;height:0"></i>最快基准</span></div>' : ''}
  `;
}

function renderRouteOptions() {
  const target = $('#worker-route-options');
  if (!target) return;
  if (!state.routeOptions.length) { target.replaceChildren(); return; }
  const fastestRaw = state.routeData?.fastest || state.routeOptions[0]?.raw;
  const baseExpo = finiteNumber(fastestRaw?.exposure_rhes_minutes);
  const baseTime = finiteNumber(fastestRaw?.travel_minutes ?? fastestRaw?.duration_minutes);
  target.innerHTML = state.routeOptions.map((option) => {
    const metric = routeMetric(option.raw);
    const expo = finiteNumber(option.raw?.exposure_rhes_minutes);
    const badge = option.recommended ? '<span class="worker-route-badge">建议</span>' : '';
    let savingBadge = '';
    let detailLabel = metric.mean != null && Number.isFinite(Number(metric.mean))
      ? `均值 RHES ${number(metric.mean, 1)}`
      : `热暴露${heatLevel(metric.mean).label}`;
    if (option.key === 'fastest') {
      detailLabel = `最快基准 · ${detailLabel}`;
    } else if (baseExpo && expo != null && baseExpo > 0) {
      const reductionPct = (1 - expo / baseExpo) * 100;
      const extraMin = baseTime != null && Number.isFinite(Number(metric.time)) ? Number(metric.time) - baseTime : 0;
      if (reductionPct >= 0.4) {
        savingBadge = `<span class="worker-route-saving">累计暴露 −${number(reductionPct, 1)}%</span>`;
        detailLabel = `${extraMin >= 0.5 ? `+${minutes(extraMin)} · ` : '用时持平 · '}${detailLabel}`;
      } else if (Math.abs(reductionPct) < 0.4 && Math.abs(extraMin) < 0.4) {
        detailLabel = `与最快路线重合 · ${detailLabel}`;
      }
    }
    return `
      <button type="button" class="worker-route-option ${option.key === state.selectedRouteKey ? 'is-selected' : ''}" data-route-key="${escapeHtml(option.key)}" aria-pressed="${option.key === state.selectedRouteKey}">
        <span><span class="worker-route-option-title">${escapeHtml(option.label)} ${badge}${savingBadge}</span><span class="worker-route-metrics"><span>${escapeHtml(minutes(metric.time))}</span><span>${escapeHtml(distance(metric.distance))}</span><span>${escapeHtml(detailLabel)}</span></span></span><span class="worker-route-arrow">›</span>
      </button>`;
  }).join('');
  $$('.worker-route-option').forEach((node) => node.addEventListener('click', () => {
    state.selectedRouteKey = node.dataset.routeKey;
    renderRouteOptions();
    renderTaskDetail();
    renderMap();
  }));
  const note = $('#worker-route-note');
  if (note) {
    const close = routeResultsClose(state.routeOptions.map((item) => item.raw));
    note.hidden = !close;
    if (close) note.textContent = '该起终点间最短路径已具备较低热暴露，三条策略收敛为同一路线。';
  }
}

function renderAlongPlaces() {
  const target = $('#worker-along-places');
  if (!target) return;
  if (!state.shadeHighlights.length && !state.alongPlaces.length) { target.hidden = true; target.replaceChildren(); return; }
  target.hidden = false;
  const shadeHtml = state.shadeHighlights.slice(0, 3).map((s) => `
    <div class="worker-along-place"><strong style="color:#0f766e">荫 · ${escapeHtml(s.name)}</strong><span class="hs-small hs-muted" style="margin-left:6px">树冠率 ${escapeHtml(number(s.tree_cover_pct, 0))}%</span></div>
  `).join('');
  const stationHtml = state.alongPlaces.slice(0, 3).map((place) => `
    <div class="worker-along-place">驿 · ${escapeHtml(safeName(place.name, '未命名地点'))}</div>
  `).join('');
  target.innerHTML = `<h2>沿途林荫走廊与参考驿站</h2><p class="hs-muted">树冠覆盖源自公开遥感，驿站开放情况请现场核实。</p>${shadeHtml}${stationHtml}`;
}

function renderAll() {
  renderCitywideStatusLegend();
  const demoActive = Boolean(scenarioId) && (state.taskPayload?.task_source === 'TODAY_DEMO'
    || (explicitScenarioId && state.taskPayload?.scenario_id === explicitScenarioId));
  show('#worker-demo-exit', false);
  setText('#worker-home-title', '今日作业');
  setText('#worker-replay-date', '');
  show('#worker-replay-date', false);
  updateHeader();
  renderHome();
  renderTasks();
  renderReminders();
  renderDataNotes();
  if (state.page === 'map') renderMap();
}

async function openTaskRoute(task = selectedTask()) {
  if (!task) {
    notify('当前没有可查看路线的任务。');
    return;
  }
  if (!task.location?.resolved) {
    notify('任务地点尚未确认，暂时无法查看路线。');
    return;
  }

  setSelectedTask(task.id);
  state.origin = defaultLegOriginFor(task);
  state.destination = { ...task.location };
  setPage('map');
  if (window.matchMedia('(max-width: 480px)').matches) setMapSheetSnap('half');
  try {
    await ensureMapInitialized();
    if (state.map) {
      const points = state.origin?.resolved ? [state.origin, task.location] : [task.location];
      fitMapToPoints(state.map, points);
      renderMap();
    }
    if (!state.origin?.resolved) setMapNotice('请定位或选择起点。');
    else if (!state.routeOptions.length && !state.routeLoading) await calculateRoutes();
  } catch {
    notify('地图暂时无法打开，请稍后重试。');
  }
}

function routeDeparture() {
  if (state.taskPayload?.replay?.departure_utc) return state.taskPayload.replay.departure_utc;
  const selection = state.map?.__hsCityTemporal;
  if (selection?.mode === 'FORECAST') {
    const stamp = Date.parse(selection.validTime || '');
    if (!Number.isFinite(stamp) || stamp <= Date.now()) throw new Error('所选预报时刻已过去，请重新选择未来时段。');
    return new Date(stamp).toISOString();
  }
  // An observation can precede the current model interval; it is not a departure.
  return new Date().toISOString();
}

function invalidateRoutes() {
  state.routeRequest += 1;
  state.routeLoading = false;
  state.routeStatus = '';
  state.routeOptions = [];
  state.routeData = {};
  state.selectedRouteKey = null;
  state.recommendedRouteKey = null;
  state.alongPlaces = [];
  state.shadeHighlights = [];
  show('#worker-route-profile', false);
  show('#worker-route-note', false);
  show('#worker-route-details', false);
  const details = $('#worker-route-details');
  if (details) details.open = false;
  const calculate = $('#worker-calculate-route');
  if (calculate) calculate.disabled = false;
}

async function calculateRoutes() {
  if (state.routeLoading) return;
  const origin = state.origin;
  const destination = state.destination || selectedTask()?.location;
  if (!origin?.resolved || !destination?.resolved) {
    setMapNotice('当前无法计算路线，请先确认起点和终点。');
    return;
  }
  invalidateRoutes();
  const request = state.routeRequest;
  state.routeLoading = true;
  state.routeStatus = '正在规划路线…';
  clearMapNotice();
  renderMap();
  let successful;
  try {
    const replay = state.taskPayload?.replay;
    successful = await postJson(endpoints.routeOptions, {
      origin: [origin.longitude, origin.latitude],
      dest: [destination.longitude, destination.latitude],
      departure_utc: routeDeparture(),
      ...(replay ? {} : { mode: state.map?.__hsCityTemporal?.mode || 'CURRENT' }),
    }, 180000);
    if (!['fastest', 'balanced', 'low_heat'].every((key) => successful[key]?.found === true)) throw new Error('incomplete routes');
  } catch (error) {
    if (request !== state.routeRequest) return;
    const message = mapError(error, 'route');
    invalidateRoutes();
    renderMap();
    setMapNotice(message);
    return;
  }
  if (request !== state.routeRequest) return;
  state.routeData = successful;
  state.shadeHighlights = Array.isArray(successful.shade_highlights) ? successful.shade_highlights : [];
  state.recommendedRouteKey = recommendedRouteKey();
  state.routeOptions = workerRouteVM(successful, state.recommendedRouteKey);
  state.selectedRouteKey = state.routeOptions.some((item) => item.key === state.recommendedRouteKey)
    ? state.recommendedRouteKey : state.routeOptions[0]?.key || null;
  $('.worker-route-sheet')?.classList.remove('is-editing');
  if ($('.worker-route-sheet')) $('.worker-route-sheet').scrollTop = 0;
  state.errors.route = null;
  clearMapNotice();
  const snapOrigin = Number(successful.fastest.snap_distance_origin_m);
  const snapDestination = Number(successful.fastest.snap_distance_dest_m);
  const snapDetails = [
    Number.isFinite(snapOrigin) ? `起点约 ${snapOrigin.toFixed(1)} 米` : null,
    Number.isFinite(snapDestination) ? `终点约 ${snapDestination.toFixed(1)} 米` : null,
  ].filter(Boolean);
  setText('#worker-route-snap', snapDetails.join(' · '));
  show('#worker-route-details', snapDetails.length > 0);
  state.routeLoading = false;
  const departureLabel = utcLocalTime(successful.departure_utc);
  const routeTimeLabel = '出发';
  state.routeStatus = departureLabel ? `${routeTimeLabel} ${departureLabel}` : '路线已生成';
  renderMap();
  renderTaskDetail();
  renderHome();
  if (state.prefs.voice) speakSelectedRoute();
  if (window.matchMedia('(max-width: 480px)').matches) setMapSheetSnap('half');
  void loadAlongPlaces(request);
}

async function loadAlongPlaces(request) {
  try {
    const corridor = await api(endpoints.corridor, {}, 30000);
    if (request !== state.routeRequest) return;
    const places = corridor?.station_candidates || corridor?.places || [];
    state.alongPlaces = places.filter((place) => Number.isFinite(Number(place.longitude ?? place.lon)) && Number.isFinite(Number(place.latitude ?? place.lat))).map((place) => ({
      name: place.name || place.station_name,
      longitude: Number(place.longitude ?? place.lon),
      latitude: Number(place.latitude ?? place.lat),
    }));
  } catch {
    if (request !== state.routeRequest) return;
    state.alongPlaces = [];
  }
  if (state.page === 'map') renderMap();
}

function setMapNotice(message) {
  state.routeStatus = message;
  const node = $('#worker-map-notice');
  if (!node) return;
  if (mapNoticeTimer) window.clearTimeout(mapNoticeTimer);
  node.textContent = message;
  node.hidden = false;
  setText('#worker-route-status', message);
  if (window.matchMedia('(max-width: 480px)').matches) {
    if ($('.worker-map-legend')?.dataset.expanded === 'true') setLegendExpanded(false);
    setLayerMenuOpen(false);
    if ($('.worker-route-sheet')?.dataset.sheetSnap === 'full') setMapSheetSnap('half');
    const results = $('#worker-place-results');
    if (results?.childElementCount) {
      node.hidden = true;
      return;
    }
    const hasBasemapNotice = !$('#worker-basemap-notice')?.hidden;
    node.style.setProperty('--worker-toast-offset', hasBasemapNotice ? '142px' : '96px');
    mapNoticeTimer = window.setTimeout(() => {
      node.hidden = true;
      mapNoticeTimer = null;
    }, 4000);
  }
}

function clearMapNotice() {
  if (mapNoticeTimer) window.clearTimeout(mapNoticeTimer);
  mapNoticeTimer = null;
  show('#worker-map-notice', false);
}

async function locate() {
  if (!navigator.geolocation) {
    setMapNotice('当前无法获取位置，可搜索地点或地图选点。');
    return;
  }
  navigator.geolocation.getCurrentPosition((position) => {
    state.originRevision += 1;
    invalidateRoutes();
    state.origin = { longitude: position.coords.longitude, latitude: position.coords.latitude, name: '当前位置', resolved: true };
    state.pickMode = null;
    setMapNotice('已使用当前位置作为起点。');
    renderMap();
  }, (error) => {
    const reasons = { 1: '权限被拒绝', 2: '位置不可用', 3: '定位超时' };
    const reason = reasons[error?.code];
    setMapNotice(reason
      ? `当前无法获取位置（${reason}），可搜索地点或地图选点。`
      : '当前无法获取位置，可搜索地点或地图选点。');
  }, { enableHighAccuracy: false, timeout: 8000, maximumAge: 60000 });
}

function handleMapPick(point) {
  const mode = state.pickMode;
  if (mode) invalidateRoutes();
  if (mode === 'origin') {
    state.originRevision += 1;
    state.origin = { ...point, name: '正在识别道路…', resolved: true };
  } else if (mode === 'destination') {
    state.destinationRevision += 1;
    state.destination = { ...point, name: '正在识别道路…', resolved: true };
  } else return false;
  state.pickMode = null;
  clearMapNotice();
  renderMap();
  if (window.matchMedia('(max-width: 480px)').matches) setMapSheetSnap('half');
  setMapNotice('正在吸附最近具名道路…');
  saveRouteDraft();
  void api(`${endpoints.placesReverse}?lon=${encodeURIComponent(point.longitude)}&lat=${encodeURIComponent(point.latitude)}`, {}, 6000)
    .then((rev) => {
      if (!rev?.available) return;
      const roadLabel = safeName(rev.label, mode === 'origin' ? '地图选定起点' : '地图选定终点');
      const snapped = {
        longitude: Number.isFinite(Number(rev.longitude)) ? Number(rev.longitude) : point.longitude,
        latitude: Number.isFinite(Number(rev.latitude)) ? Number(rev.latitude) : point.latitude,
        name: roadLabel,
        resolved: true,
      };
      if (mode === 'origin') state.origin = snapped;
      else state.destination = snapped;
      renderMap();
      setMapNotice(`已确认位置：${roadLabel}`);
      saveRouteDraft();
    })
    .catch(() => {
      if (mode === 'origin') state.origin = { ...point, name: '地图选定起点', resolved: true };
      else state.destination = { ...point, name: '地图选定终点', resolved: true };
      renderMap();
      setMapNotice('位置已确认。');
      saveRouteDraft();
    });
  return true;
}

function updateBasemapStatus({ available }) {
  show('#worker-basemap-notice', !available);
}

function updateRhesStatusLegacy({ available, citywide = false, statusFeatureCount = 0,
  featureCount = 0, validTime = null }) {
  if (citywide) {
    show('#worker-rhes-notice', false);
    setText('#worker-map-layer-state', '');
    return;
  }
  show('#worker-rhes-notice', !available);
}

function updateRhesStatus({ available, citywide = false, statusFeatureCount = 0,
  featureCount = 0, validTime = null, validatedCount = 0,
  experimentalCount = 0, unscoredCompleteInputCount = 0,
  missingCount = 0, calculationFailedCount = 0 }) {
  if (citywide) {
    const baseline = publicBaselineInfo(state.currentRaw, state.forecast);
    setText('#worker-rhes-notice', '当前视野暂无评分');
    show('#worker-rhes-notice', !baseline.enabled && !available);
    setText('#worker-map-layer-state', '');
    return;
  }
  show('#worker-rhes-notice', !available);
}

function renderCitywideStatusLegend() {
  const legend = document.querySelector('.worker-map-legend');
  if (!legend) return;
  legend.setAttribute('aria-label', '热暴露程度与数据状态图例');
  const baseline = publicBaselineInfo(state.currentRaw, state.forecast);
  const solid = legend.querySelector('[data-legend-solid]');
  const label = baseline.enabled ? '样本区天气估算'
    : state.currentRaw || state.forecast ? '已验证范围' : '评分范围待确认';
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
  if (heading) heading.textContent = '热暴露';
}

function syncHeatToggle() {
  const button = $('#worker-layer-toggle');
  const mobileButton = $('#worker-layer-mobile-toggle');
  const citywide = Boolean(state.map?.__hsCitywide);
  const label = `热暴露 ${state.mapLayerOn ? '开' : '关'}`;
  [button, mobileButton].forEach((node) => {
    if (!node) return;
    node.setAttribute('aria-pressed', String(state.mapLayerOn));
    node.textContent = label;
  });
  if (!citywide) setText('#worker-map-layer-state', `道路热暴露${state.mapLayerOn ? '已开启' : '已关闭'}`);
  setHeatLayerVisibility(state.map, state.mapLayerOn);
  if (citywide && state.map?.getLayer('citywide-status')) {
    state.map.setLayoutProperty('citywide-status', 'visibility', state.mapLayerOn ? 'visible' : 'none');
  }
}

async function initMap() {
  state.map = await createHeatMap({
    container: $('#worker-map'), onMapClick: handleMapPick,
    onBasemapStatus: updateBasemapStatus, onRhesStatus: updateRhesStatus, citywide: true,
  });
  if (!state.map) return;
  citywideTemporalControls = bindCitywideTemporalControls(state.map, {
    modeSelect: $('#worker-map-time-mode'),
    timeSelect: $('#worker-map-forecast-time'),
    statusNode: $('#worker-map-time-status'),
    forecast: state.forecast,
    onSelectionChange() {
      invalidateRoutes();
      renderMap();
      setMapNotice('出发时段已调整，请重新规划路线。');
    },
  });
  await state.map.__hsReady;
  renderCitywideStatusLegend();
  setHeatField(state.map, state.heatRows);
  syncHeatToggle();
  renderMap();
  fitMapToPoints(state.map, state.tasks.map((task) => task.location).filter((point) => point.resolved));
}

async function loadCurrent(forceRefresh = false) {
  try {
    const refresh = forceRefresh ? '?refresh=true' : '';
    state.currentRaw = await api(`${endpoints.current}${refresh}`, {}, 30000);
    state.environment = workerEnvironmentVM(state.currentRaw);
    state.errors.current = null;
  } catch (error) {
    state.currentRaw = null;
    state.environment = workerEnvironmentVM(null);
    state.errors.current = mapError(error, 'current');
  }
  renderAll();
}

async function loadHeat() {
  try {
    const replayUtc = state.taskPayload?.replay?.departure_utc;
    if (replayUtc) {
      const [envData, heatData] = await Promise.all([
        api(`${endpoints.current}?ts=${encodeURIComponent(replayUtc)}&environment_mode=historical`, {}, 30000).catch(() => null),
        api(`${endpoints.heatmap}?ts=${encodeURIComponent(replayUtc)}&environment_mode=historical`, {}, 30000),
      ]);
      state.replayRaw = envData;
      state.heatRows = heatData?.roads || heatData?.data || [];
      state.errors.heat = null;
      const values = state.heatRows.map((row) => finiteNumber(row?.rhes)).filter((value) => value !== null);
      const mean = values.length ? values.reduce((sum, value) => sum + value, 0) / values.length : null;
      state.replayEnvironment = workerEnvironmentVM(envData || heatData?.environment, mean);
      if (state.map) setHeatField(state.map, state.heatRows);
      renderAll();
      return;
    }
    state.replayRaw = null;
    state.replayEnvironment = workerEnvironmentVM(null);
    const timestamp = new Date().toISOString();
    const data = await api(`${endpoints.heatmap}?ts=${encodeURIComponent(timestamp)}`, {}, 30000);
    if (/HISTORICAL|REPLAY|ERA5/i.test([data?.data_class, data?.source_class, data?.mode, data?.source].filter(Boolean).join(' '))) throw new Error('current roads unavailable');
    state.heatRows = data?.roads || data?.data || [];
    state.errors.heat = null;
    const values = state.heatRows.map((row) => finiteNumber(row?.rhes)).filter((value) => value !== null);
    const mean = values.length ? values.reduce((sum, value) => sum + value, 0) / values.length : null;
    state.environment = workerEnvironmentVM(state.currentRaw, mean);
    if (state.map) setHeatField(state.map, state.heatRows);
    renderAll();
  } catch (error) {
    state.errors.heat = mapError(error, 'rhes');
    state.heatRows = [];
    if (state.map) setHeatField(state.map, []);
    updateRhesStatus({ available: false });
    renderAll();
  }
}

async function loadForecast(forceRefresh = false) {
  try {
    state.forecast = await api(`${endpoints.forecast}${forceRefresh ? '?refresh=true' : ''}`, {}, 30000);
    state.errors.forecast = state.forecast?.available ? null : mapEmpty('forecast');
  } catch (error) {
    state.forecast = null;
    state.errors.forecast = mapError(error, 'forecast');
  }
  citywideTemporalControls?.updateForecast(state.forecast);
  renderAll();
}

function taskPayloadKey(payload) {
  // The no-task response has a changing server clock; it is not a task change.
  return JSON.stringify([payload?.scenario_id, payload?.date, payload?.task_source,
    payload?.tasks, payload?.plan, payload?.replay, payload?.depot_lonlat]);
}

function destinationFollowsTask() {
  const point = selectedTask()?.location;
  return !state.destination || (point?.resolved && state.destination.resolved
    && point.longitude === state.destination.longitude && point.latitude === state.destination.latitude);
}

async function loadTasks({ background = false } = {}) {
  const requestVersion = ++tasksRequestVersion;
  const selectionRevision = state.selectionRevision;
  const originRevision = state.originRevision;
  const destinationRevision = state.destinationRevision;
  const followsTask = destinationFollowsTask();
  try {
    const payload = explicitScenarioId
      ? await api(endpoints.demoScenario(explicitScenarioId), {}, 30000)
      : await api(endpoints.todayTasks, {}, 30000);
    if (requestVersion !== tasksRequestVersion) return;
    if (background && taskPayloadKey(payload) === taskPayloadKey(state.taskPayload)) return;
    const previousScenario = state.taskPayload?.scenario_id;
    const previousReplayUtc = state.taskPayload?.replay?.departure_utc || null;
    state.taskPayload = payload;
    if (background && (payload?.replay?.departure_utc || null) !== previousReplayUtc) {
      void loadHeat();
    }
    if (background) {
      state.dailyPlan = null;
      state.dailyPlanStatus = 'UNSCHEDULED';
      state.plan = null;
      lastDailyPlanKey = null;
      invalidateRoutes();
    }
    if (!explicitScenarioId) setActiveScenario(state.taskPayload?.scenario_id || null);
    state.tasksRaw = state.taskPayload?.tasks || [];
    state.tasks = state.tasksRaw.map(workerTaskVM);
    state.selectedTaskId = state.selectionRevision === selectionRevision && selectionRevision === 0
      ? state.tasks[0]?.id || null
      : state.tasks.some((task) => task.id === state.selectedTaskId)
        ? state.selectedTaskId : state.tasks[0]?.id || null;
    if (previousScenario !== payload?.scenario_id) {
      if (state.origin?.replayDepot) state.origin = null;
      if (state.destination?.replayDepot) state.destination = null;
    }
    // The published meeting point is a default only for this historical replay.
    const [longitude, latitude] = payload?.depot_lonlat || [];
    if (payload?.replay && !state.origin && state.originRevision === originRevision
        && Number.isFinite(longitude) && Number.isFinite(latitude)) {
      state.origin = { longitude, latitude, name: '集结点', resolved: true, replayDepot: true };
    }
    if ((!background || followsTask) && state.destinationRevision === destinationRevision) {
      state.destination = selectedTask()?.location || null;
    }
    state.errors.tasks = null;
  } catch (error) {
    if (requestVersion !== tasksRequestVersion) return;
    state.errors.tasks = mapError(error, 'tasks');
  }
  renderAll();
  if (state.map) {
    setMapPoints(state.map, state.tasks.map((task) => ({ point: task.location, label: task.title })));
    if (!background) fitMapToPoints(state.map, state.tasks.map((task) => task.location).filter((point) => point.resolved));
  }
}

function shanghaiToday() {
  return new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai' }).format(new Date());
}

async function refreshLiveData(event) {
  const button = event?.currentTarget;
  if (button) button.disabled = true;
  try {
    state.referenceUtc = new Date().toISOString();
    await loadCurrent(true);
    await loadForecast(false);
    await loadHeat();
    if (state.map?.__hsCitywide) await refreshCitywideViewport(state.map);
    await loadDailyPlan();
    notify(state.errors.current ? '天气刷新失败' : '天气已更新');
  } finally {
    if (button?.isConnected) button.disabled = false;
  }
}

async function handleDateRollover() {
  const previousScenario = scenarioId;
  if (state.taskPayload?.task_source !== 'TODAY_DEMO'
      || state.taskPayload?.plan?.provenance?.task_source !== 'TODAY_DEMO'
      || state.taskPayload?.date === shanghaiToday()) return;
  try { await api(`${endpoints.dailyPlan}?scenario_id=${encodeURIComponent(previousScenario)}`, {}, 10000); } catch { /* stale state remains server-side */ }
  setActiveScenario(null);
  state.dailyPlan = null;
  state.dailyPlanStatus = 'UNSCHEDULED';
  state.tasks = [];
  state.tasksRaw = [];
  state.selectedTaskId = null;
  state.plan = null;
  state.referenceUtc = new Date().toISOString();
  await Promise.allSettled([loadTasks(), loadCurrent(), loadForecast()]);
  await loadDailyPlan();
  await Promise.allSettled([loadHeat(), loadTodayPlan()]);
  renderAll();
}

async function loadDailyPlan() {
  return updateDailyPlan({ refreshMap: true });
}

async function updateDailyPlan({ refreshMap = true } = {}) {
  const requestedUrl = dailyPlanUrl;
  const requestVersion = ++dailyPlanRequestVersion;
  const selectionRevision = state.selectionRevision;
  const destinationRevision = state.destinationRevision;
  const followsTask = destinationFollowsTask();
  try {
    const response = await api(dailyPlanUrl, {}, 15000);
    if (requestedUrl !== dailyPlanUrl || requestVersion !== dailyPlanRequestVersion) return;
    const responseKey = JSON.stringify([requestedUrl, response]);
    if (!refreshMap && lastDailyPlanKey === responseKey && !state.errors.dailyPlan) return;
    lastDailyPlanKey = responseKey;
    state.dailyPlanStatus = response?.status || 'UNAVAILABLE';
    state.dailyPlan = response?.status === 'CONFIRMED' ? response.plan : null;
    if (response?.status === 'STALE') {
      if (followsTask) state.destination = null;
      invalidateRoutes();
    }
    if (response?.status === 'CONFIRMED' && Array.isArray(response.plan?.tasks) && response.plan.tasks.length) {
      const nextKey = confirmedPlanKey(response.plan);
      const wasConfirmed = Boolean(state.confirmedPlanKey);
      const changed = wasConfirmed && state.confirmedPlanKey !== nextKey;
      if (changed) {
        notify('安排已更新，请查看新时段。');
        invalidateRoutes();
      }
      state.confirmedPlanKey = nextKey;
      state.workerCount = Math.max(1, Number(response.plan.worker_count) || 1);
      if (state.selectedWorkerId > state.workerCount) state.selectedWorkerId = 0;
      const ordered = response.plan.tasks.slice().sort((left, right) => Number(left.order) - Number(right.order));
      state.tasks = ordered.map((item, index) => {
        const displayStart = localTime(item.planned_start, '时间待定');
        const raw = {
          task_id: item.task_id,
          title: item.title || item.task_id,
          location: {
            name: item.location_name,
            longitude: item.lon,
            latitude: item.lat,
          },
          earliest_start: item.planned_start,
          latest_finish: item.planned_finish || item.planned_start,
          expected_duration_minutes: item.duration_minutes,
        };
        return {
          ...workerTaskVM(raw, index),
          planOrder: Number(item.order),
          workerId: item.worker_id != null ? Number(item.worker_id) : 1,
          workerLabel: item.worker_label || (state.workerCount > 1 ? '1号队员' : ''),
          start: displayStart,
          end: localTime(item.planned_finish || item.planned_start, '时间待定'),
          schedule: displayStart,
          plannedFinish: item.planned_finish || null,
          plannedStartUtc: item.planned_start_utc || null,
          plannedFinishUtc: item.planned_finish_utc || null,
          executionStatus: item.execution_status || 'PENDING',
          completedAt: item.completed_at || null,
          rhesAtArrival: item.rhes_at_arrival != null ? Number(item.rhes_at_arrival) : null,
        };
      });
      const firstActionableId = (nextActionableTask() || state.tasks[0])?.id || null;
      if (!wasConfirmed || changed || (state.selectionRevision === selectionRevision && selectionRevision === 0)) {
        state.selectedTaskId = firstActionableId;
        state.selectionRevision = 0;
      } else {
        const selectedTaskId = state.selectedTaskId;
        state.selectedTaskId = state.tasks.some((item) => item.id === selectedTaskId)
          ? selectedTaskId : firstActionableId;
      }
      if ((!wasConfirmed || changed || followsTask) && state.destinationRevision === destinationRevision) {
        const destination = selectedTask()?.location || null;
        if (state.destination?.longitude !== destination?.longitude
            || state.destination?.latitude !== destination?.latitude) invalidateRoutes();
        state.destination = destination;
      }
      state.errors.dailyPlan = null;
    } else if (response?.status !== 'STALE' && response?.status !== 'UNSCHEDULED') {
      state.dailyPlanStatus = 'UNAVAILABLE';
      state.errors.dailyPlan = '今日安排状态响应无效。';
    } else {
      // The stored order is deliberately discarded for STALE/UNSCHEDULED.
      state.workerCount = 1;
      state.selectedWorkerId = 0;
      state.tasks = (state.tasksRaw || []).map(workerTaskVM);
      const selectedTaskId = state.selectedTaskId;
      state.selectedTaskId = state.selectionRevision === selectionRevision && selectionRevision === 0
        ? state.tasks[0]?.id || null
        : state.tasks.some((item) => item.id === selectedTaskId)
          ? selectedTaskId : state.tasks[0]?.id || null;
      if ((refreshMap || followsTask) && state.destinationRevision === destinationRevision) {
        state.destination = selectedTask()?.location || null;
      }
      state.errors.dailyPlan = null;
    }
  } catch (error) {
    if (requestedUrl !== dailyPlanUrl || requestVersion !== dailyPlanRequestVersion) return;
    state.dailyPlan = null;
    lastDailyPlanKey = null;
    state.dailyPlanStatus = 'UNAVAILABLE';
    state.errors.dailyPlan = mapError(error, 'worker');
  }
  renderAll();
  if (state.map) {
    setMapPoints(state.map, state.tasks.map((task) => ({ point: task.location, label: task.title })));
    if (refreshMap) fitMapToPoints(state.map, state.tasks.map((task) => task.location).filter((point) => point.resolved));
  }
}

async function refreshSharedPlan() {
  if (document.hidden || sharedPlanRefreshPending) return;
  sharedPlanRefreshPending = true;
  try {
    // The server owns confirmations; returning to the page or polling must
    // receive supervisor changes without resetting the worker's map viewport.
    await loadTasks({ background: true });
    await updateDailyPlan({ refreshMap: false });
  } finally {
    sharedPlanRefreshPending = false;
  }
}

async function searchPlaces(event) {
  event.preventDefault();
  const query = $('#worker-place-query').value.trim();
  const results = $('#worker-place-results');
  if (!query) { results.textContent = '请输入地点名称。'; return; }
  const button = $('#worker-search-place');
  button.disabled = true;
  results.textContent = '正在搜索地点…';
  try {
    const data = await api(`${endpoints.places}?q=${encodeURIComponent(query)}&limit=5`, {}, 30000);
    if (!data.available) throw new Error('search unavailable');
    results.replaceChildren();
    for (const raw of data.results || []) {
      const longitude = Number(raw.longitude), latitude = Number(raw.latitude);
      const valid = raw.longitude != null && raw.latitude != null && Number.isFinite(longitude) && Number.isFinite(latitude);
      if (!valid) continue;
      const place = { name: safeName(raw.name, '未命名地点'), longitude, latitude, resolved: true };
      const row = el('div', 'hs-list-item');
      row.append(el('strong', '', place.name), el('p', 'hs-small hs-muted', safeName(raw.address, '地址未提供')));
      const snapDistance = Number(raw.snap_distance_m);
      const snapLabel = Number.isFinite(snapDistance) ? `${snapDistance.toFixed(1)} 米` : '距离未知';
      const coverageText = raw.inside_route_coverage === true
        ? `路网校验通过 · 距最近节点 ${snapLabel}`
        : raw.inside_route_coverage === false
          ? `超出可规划路网 · 距最近节点 ${snapLabel}（上限 60 米）`
          : '路网覆盖状态未知，提交路线时会再次校验。';
      row.append(el('p', 'hs-small hs-muted worker-place-coverage-status', coverageText));
      for (const [key, label] of [['origin', '设为起点'], ['destination', '设为终点']]) {
        const choice = el('button', 'hs-button', label);
        choice.type = 'button';
        if (raw.inside_route_coverage === false) {
          choice.disabled = true;
          choice.title = '该地点距正式路网超过 60 米，不能用于路线规划。';
        }
        choice.addEventListener('click', () => {
          if (raw.inside_route_coverage === false) { setMapNotice('该地点暂时无法用于路线规划，请选择附近地点或地图选点。'); return; }
          invalidateRoutes();
          if (key === 'origin') state.originRevision += 1;
          else state.destinationRevision += 1;
          state[key] = { ...place };
          state.pickMode = null;
          results.replaceChildren();
          renderMap();
          setMapNotice(`${place.name}已${label}。`);
          fitMapToPoints(state.map, [state.origin, state.destination].filter(Boolean));
        });
        row.append(choice);
      }
      results.append(row);
    }
    if (!results.children.length) results.textContent = '没有找到匹配地点，请换个名称或地图选点。';
  } catch (error) { results.textContent = mapError(error, 'places'); }
  finally { button.disabled = false; }
}

let planRequest = 0;
async function loadTodayPlan() {
  const request = ++planRequest;
  state.plan = null;
  state.planLoading = false;
  state.errors.plan = null;
  const forecast = state.forecast;
  const task = selectedTask();
  if (!task) { renderHome(); return; }
  if (state.taskPayload?.replay) { renderHome(); return; }
  if (state.dailyPlanStatus === 'CONFIRMED' && taskHasPlannedWindow(task)) {
    renderHome();
    return;
  }
  if (!task.location.resolved) {
    state.errors.plan = '任务地点无法确认，暂时无法推荐作业时段。';
    renderHome();
    return;
  }
  if (!forecastIsUsable()) {
    state.errors.plan = state.errors.forecast || '最新预报暂不可用，无法推荐作业时段。';
    renderHome();
    return;
  }
  state.planLoading = true;
  renderHome();
  const date = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date());
  try {
    // Recommendations cover the remaining forecast window, never past task hours.
    const firstFuture = (forecast.forecast || []).find((row) =>
      row.local_time?.startsWith(date) && new Date(row.timestamp_utc).getTime() >= Date.now());
    const forecastStart = firstFuture?.local_time?.slice(-5);
    const earliestStart = forecastStart && forecastStart > task.start ? forecastStart : task.start;
    if (!forecastStart || earliestStart >= task.end) throw new Error('今日任务剩余时段没有可用预报，无法推荐。');
    const plan = await postJson(endpoints.plan, { environment_mode: 'auto', task: {
      task_id: task.id, title: task.title, worker_type: '户外作业人员', date,
      location: { name: task.location.name, longitude: task.location.longitude, latitude: task.location.latitude },
      earliest_start: earliestStart, latest_finish: task.end, expected_duration_minutes: Number(task.duration) || 20,
      source: 'SCENARIO', provenance: { real_work_order: false },
    } }, 120000);
    const first = plan.time_recommendation?.recommended_windows?.[0];
    if (plan.recommendation_basis?.mode !== 'FORECAST' || !plan.environment?.forecast?.used_for_recommendation || !first?.start_time || !first?.end_time) throw new Error('forecast plan unavailable');
    if (request === planRequest) state.plan = plan;
  } catch (error) { if (request === planRequest) state.errors.plan = mapError(error, 'plan'); }
  finally { if (request === planRequest) { state.planLoading = false; renderHome(); } }
}

function wire() {
  window.matchMedia('(max-width: 1100px)').addEventListener('change', () => { if (state.page === 'map') renderMap(); });
  const compactMapQuery = window.matchMedia('(max-width: 480px)');
  compactMapQuery.addEventListener('change', syncMobileMapPresentation);
  syncMobileMapPresentation();
  $$('[data-nav]').forEach((node) => node.addEventListener('click', () => setPage(node.dataset.nav)));
  $('#worker-reminder-entry')?.addEventListener('click', () => setPage('reminders'));
  $('#worker-locate')?.addEventListener('click', locate);
  $('#worker-request-location')?.addEventListener('click', locate);
  $('#worker-pick-origin')?.addEventListener('click', () => enterMapPickMode('origin'));
  $('#worker-pick-destination')?.addEventListener('click', () => enterMapPickMode('destination'));
  $('#worker-swap-points')?.addEventListener('click', swapRoutePoints);
  $('#worker-route-coverage')?.addEventListener('click', showRoutingCoverage);
  $('#worker-calculate-route')?.addEventListener('click', calculateRoutes);
  $('#worker-edit-route')?.addEventListener('click', () => {
    $('.worker-route-sheet')?.classList.toggle('is-editing');
    $('#worker-edit-route').textContent = $('.worker-route-sheet')?.classList.contains('is-editing') ? '返回路线方案' : '修改起终点';
  });
  $('#worker-map-change-task')?.addEventListener('click', () => setPage('tasks'));
  $('#worker-place-form')?.addEventListener('submit', searchPlaces);
  const toggleHeatLayer = () => {
    state.mapLayerOn = !state.mapLayerOn;
    sessionStorage.setItem('heatshield-map-layer', String(state.mapLayerOn));
    syncHeatToggle();
    setLayerMenuOpen(false);
  };
  $('#worker-layer-toggle')?.addEventListener('click', toggleHeatLayer);
  $('#worker-layer-mobile-toggle')?.addEventListener('click', toggleHeatLayer);
  $('#worker-layer-menu-toggle')?.addEventListener('click', () => {
    const open = $('#worker-layer-menu')?.classList.contains('is-open');
    if (!open) {
      setLegendExpanded(false);
      clearMapNotice();
    }
    setLayerMenuOpen(!open);
  });
  $('#worker-legend-toggle')?.addEventListener('click', () => {
    const expanded = $('.worker-map-legend')?.dataset.expanded === 'true';
    if (!expanded) {
      setMapSheetSnap('peek');
      setLayerMenuOpen(false);
      clearMapNotice();
    }
    setLegendExpanded(!expanded);
  });
  const sheetHandle = $('#worker-sheet-handle');
  let dragState = null;
  let suppressSheetClick = false;
  sheetHandle?.addEventListener('pointerdown', (event) => {
    if (!window.matchMedia('(max-width: 480px)').matches) return;
    const sheet = $('.worker-route-sheet');
    if (!sheet) return;
    try { sheetHandle.setPointerCapture(event.pointerId); } catch { /* ignore */ }
    dragState = {
      pointerId: event.pointerId,
      startY: event.clientY,
      startHeight: sheet.getBoundingClientRect().height,
      moved: false,
    };
    sheet.classList.add('is-dragging');
  });
  sheetHandle?.addEventListener('pointermove', (event) => {
    if (!dragState || event.pointerId !== dragState.pointerId) return;
    const sheet = $('.worker-route-sheet');
    if (!sheet) return;
    const deltaY = event.clientY - dragState.startY;
    if (Math.abs(deltaY) > 6) dragState.moved = true;
    if (!dragState.moved) return;
    const minH = 112;
    const maxH = Math.min(window.innerHeight - 160, 660);
    const rawH = dragState.startHeight - deltaY;
    const clampedH = rawH < minH
      ? minH - (minH - rawH) * 0.25
      : rawH > maxH ? maxH + (rawH - maxH) * 0.2 : rawH;
    sheet.style.height = `${Math.max(96, Math.round(clampedH))}px`;
  });
  const finishSheetDrag = (event, cancelled = false) => {
    if (!dragState || (event && event.pointerId !== dragState.pointerId)) return;
    const sheet = $('.worker-route-sheet');
    const wasMoved = dragState.moved;
    const endY = event ? event.clientY : dragState.startY;
    const delta = endY - dragState.startY;
    const currentHeight = sheet ? sheet.getBoundingClientRect().height : dragState.startHeight;
    dragState = null;
    if (sheet) {
      sheet.classList.remove('is-dragging');
      sheet.style.height = '';
    }
    if (cancelled || !wasMoved) return;
    const vh = window.innerHeight || 720;
    const peekH = 128;
    const halfH = Math.min(vh * 0.48, 430);
    const fullH = Math.min(vh - 190, 660);
    let targetSnap;
    if (Math.abs(delta) >= 36) {
      const current = sheet?.dataset.sheetSnap || 'peek';
      const previous = { peek: 'peek', half: 'peek', full: 'half' }[current];
      const next = { peek: 'half', half: 'full', full: 'full' }[current];
      targetSnap = delta < 0 ? next : previous;
    } else {
      const candidates = [['peek', peekH], ['half', halfH], ['full', fullH]];
      targetSnap = candidates.sort((a, b) => Math.abs(a[1] - currentHeight) - Math.abs(b[1] - currentHeight))[0][0];
    }
    setMapSheetSnap(targetSnap);
    suppressSheetClick = true;
    window.setTimeout(() => { suppressSheetClick = false; }, 350);
    event?.preventDefault?.();
  };
  sheetHandle?.addEventListener('pointerup', (event) => finishSheetDrag(event, false));
  sheetHandle?.addEventListener('pointercancel', (event) => finishSheetDrag(event, true));
  sheetHandle?.addEventListener('click', () => {
    if (suppressSheetClick) { suppressSheetClick = false; return; }
    cycleMapSheetSnap();
  });
  $('#worker-refresh-data')?.addEventListener('click', refreshLiveData);
  $('#worker-sunlight-mode')?.addEventListener('change', (event) => savePreference('sunlight', event.currentTarget.checked));
  $('#worker-large-text')?.addEventListener('change', (event) => savePreference('largeText', event.currentTarget.checked));
  $('#worker-dark-mode')?.addEventListener('change', (event) => savePreference('dark', event.currentTarget.checked));
  $('#worker-voice')?.addEventListener('change', (event) => {
    const enabled = event.currentTarget.checked;
    savePreference('voice', enabled);
    if (enabled) speakZh('语音播报已开启，将在路线规划、打卡和下发时为您语音提醒。');
    else stopSpeaking();
  });
  $('#worker-voice-pill')?.addEventListener('click', () => {
    const next = !state.prefs.voice;
    savePreference('voice', next);
    if (next) {
      notify('户外语音播报已开启');
      speakZh('户外语音播报已开启');
    } else {
      stopSpeaking();
      notify('户外语音播报已关闭');
    }
  });
  $('#worker-speak-route')?.addEventListener('click', () => speakSelectedRoute(true));
  const sosDialog = $('#worker-sos-dialog');
  let selectedSosSymptom = '头晕乏力（高温不适）';
  $$('[data-sos-symptom]').forEach((chip) => {
    chip.addEventListener('click', () => {
      selectedSosSymptom = chip.dataset.sosSymptom || '头晕乏力（高温不适）';
      $$('[data-sos-symptom]').forEach((c) => c.classList.toggle('is-selected', c === chip));
    });
  });
  $('#worker-sos-open')?.addEventListener('click', () => {
    const formView = $('#worker-sos-form-view');
    const resView = $('#worker-sos-result');
    if (formView) formView.hidden = false;
    if (resView) { resView.hidden = true; resView.innerHTML = ''; }
    if (sosDialog?.showModal) sosDialog.showModal();
  });
  sosDialog?.addEventListener('click', (event) => {
    if (event.target === sosDialog) sosDialog.close();
  });
  $('#worker-sos-submit')?.addEventListener('click', () => void submitWorkerSos(selectedSosSymptom));
  $('#worker-rag-submit')?.addEventListener('click', () => {
    void runWorkerRagQuery($('#worker-rag-input')?.value);
  });
  $('#worker-rag-input')?.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') {
      event.preventDefault();
      void runWorkerRagQuery(event.currentTarget.value);
    }
  });
  $$('[data-worker-rag-q]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const q = btn.dataset.workerRagQ || '';
      const input = $('#worker-rag-input');
      if (input) input.value = q;
      void runWorkerRagQuery(q);
    });
  });
  // Ensure header links & quick guide are present even if an older cached shell HTML was loaded.
  const headerActions = $('.worker-header-actions');
  if (headerActions && !$('#worker-guide-open')) {
    const guideBtn = document.createElement('button');
    guideBtn.id = 'worker-guide-open';
    guideBtn.className = 'worker-guide-btn';
    guideBtn.type = 'button';
    guideBtn.setAttribute('aria-haspopup', 'dialog');
    guideBtn.textContent = '? 指引';
    headerActions.prepend(guideBtn);
    if (!headerActions.querySelector('.worker-desktop-link')) {
      const supLink = document.createElement('a');
      supLink.className = 'worker-desktop-link';
      supLink.href = '/supervisor/';
      supLink.textContent = '调度台';
      guideBtn.after(supLink);
    }
  }
  let workerGuideDialog = $('#worker-guide-dialog');
  if (!workerGuideDialog && $('#worker-app')) {
    workerGuideDialog = document.createElement('dialog');
    workerGuideDialog.id = 'worker-guide-dialog';
    workerGuideDialog.className = 'worker-guide-dialog';
    workerGuideDialog.innerHTML = `<div class="worker-guide-head"><h2 id="worker-guide-title">操作指引</h2><form method="dialog"><button class="worker-guide-close" type="submit" aria-label="关闭指引">✕</button></form></div><ol class="worker-guide-steps"><li><span>1</span><div><strong>核对首站</strong><p>主管下发后自动同步，多人模式可按队员筛选。</p></div></li><li><span>2</span><div><strong>避晒导航</strong><p>点击「查看路线」对比三条帕累托遮阴路线。</p></div></li><li><span>3</span><div><strong>打卡回传</strong><p>点击「完成本站」自动切下一站并同步调度台。</p></div></li></ol><div class="worker-guide-foot"><span class="hs-small hs-muted"><code>Alt+1..4</code> 切页</span><form method="dialog"><button class="hs-button primary" type="submit">关闭</button></form></div>`;
    $('#worker-app').append(workerGuideDialog);
  }
  const workerKbDialog = $('#worker-kb-dialog');
  $('#worker-kb-open')?.addEventListener('click', () => {
    if (workerKbDialog?.showModal) {
      workerKbDialog.showModal();
      const resHost = $('#worker-rag-result');
      if (resHost && resHost.hidden) {
        void runWorkerRagQuery($('#worker-rag-input')?.value);
      }
    }
  });
  workerKbDialog?.addEventListener('click', (event) => {
    if (event.target === workerKbDialog) workerKbDialog.close();
  });
  $('#worker-guide-open')?.addEventListener('click', () => {
    const started = launchWorkerTour(true);
    if (!started && workerGuideDialog?.showModal) workerGuideDialog.showModal();
  });
  workerGuideDialog?.addEventListener('click', (event) => {
    if (event.target === workerGuideDialog) workerGuideDialog.close();
  });
  document.addEventListener('keydown', (event) => {
    if (event.altKey && !event.ctrlKey && !event.metaKey) {
      if (event.key === '1') { event.preventDefault(); setPage('home'); }
      else if (event.key === '2') { event.preventDefault(); setPage('tasks'); }
      else if (event.key === '3') { event.preventDefault(); setPage('map'); }
      else if (event.key === '4') { event.preventDefault(); setPage('settings'); }
    }
  });
  applyPreferences();
  syncHeatToggle();
}

function speakCurrentTask(task) {
  if (!task) return;
  const text = `当前巡检站点：${task.title}，计划时段 ${task.start} 至 ${task.end}，预计作业 ${Math.round(Number(task.duration) || 30)} 分钟。请优先查看低热林荫路线，注意定时补水防暑。`;
  const ok = speakZh(text);
  notify(ok ? `正在播报：${task.title}` : text);
}

function speakSelectedRoute(explicit = false) {
  const chosen = state.routeOptions.find((o) => o.key === state.selectedRouteKey)
    || state.routeOptions.find((o) => o.recommended)
    || state.routeOptions[0];
  if (!chosen) return;
  const fastest = state.routeOptions.find((o) => o.key === 'fastest');
  const fastExp = Number(fastest?.raw?.exposure_rhes_minutes);
  const curExp = Number(chosen?.raw?.exposure_rhes_minutes);
  let savingClause = '';
  if (chosen.key !== 'fastest' && Number.isFinite(fastExp) && Number.isFinite(curExp) && fastExp > curExp) {
    const pct = ((1 - curExp / fastExp) * 100).toFixed(1);
    savingClause = `，比最快路线减少热暴露百分之${pct}`;
  }
  const destName = state.destination?.name || selectedTask()?.title || '目的地';
  const text = `前往${destName}，已选择${chosen.label}路线，全长 ${Number(chosen.distance || 0).toFixed(2)} 公里，预计步行 ${Math.round(Number(chosen.time || 0))} 分钟${savingClause}。请注意沿途树荫避晒与及时补水。`;
  const ok = speakZh(text);
  if (explicit) notify(ok ? `正在播报${chosen.label}路线` : text);
}

async function submitWorkerSos(symptom) {
  const submitBtn = $('#worker-sos-submit');
  const formView = $('#worker-sos-form-view');
  const resView = $('#worker-sos-result');
  if (!resView) return;
  const task = nextActionableTask() || selectedTask();
  const workerId = Number(task?.workerId || state.selectedWorkerId || 1) || 1;
  const workerLabel = task?.workerLabel || `${workerId}号队员`;
  const lon = task?.location?.resolved ? task.location.longitude : (state.origin?.resolved ? state.origin.longitude : 120.3578);
  const lat = task?.location?.resolved ? task.location.latitude : (state.origin?.resolved ? state.origin.latitude : 30.3080);
  if (submitBtn) submitBtn.disabled = true;
  try {
    const res = await postJson(endpoints.fieldDistress, {
      worker_id: workerId,
      worker_label: workerLabel,
      task_id: task?.id || null,
      task_title: task?.title || '现场巡检路段',
      road_name: task?.location?.name || task?.title || '4号大街',
      lon,
      lat,
      symptom,
      scenario_id: scenarioId || null,
    }, 10000);
    const st = res?.nearest_station;
    if (formView) formView.hidden = true;
    resView.hidden = false;
    const distStr = st?.distance_m != null ? `（距您约 ${Math.round(Number(st.distance_m))} 米）` : '';
    resView.innerHTML = `
      <div class="worker-sos-sent">
        <strong>✓ 已通知主管调派替班，请立即停止户外作业</strong>
        ${st ? `<div class="worker-sos-station">
          <strong>推荐参考补给点（开放状态由主管确认）：${escapeHtml(st.title)}${escapeHtml(distStr)}</strong>
          <p>${escapeHtml(st.content || '')}</p>
        </div>` : ''}
        <div class="worker-sos-actions">
          ${st && Number.isFinite(Number(st.lon)) && Number.isFinite(Number(st.lat))
            ? `<button id="worker-sos-nav-station" class="hs-button primary" type="button">导航前往该驿站</button>` : ''}
          <button id="worker-sos-speak" class="hs-button" type="button">🔊 语音指引</button>
        </div>
      </div>
    `;
    const voiceMsg = st
      ? `已为您上报主管并申请替班，请立即停止作业，前往最近的${st.title}纳凉补水。`
      : '已为您上报主管并申请替班，请立即前往阴凉处休息补水。';
    speakZh(voiceMsg);
    resView.querySelector('#worker-sos-speak')?.addEventListener('click', () => speakZh(voiceMsg));
    resView.querySelector('#worker-sos-nav-station')?.addEventListener('click', () => {
      $('#worker-sos-dialog')?.close?.();
      state.originRevision += 1;
      state.destinationRevision += 1;
      state.origin = { longitude: lon, latitude: lat, name: task?.location?.name || '当前位置', resolved: true };
      state.destination = { longitude: Number(st.lon), latitude: Number(st.lat), name: st.title, resolved: true };
      invalidateRoutes();
      setPage('map');
      void ensureMapInitialized().then(() => calculateRoutes());
    });
  } catch (err) {
    notify(`上报失败：${mapError(err, 'worker')}`);
  } finally {
    if (submitBtn) submitBtn.disabled = false;
  }
}

async function runWorkerRagQuery(rawQuery) {
  const host = $('#worker-rag-result');
  const btn = $('#worker-rag-submit');
  if (!host) return;
  const curTask = nextActionableTask() || selectedTask();
  const q = String(rawQuery || '').trim() || (curTask?.location?.name
    ? `${curTask.location.name}附近有哪些城管爱心驿站？有空调和藿香正气水吗？`
    : '4号大街和文溯南路附近有哪些城管爱心驿站？高温作业如何科学补水？');
  host.hidden = false;
  host.innerHTML = '<p class="hs-small hs-muted">正在查询…</p>';
  if (btn) btn.disabled = true;
  try {
    const activeRoads = state.tasks.map((t) => t.location?.name).filter(Boolean);
    const lon = curTask?.location?.resolved ? curTask.location.longitude : null;
    const lat = curTask?.location?.resolved ? curTask.location.latitude : null;
    const res = await postJson(endpoints.ragQuery, {
      query: q,
      temperature_c: 32.3,
      active_road_names: activeRoads,
      ...(Number.isFinite(lon) && Number.isFinite(lat) ? { lon, lat, radius_m: 3500 } : {}),
      top_k: 3,
    }, 8000);
    const chunks = Array.isArray(res?.chunks) ? res.chunks : [];
    host.innerHTML = `
      <div class="worker-rag-list">
        ${chunks.map((ch) => `
          <div class="worker-rag-item">
            <div class="hs-row-between">
              <span><strong class="worker-rag-ref">[${escapeHtml(ch.ref_index)}]</strong> <strong>${escapeHtml(ch.title)}</strong></span>
              <span class="hs-status">${escapeHtml(ch.collection_label)}</span>
            </div>
            <p>${escapeHtml(ch.content)}</p>
            <small>${escapeHtml(ch.citation)}</small>
          </div>
        `).join('')}
      </div>
    `;
  } catch (err) {
    host.innerHTML = `<p class="hs-small hs-error">查询失败：${escapeHtml(mapError(err, 'worker'))}</p>`;
  } finally {
    if (btn) btn.disabled = false;
  }
}

function launchWorkerTour(force = false) {
  if (!force) return false;
  if (state.dailyPlanStatus === 'CONFIRMED' && state.tasks.length) {
    return startAntTour({
      storageKey: 'heatshield-tour-worker-v1',
      force,
      steps: [
        {
          target: '#worker-primary-cta',
          title: '① 对比 3 条避晒路线',
          description: '点这里直达地图，对比最快与低热遮阴路线',
        },
        {
          target: '#worker-checkin-done',
          title: '② 到站打卡自动切下站',
          description: '巡检完毕点此打卡，进度秒级回传主管调度台',
        },
        {
          target: '.worker-bottom-nav button[data-nav="map"]',
          title: '③ 随时切换路线地图',
          description: '查看沿程热暴露心电图、林荫走廊与纳凉点',
        },
      ],
    });
  }
  return startAntTour({
    storageKey: 'heatshield-tour-worker-empty-v1',
    force,
    steps: [
      {
        target: '.worker-empty-launchpad a, .worker-goto-supervisor',
        title: '① 前往主管调度台下发排班',
        description: '主管创建并确认下发任务后，本端将自动同步首站与路线',
      },
      {
        target: '#worker-home-open-map, .worker-bottom-nav button[data-nav="map"]',
        title: '② 路线地图自由导航',
        description: '也可直接进入地图选点，规划 3 条帕累托遮阴路线',
      },
    ],
  });
}

async function boot() {
  wire();
  const initialTab = new URLSearchParams(window.location.search).get('tab');
  renderAll();
  const weatherReady = Promise.allSettled([loadCurrent(), loadForecast()]);
  await loadTasks();
  await loadDailyPlan();
  restoreRouteDraft();
  if (initialTab && ['home', 'tasks', 'map', 'reminders', 'settings'].includes(initialTab)) {
    setPage(initialTab, { syncUrl: false });
  }
  renderAll();
  subscribeRealtimeEvents((evt) => {
    if (evt?.type === 'PLAN_CONFIRMED') {
      lastDailyPlanKey = null;
      state.selectionRevision = 0;
      state.originRevision = 0;
      state.destinationRevision = 0;
      void updateDailyPlan({ refreshMap: true }).then(() => {
        notify('主管已下发最新排程，已自动同步至终端');
        const first = nextActionableTask();
        if (state.prefs.voice) {
          speakZh(`主管已下发最新排班，共${state.tasks.length}项任务${first ? `，首站${first.title}` : ''}。`);
        }
      });
    } else if (evt?.type === 'FIELD_DISTRESS_RESOLVED') {
      const msg = evt.action === 'REASSIGN'
        ? '主管已收到您的高温求助，正在将剩余任务转派给替班队员，请安心在驿站休整！'
        : '主管已确认您的高温求助，请注意安全休整！';
      notify(msg);
      speakZh(msg);
    } else if (evt?.type === 'PLAN_INVALIDATED') {
      lastDailyPlanKey = null;
      void updateDailyPlan({ refreshMap: true });
    } else if (evt?.type === 'TASK_STATUS_UPDATED') {
      lastDailyPlanKey = null;
      void updateDailyPlan({ refreshMap: true });
    } else if (evt?.type === 'DEMO_CHANGED') {
      lastDailyPlanKey = null;
      state.selectionRevision = 0;
      state.originRevision = 0;
      state.destinationRevision = 0;
      invalidateRoutes();
      void loadTasks().then(() => loadDailyPlan()).then(() => loadHeat());
    }
  });
  state.productDate = shanghaiToday();
  window.setInterval(() => {
    refreshFreshnessDisplay();
    void refreshSharedPlan();
    if (state.taskPayload?.task_source === 'TODAY_DEMO'
        && state.taskPayload?.plan?.provenance?.task_source === 'TODAY_DEMO'
        && state.taskPayload?.date !== shanghaiToday()) void handleDateRollover();
  }, 30000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) {
      refreshFreshnessDisplay();
      void refreshSharedPlan();
    }
  });
  window.addEventListener('online', () => { void refreshSharedPlan(); });
  await weatherReady;
  await Promise.allSettled([loadHeat(), loadTodayPlan()]);
  renderAll();
  window.setTimeout(() => launchWorkerTour(false), 550);
}

if (new URLSearchParams(window.location.search).get('debug') === '1') {
  window.__heatshieldWorkerDebug = { state, setPage, calculateRoutes, renderAll, refreshFreshnessDisplay, setMapNotice, clearMapNotice };
}

boot().catch((error) => {
  setMapNotice(mapError(error, 'general'));
  renderAll();
});
