export interface GeoPoint {
  name: string;
  longitude: number;
  latitude: number;
  resolved: boolean;
}

export interface WorkerTask {
  id: string;
  title: string;
  roadName: string;
  location: GeoPoint;
  start: string;
  end: string;
  durationMinutes: number;
  planOrder: number;
  workerId: number;
  workerLabel: string;
  executionStatus: 'PENDING' | 'IN_PROGRESS' | 'COMPLETED';
  plannedRhes: number | null;
}

export interface EnvironmentInfo {
  temperatureC: number | null;
  humidityPct: number | null;
  meanRhes: number | null;
  weatherText: string;
  modeLabel: string;
  observedAt: string;
}

export interface ThermalProfilePoint {
  km: number;
  rhes: number;
}

export interface RouteOption {
  key: 'fastest' | 'balanced' | 'low_heat';
  label: string;
  travelMinutes: number;
  distanceKm: number;
  meanRhes: number;
  peakRhes: number;
  exposureRhesMinutes: number;
  savingPct: number;
  recommended: boolean;
  coords: Array<[number, number]>;
  thermalProfile: ThermalProfilePoint[];
}

export interface ShadeHighlight {
  road_name?: string;
  lon?: number;
  lat?: number;
  tree_cover_pct?: number;
  length_m?: number;
}

export interface RouteOptionsResult {
  origin: GeoPoint;
  destination: GeoPoint;
  options: RouteOption[];
  recommendedKey: 'fastest' | 'balanced' | 'low_heat';
  shadeHighlights: ShadeHighlight[];
}

export interface CoolingStation {
  chunk_id?: string;
  title: string;
  road_name?: string;
  content?: string;
  lon?: number;
  lat?: number;
  distance_m?: number | null;
}

export interface DistressAlert {
  alert_id: string;
  status: string;
  worker_id: number;
  worker_label: string;
  task_title: string;
  symptom: string;
  created_at_local: string;
  nearest_station: CoolingStation | null;
}

export interface KnowledgeChunk {
  chunk_id: string;
  collection: string;
  title: string;
  road_name?: string;
  content: string;
  distance_m?: number | null;
  lon?: number | null;
  lat?: number | null;
}

export interface AppSettings {
  serverUrl: string;
  workerId: number;
  voiceEnabled: boolean;
  sunlightMode: boolean;
}

export type TabKey = 'tasks' | 'map' | 'safety' | 'settings';
