import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  ActivityIndicator,
  Pressable,
  ScrollView,
  StyleSheet,
  Text,
  View,
} from 'react-native';
import { Ionicons } from '@expo/vector-icons';
import { RouteMapCanvas } from '../components/RouteMapCanvas';
import { ThermalProfileChart } from '../components/ThermalProfileChart';
import { useApp } from '../context/AppContext';
import { fetchRouteOptions } from '../services/api';
import { hapticLight, openExternalNavigation, speakZh } from '../services/native';
import type { RouteOption, RouteOptionsResult } from '../types';

export function MapScreen() {
  const {
    theme,
    settings,
    visibleTasks,
    depot,
    selectedOrigin,
    selectedDestination,
    setRouteTargets,
    replayDepartureUtc,
    showToast,
  } = useApp();

  const [routeResult, setRouteResult] = useState<RouteOptionsResult | null>(null);
  const [selectedKey, setSelectedKey] = useState<'fastest' | 'balanced' | 'low_heat'>('low_heat');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadRoutes = useCallback(async () => {
    if (!selectedOrigin?.resolved || !selectedDestination?.resolved) return;
    setLoading(true);
    setError(null);
    try {
      const res = await fetchRouteOptions(
        settings.serverUrl,
        selectedOrigin,
        selectedDestination,
        replayDepartureUtc
      );
      setRouteResult(res);
      setSelectedKey(res.recommendedKey);
      if (settings.voiceEnabled) {
        const rec = res.options.find((o) => o.key === res.recommendedKey);
        if (rec) {
          speakZh(
            `已规划前往${selectedDestination.name}的${rec.label}，全程${rec.distanceKm.toFixed(1)}公里，约${Math.round(rec.travelMinutes)}分钟${rec.savingPct > 0 ? `，热暴露降低${rec.savingPct.toFixed(1)}%` : ''}。`
          );
        }
      }
    } catch (err: any) {
      setError(err?.message || '路线规划失败');
    } finally {
      setLoading(false);
    }
  }, [settings.serverUrl, settings.voiceEnabled, selectedOrigin, selectedDestination, replayDepartureUtc]);

  useEffect(() => {
    loadRoutes();
  }, [loadRoutes]);

  const selectedRoute: RouteOption | undefined = useMemo(
    () => routeResult?.options.find((o) => o.key === selectedKey) || routeResult?.options[0],
    [routeResult, selectedKey]
  );

  const fastestRoute = useMemo(
    () => routeResult?.options.find((o) => o.key === 'fastest'),
    [routeResult]
  );

  const handleSpeakRoute = () => {
    if (!selectedRoute || !selectedDestination) return;
    hapticLight();
    speakZh(
      `当前为${selectedRoute.label}，前往${selectedDestination.name}，全程${selectedRoute.distanceKm.toFixed(2)}公里，预计${Math.round(selectedRoute.travelMinutes)}分钟，沿程平均热暴露${selectedRoute.meanRhes.toFixed(1)}${selectedRoute.savingPct > 0 ? `，比最快路线减少热暴露${selectedRoute.savingPct.toFixed(1)}%` : ''}。`
    );
  };

  const handleOpenExternal = async () => {
    if (!selectedDestination?.resolved) return;
    hapticLight();
    const ok = await openExternalNavigation(
      selectedDestination.latitude,
      selectedDestination.longitude,
      selectedDestination.name
    );
    if (!ok) {
      showToast('未检测到高德或系统地图应用');
    }
  };

  return (
    <ScrollView
      style={[styles.container, { backgroundColor: theme.bg }]}
      contentContainerStyle={styles.content}
    >
      {/* Origin -> Destination Header Card */}
      <View style={[styles.endpointCard, { backgroundColor: theme.card, borderColor: theme.border }]}>
        <View style={styles.endpointRow}>
          <View style={[styles.epDot, { backgroundColor: theme.primary }]} />
          <Text style={[styles.epLabel, { color: theme.textMuted }]}>起点</Text>
          <Text style={[styles.epValue, { color: theme.text }]} numberOfLines={1}>
            {selectedOrigin?.name || depot.name}
          </Text>
        </View>
        <View style={[styles.epDivider, { backgroundColor: theme.border }]} />
        <View style={styles.endpointRow}>
          <View style={[styles.epDot, { backgroundColor: theme.danger }]} />
          <Text style={[styles.epLabel, { color: theme.textMuted }]}>终点</Text>
          <Text style={[styles.epValue, { color: theme.text, fontWeight: '700' }]} numberOfLines={1}>
            {selectedDestination?.name || '请在今日任务中选定巡检点'}
          </Text>
        </View>

        {/* Quick task selector pills */}
        {visibleTasks.length > 0 && (
          <ScrollView
            horizontal
            showsHorizontalScrollIndicator={false}
            contentContainerStyle={styles.taskPills}
          >
            {visibleTasks.map((t, idx) => {
              const active = selectedDestination?.name === t.roadName;
              return (
                <Pressable
                  key={t.id}
                  onPress={() => {
                    hapticLight();
                    const origin =
                      idx > 0 && visibleTasks[idx - 1]?.location?.resolved
                        ? visibleTasks[idx - 1].location
                        : depot;
                    setRouteTargets(origin, t.location, false);
                  }}
                  style={[
                    styles.taskChip,
                    {
                      backgroundColor: active ? theme.primary : theme.cardAlt,
                      borderColor: active ? theme.primary : theme.borderStrong,
                    },
                  ]}
                >
                  <Text
                    style={{
                      fontSize: 12,
                      fontWeight: '600',
                      color: active ? '#ffffff' : theme.textSecondary,
                    }}
                  >
                    {t.planOrder}. {t.roadName}
                  </Text>
                </Pressable>
              );
            })}
          </ScrollView>
        )}
      </View>

      {/* Route Map Canvas */}
      {loading ? (
        <View style={[styles.loadingBox, { backgroundColor: theme.card, borderColor: theme.border }]}>
          <ActivityIndicator size="large" color={theme.primary} />
          <Text style={[styles.loadingText, { color: theme.textSecondary }]}>
            正在计算最快 / 综合 / 低热避晒路线…
          </Text>
        </View>
      ) : error ? (
        <View style={[styles.loadingBox, { backgroundColor: theme.card, borderColor: theme.dangerBorder }]}>
          <Ionicons name="alert-circle-outline" size={28} color={theme.danger} />
          <Text style={[styles.loadingText, { color: theme.danger }]}>{error}</Text>
          <Pressable
            onPress={loadRoutes}
            style={[styles.retryBtn, { backgroundColor: theme.primary }]}
          >
            <Text style={styles.retryBtnText}>重新算路</Text>
          </Pressable>
        </View>
      ) : routeResult ? (
        <>
          <RouteMapCanvas
            theme={theme}
            origin={routeResult.origin}
            destination={routeResult.destination}
            options={routeResult.options}
            selectedKey={selectedKey}
            shadeHighlights={routeResult.shadeHighlights}
          />

          {/* 3-route comparison cards */}
          <View style={styles.routeCards}>
            {routeResult.options.map((opt) => {
              const active = opt.key === selectedKey;
              const accent =
                opt.key === 'low_heat'
                  ? theme.success
                  : opt.key === 'balanced'
                  ? theme.primary
                  : theme.danger;
              return (
                <Pressable
                  key={opt.key}
                  onPress={() => {
                    hapticLight();
                    setSelectedKey(opt.key);
                  }}
                  style={[
                    styles.routeCard,
                    {
                      backgroundColor: active ? (opt.key === 'low_heat' ? theme.successBg : theme.primaryBg) : theme.card,
                      borderColor: active ? accent : theme.borderStrong,
                      borderWidth: active ? 2 : 1,
                    },
                  ]}
                >
                  <View style={styles.rcTop}>
                    <Text style={[styles.rcTitle, { color: active ? accent : theme.text }]}>
                      {opt.label}
                    </Text>
                    {opt.recommended && (
                      <View style={[styles.recBadge, { backgroundColor: accent }]}>
                        <Text style={styles.recBadgeText}>推荐</Text>
                      </View>
                    )}
                  </View>

                  <Text style={[styles.rcMin, { color: theme.text, fontSize: 18 * theme.fontScale }]}>
                    {Math.round(opt.travelMinutes)} 分钟
                  </Text>
                  <Text style={[styles.rcMeta, { color: theme.textMuted }]}>
                    {opt.distanceKm.toFixed(2)} km · 热值 {opt.meanRhes.toFixed(0)}
                  </Text>

                  {opt.savingPct > 0 ? (
                    <View style={[styles.saveBadge, { backgroundColor: theme.successBg }]}>
                      <Text style={[styles.saveText, { color: theme.success }]}>
                        暴露 -{opt.savingPct.toFixed(1)}%
                      </Text>
                    </View>
                  ) : (
                    <Text style={[styles.baseTag, { color: theme.textMuted }]}>基准路线</Text>
                  )}
                </Pressable>
              );
            })}
          </View>

          {/* Action bar: Voice broadcast + System Maps handoff */}
          <View style={styles.actionRow}>
            <Pressable
              onPress={handleSpeakRoute}
              style={[
                styles.actionBtn,
                { backgroundColor: theme.card, borderColor: theme.primaryBorder },
              ]}
            >
              <Ionicons name="volume-high-outline" size={18} color={theme.primary} />
              <Text style={[styles.actionBtnText, { color: theme.primary }]}>语音播报路线</Text>
            </Pressable>

            <Pressable
              onPress={handleOpenExternal}
              style={[styles.actionBtn, { backgroundColor: theme.primary, borderColor: theme.primary }]}
            >
              <Ionicons name="navigate" size={17} color="#ffffff" />
              <Text style={[styles.actionBtnText, { color: '#ffffff' }]}>唤起手机地图</Text>
            </Pressable>
          </View>

          {/* Thermal profile chart */}
          <ThermalProfileChart theme={theme} fastest={fastestRoute} selected={selectedRoute} />

          {/* Shade corridor highlights */}
          {routeResult.shadeHighlights.length > 0 && (
            <View style={[styles.shadeCard, { backgroundColor: theme.card, borderColor: theme.border }]}>
              <View style={styles.shadeHead}>
                <Ionicons name="leaf" size={16} color={theme.success} />
                <Text style={[styles.shadeTitle, { color: theme.text }]}>沿线推荐林荫段</Text>
              </View>
              <View style={styles.shadeList}>
                {routeResult.shadeHighlights.slice(0, 3).map((s, idx) => (
                  <View key={idx} style={[styles.shadePill, { backgroundColor: theme.successBg }]}>
                    <Text style={{ color: theme.success, fontSize: 12, fontWeight: '600' }}>
                      {s.road_name || '林荫走廊'}
                      {s.tree_cover_pct != null ? ` · 树冠 ${Math.round(s.tree_cover_pct)}%` : ''}
                    </Text>
                  </View>
                ))}
              </View>
            </View>
          )}
        </>
      ) : (
        <View style={[styles.loadingBox, { backgroundColor: theme.card, borderColor: theme.border }]}>
          <Ionicons name="map-outline" size={32} color={theme.textMuted} />
          <Text style={[styles.loadingText, { color: theme.textMuted }]}>
            等待任务下发后自动规划避晒路线
          </Text>
        </View>
      )}
    </ScrollView>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1 },
  content: { padding: 14, gap: 12, paddingBottom: 28 },
  endpointCard: {
    borderRadius: 14,
    borderWidth: 1,
    padding: 12,
    gap: 8,
  },
  endpointRow: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 8,
  },
  epDot: {
    width: 8,
    height: 8,
    borderRadius: 4,
  },
  epLabel: {
    fontSize: 12,
    width: 30,
  },
  epValue: {
    flex: 1,
    fontSize: 14,
  },
  epDivider: {
    height: 1,
    marginLeft: 16,
  },
  taskPills: {
    gap: 6,
    paddingTop: 4,
  },
  taskChip: {
    paddingHorizontal: 10,
    paddingVertical: 5,
    borderRadius: 999,
    borderWidth: 1,
  },
  loadingBox: {
    borderRadius: 14,
    borderWidth: 1,
    padding: 32,
    alignItems: 'center',
    gap: 10,
  },
  loadingText: {
    fontSize: 13,
    textAlign: 'center',
  },
  retryBtn: {
    marginTop: 4,
    paddingHorizontal: 16,
    paddingVertical: 9,
    borderRadius: 8,
  },
  retryBtnText: {
    color: '#ffffff',
    fontSize: 13,
    fontWeight: '700',
  },
  routeCards: {
    flexDirection: 'row',
    gap: 8,
  },
  routeCard: {
    flex: 1,
    borderRadius: 12,
    padding: 10,
    gap: 4,
  },
  rcTop: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: 4,
  },
  rcTitle: {
    fontSize: 12,
    fontWeight: '700',
  },
  recBadge: {
    paddingHorizontal: 5,
    paddingVertical: 1,
    borderRadius: 4,
  },
  recBadgeText: {
    color: '#ffffff',
    fontSize: 9,
    fontWeight: '700',
  },
  rcMin: {
    fontWeight: '800',
    marginTop: 2,
  },
  rcMeta: {
    fontSize: 11,
  },
  saveBadge: {
    alignSelf: 'flex-start',
    paddingHorizontal: 6,
    paddingVertical: 2,
    borderRadius: 4,
    marginTop: 2,
  },
  saveText: {
    fontSize: 11,
    fontWeight: '700',
  },
  baseTag: {
    fontSize: 11,
    marginTop: 4,
  },
  actionRow: {
    flexDirection: 'row',
    gap: 10,
  },
  actionBtn: {
    flex: 1,
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    gap: 6,
    paddingVertical: 11,
    borderRadius: 10,
    borderWidth: 1,
  },
  actionBtnText: {
    fontSize: 14,
    fontWeight: '700',
  },
  shadeCard: {
    borderRadius: 12,
    borderWidth: 1,
    padding: 12,
    gap: 8,
  },
  shadeHead: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 6,
  },
  shadeTitle: {
    fontSize: 13,
    fontWeight: '700',
  },
  shadeList: {
    flexDirection: 'row',
    flexWrap: 'wrap',
    gap: 6,
  },
  shadePill: {
    paddingHorizontal: 10,
    paddingVertical: 5,
    borderRadius: 999,
  },
});
