import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import AsyncStorage from '@react-native-async-storage/async-storage';
import {
  DEFAULT_SERVER_URL,
  fetchWorkerSnapshot,
  normalizeBaseUrl,
  pollEvents,
  updateTaskStatus,
} from '../services/api';
import {
  hapticLight,
  hapticSuccess,
  hapticWarning,
  speakZh,
  stopSpeaking,
} from '../services/native';
import { getTheme, type AppTheme } from '../theme';
import type {
  AppSettings,
  CoolingStation,
  DistressAlert,
  EnvironmentInfo,
  GeoPoint,
  TabKey,
  WorkerTask,
} from '../types';

const SETTINGS_KEY = 'heatshield_mobile_settings_v1';

const DEFAULT_SETTINGS: AppSettings = {
  serverUrl: DEFAULT_SERVER_URL,
  workerId: 1,
  voiceEnabled: true,
  sunlightMode: false,
};

interface AppContextValue {
  settings: AppSettings;
  theme: AppTheme;
  activeTab: TabKey;
  setActiveTab: (tab: TabKey) => void;
  updateSettings: (patch: Partial<AppSettings>) => Promise<void>;
  loading: boolean;
  connected: boolean;
  errorMessage: string | null;
  scenarioId: string | null;
  planStatus: 'UNSCHEDULED' | 'CONFIRMED' | 'STALE';
  workerCount: number;
  depot: GeoPoint;
  replayDepartureUtc: string | null;
  tasks: WorkerTask[];
  visibleTasks: WorkerTask[];
  currentTask: WorkerTask | null;
  environment: EnvironmentInfo;
  selectedDestination: GeoPoint | null;
  selectedOrigin: GeoPoint | null;
  setRouteTargets: (origin: GeoPoint, destination: GeoPoint, autoSwitch?: boolean) => void;
  navigateToStation: (station: CoolingStation) => void;
  refreshData: (silent?: boolean) => Promise<void>;
  markTaskStatus: (task: WorkerTask, status: 'IN_PROGRESS' | 'COMPLETED') => Promise<void>;
  sosModalOpen: boolean;
  setSosModalOpen: (open: boolean) => void;
  latestAlert: DistressAlert | null;
  setLatestAlert: (alert: DistressAlert | null) => void;
  toastText: string | null;
  showToast: (text: string) => void;
}

const AppContext = createContext<AppContextValue | null>(null);

const EMPTY_ENV: EnvironmentInfo = {
  temperatureC: null,
  humidityPct: null,
  meanRhes: null,
  weatherText: '加载中',
  modeLabel: '实时监测',
  observedAt: '--:--',
};

const DEFAULT_DEPOT: GeoPoint = {
  name: '10号大街（集结点）',
  longitude: 120.3638,
  latitude: 30.3125,
  resolved: true,
};

export function AppProvider({ children }: { children: React.ReactNode }) {
  const [settings, setSettings] = useState<AppSettings>(DEFAULT_SETTINGS);
  const [settingsLoaded, setSettingsLoaded] = useState(false);
  const [activeTab, setActiveTab] = useState<TabKey>('tasks');

  const [loading, setLoading] = useState(true);
  const [connected, setConnected] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const [scenarioId, setScenarioId] = useState<string | null>(null);
  const [planStatus, setPlanStatus] = useState<'UNSCHEDULED' | 'CONFIRMED' | 'STALE'>('UNSCHEDULED');
  const [workerCount, setWorkerCount] = useState(1);
  const [depot, setDepot] = useState<GeoPoint>(DEFAULT_DEPOT);
  const [replayDepartureUtc, setReplayDepartureUtc] = useState<string | null>(null);
  const [tasks, setTasks] = useState<WorkerTask[]>([]);
  const [environment, setEnvironment] = useState<EnvironmentInfo>(EMPTY_ENV);

  const [selectedOrigin, setSelectedOrigin] = useState<GeoPoint | null>(null);
  const [selectedDestination, setSelectedDestination] = useState<GeoPoint | null>(null);

  const [sosModalOpen, setSosModalOpen] = useState(false);
  const [latestAlert, setLatestAlert] = useState<DistressAlert | null>(null);
  const [toastText, setToastText] = useState<string | null>(null);

  const toastTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const eventSeqRef = useRef<number>(0);
  const settingsRef = useRef<AppSettings>(settings);
  settingsRef.current = settings;

  const showToast = useCallback((text: string) => {
    setToastText(text);
    if (toastTimer.current) clearTimeout(toastTimer.current);
    toastTimer.current = setTimeout(() => setToastText(null), 3800);
  }, []);

  useEffect(() => {
    (async () => {
      try {
        const raw = await AsyncStorage.getItem(SETTINGS_KEY);
        if (raw) {
          const parsed = JSON.parse(raw);
          setSettings({
            serverUrl: normalizeBaseUrl(parsed.serverUrl || DEFAULT_SERVER_URL),
            workerId: Number(parsed.workerId) || 1,
            voiceEnabled: parsed.voiceEnabled !== false,
            sunlightMode: Boolean(parsed.sunlightMode),
          });
        }
      } catch {
        // use defaults
      } finally {
        setSettingsLoaded(true);
      }
    })();
  }, []);

  const updateSettings = useCallback(async (patch: Partial<AppSettings>) => {
    setSettings((prev) => {
      const next: AppSettings = {
        ...prev,
        ...patch,
        serverUrl: patch.serverUrl ? normalizeBaseUrl(patch.serverUrl) : prev.serverUrl,
      };
      if (patch.voiceEnabled === false) {
        stopSpeaking();
      }
      AsyncStorage.setItem(SETTINGS_KEY, JSON.stringify(next)).catch(() => {});
      return next;
    });
  }, []);

  const refreshData = useCallback(
    async (silent = false) => {
      if (!silent) setLoading(true);
      try {
        const snap = await fetchWorkerSnapshot(settingsRef.current.serverUrl);
        setScenarioId(snap.scenarioId);
        setPlanStatus(snap.planStatus);
        setWorkerCount(snap.workerCount);
        setDepot(snap.depot);
        setReplayDepartureUtc(snap.replayDepartureUtc);
        setTasks(snap.tasks);
        setEnvironment(snap.environment);
        setConnected(true);
        setErrorMessage(null);
      } catch (err: any) {
        setConnected(false);
        setErrorMessage(err?.message || '无法连接 HeatShield 调度服务');
      } finally {
        setLoading(false);
      }
    },
    []
  );

  useEffect(() => {
    if (!settingsLoaded) return;
    eventSeqRef.current = 0;
    refreshData(false);
  }, [settingsLoaded, settings.serverUrl, refreshData]);

  // Poll realtime events from Supervisor (new plan dispatched / SOS resolved)
  useEffect(() => {
    if (!settingsLoaded) return;
    let alive = true;
    const tick = async () => {
      try {
        const res = await pollEvents(settingsRef.current.serverUrl, eventSeqRef.current);
        if (!alive) return;
        const latest = Number(res?.latest_seq || 0);
        const firstSync = eventSeqRef.current === 0;
        eventSeqRef.current = Math.max(eventSeqRef.current, latest);
        if (firstSync) return;

        const events = Array.isArray(res?.events) ? res.events : [];
        if (events.length === 0) return;

        let needRefresh = false;
        for (const ev of events) {
          const t = String(ev?.type || '');
          if (t === 'PLAN_CONFIRMED') {
            needRefresh = true;
            hapticSuccess();
            showToast('主管已下发最新排班，请查看今日任务');
            if (settingsRef.current.voiceEnabled) {
              speakZh('主管已下发新的避晒巡检排班，请查看下一站任务。');
            }
          } else if (t === 'FIELD_DISTRESS_RESOLVED') {
            needRefresh = true;
            hapticSuccess();
            const note = ev?.note || ev?.payload?.note || '主管已安排替班并重排剩余任务，请安心休整';
            showToast(note);
            setLatestAlert((prev) => (prev ? { ...prev, status: 'RESOLVED' } : prev));
            if (settingsRef.current.voiceEnabled) {
              speakZh(note);
            }
          } else if (t === 'TASK_STATUS_UPDATED' || t === 'DEMO_CHANGED' || t === 'PLAN_INVALIDATED') {
            needRefresh = true;
          }
        }
        if (needRefresh) {
          refreshData(true);
        }
      } catch {
        // silent retry on next poll
      }
    };

    const timer = setInterval(tick, 3500);
    tick();
    return () => {
      alive = false;
      clearInterval(timer);
    };
  }, [settingsLoaded, settings.serverUrl, refreshData, showToast]);

  const visibleTasks = useMemo(() => {
    if (planStatus !== 'CONFIRMED' || workerCount <= 1) return tasks;
    const filtered = tasks.filter((t) => t.workerId === settings.workerId);
    return filtered.length > 0 ? filtered : tasks;
  }, [tasks, planStatus, workerCount, settings.workerId]);

  const currentTask = useMemo(() => {
    if (visibleTasks.length === 0) return null;
    return (
      visibleTasks.find((t) => t.executionStatus === 'IN_PROGRESS') ||
      visibleTasks.find((t) => t.executionStatus !== 'COMPLETED') ||
      visibleTasks[0]
    );
  }, [visibleTasks]);

  const computeOriginForTask = useCallback(
    (task: WorkerTask): GeoPoint => {
      const idx = visibleTasks.findIndex((t) => t.id === task.id);
      if (idx > 0 && visibleTasks[idx - 1]?.location?.resolved) {
        return visibleTasks[idx - 1].location;
      }
      return depot;
    },
    [visibleTasks, depot]
  );

  // Sync default origin/destination whenever currentTask updates and user hasn't picked a custom station
  useEffect(() => {
    if (!currentTask) return;
    setSelectedOrigin(computeOriginForTask(currentTask));
    setSelectedDestination(currentTask.location);
  }, [currentTask, computeOriginForTask]);

  const setRouteTargets = useCallback(
    (origin: GeoPoint, destination: GeoPoint, autoSwitch = false) => {
      setSelectedOrigin(origin);
      setSelectedDestination(destination);
      if (autoSwitch) {
        hapticLight();
        setActiveTab('map');
      }
    },
    []
  );

  const navigateToStation = useCallback(
    (station: CoolingStation) => {
      if (!Number.isFinite(Number(station.lon)) || !Number.isFinite(Number(station.lat))) {
        showToast('该驿站暂无精确坐标');
        return;
      }
      const origin: GeoPoint = currentTask?.location?.resolved ? currentTask.location : depot;
      const dest: GeoPoint = {
        name: station.title,
        longitude: Number(station.lon),
        latitude: Number(station.lat),
        resolved: true,
      };
      setSelectedOrigin(origin);
      setSelectedDestination(dest);
      setSosModalOpen(false);
      setActiveTab('map');
      hapticWarning();
      showToast(`已规划避晒路线前往 ${station.title}`);
      if (settingsRef.current.voiceEnabled) {
        speakZh(`正在为您规划避晒路线，前往最近的${station.title}。`);
      }
    },
    [currentTask, depot, showToast]
  );

  const markTaskStatus = useCallback(
    async (task: WorkerTask, status: 'IN_PROGRESS' | 'COMPLETED') => {
      try {
        await updateTaskStatus(settingsRef.current.serverUrl, {
          task_id: task.id,
          status,
          scenario_id: scenarioId,
          worker_id: task.workerId,
        });
        if (status === 'COMPLETED') {
          hapticSuccess();
          showToast(`已完成 ${task.roadName}`);
          const idx = visibleTasks.findIndex((t) => t.id === task.id);
          const next = visibleTasks.slice(idx + 1).find((t) => t.executionStatus !== 'COMPLETED');
          if (settingsRef.current.voiceEnabled) {
            if (next) {
              speakZh(`已完成${task.roadName}巡检，下一站前往${next.roadName}。`);
            } else {
              speakZh(`已完成${task.roadName}，今日全部巡检任务已完单，辛苦了。`);
            }
          }
        } else {
          hapticLight();
          showToast(`开始巡检 ${task.roadName}`);
          if (settingsRef.current.voiceEnabled) {
            speakZh(`已开始巡检${task.roadName}，请注意补水避晒。`);
          }
        }
        await refreshData(true);
      } catch (err: any) {
        hapticWarning();
        showToast(err?.message || '状态回传失败');
      }
    },
    [scenarioId, visibleTasks, refreshData, showToast]
  );

  const theme = useMemo(() => getTheme(settings.sunlightMode), [settings.sunlightMode]);

  const value: AppContextValue = {
    settings,
    theme,
    activeTab,
    setActiveTab,
    updateSettings,
    loading,
    connected,
    errorMessage,
    scenarioId,
    planStatus,
    workerCount,
    depot,
    replayDepartureUtc,
    tasks,
    visibleTasks,
    currentTask,
    environment,
    selectedDestination,
    selectedOrigin,
    setRouteTargets,
    navigateToStation,
    refreshData,
    markTaskStatus,
    sosModalOpen,
    setSosModalOpen,
    latestAlert,
    setLatestAlert,
    toastText,
    showToast,
  };

  return <AppContext.Provider value={value}>{children}</AppContext.Provider>;
}

export function useApp(): AppContextValue {
  const ctx = useContext(AppContext);
  if (!ctx) throw new Error('useApp must be used inside AppProvider');
  return ctx;
}
