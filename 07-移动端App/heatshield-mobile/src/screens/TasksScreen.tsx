import React, { useMemo, useState } from 'react';
import {
  ActivityIndicator,
  Pressable,
  RefreshControl,
  ScrollView,
  StyleSheet,
  Text,
  View,
} from 'react-native';
import { Ionicons } from '@expo/vector-icons';
import { useApp } from '../context/AppContext';
import { hapticLight, speakZh } from '../services/native';
import { rhesTone } from '../theme';
import type { WorkerTask } from '../types';

export function TasksScreen() {
  const {
    theme,
    settings,
    updateSettings,
    loading,
    connected,
    errorMessage,
    planStatus,
    workerCount,
    visibleTasks,
    currentTask,
    depot,
    environment,
    refreshData,
    markTaskStatus,
    setRouteTargets,
    setSosModalOpen,
    setActiveTab,
    latestAlert,
  } = useApp();

  const [busyTaskId, setBusyTaskId] = useState<string | null>(null);

  const completedCount = useMemo(
    () => visibleTasks.filter((t) => t.executionStatus === 'COMPLETED').length,
    [visibleTasks]
  );

  const progressPct =
    visibleTasks.length > 0 ? Math.round((completedCount / visibleTasks.length) * 100) : 0;

  const envTone = rhesTone(environment.meanRhes);

  const handleStatusAction = async (task: WorkerTask) => {
    const nextStatus = task.executionStatus === 'IN_PROGRESS' ? 'COMPLETED' : 'IN_PROGRESS';
    setBusyTaskId(task.id);
    try {
      await markTaskStatus(task, nextStatus);
    } finally {
      setBusyTaskId(null);
    }
  };

  const handleGoNav = (task: WorkerTask) => {
    const idx = visibleTasks.findIndex((t) => t.id === task.id);
    const origin =
      idx > 0 && visibleTasks[idx - 1]?.location?.resolved ? visibleTasks[idx - 1].location : depot;
    setRouteTargets(origin, task.location, true);
  };

  const handleSpeakTask = (task: WorkerTask) => {
    hapticLight();
    speakZh(
      `第${task.planOrder}站，${task.roadName}，计划时间${task.start}至${task.end}，预计作业${task.durationMinutes}分钟。`
    );
  };

  return (
    <ScrollView
      style={[styles.container, { backgroundColor: theme.bg }]}
      contentContainerStyle={styles.content}
      refreshControl={
        <RefreshControl
          refreshing={loading}
          onRefresh={() => refreshData(false)}
          tintColor={theme.primary}
          colors={[theme.primary]}
        />
      }
    >
      {/* Top Weather + Quick Action Strip */}
      <View style={[styles.envCard, { backgroundColor: theme.card, borderColor: theme.border }]}>
        <View style={styles.envRow}>
          <View style={styles.envMetrics}>
            <Text style={[styles.tempText, { color: theme.text, fontSize: 28 * theme.fontScale }]}>
              {environment.temperatureC != null ? `${environment.temperatureC.toFixed(1)}°C` : '—'}
            </Text>
            <View style={styles.envTags}>
              <View style={[styles.pill, { backgroundColor: envTone.bg }]}>
                <Text style={[styles.pillText, { color: envTone.color }]}>{envTone.label}</Text>
              </View>
              <Text style={[styles.envMeta, { color: theme.textMuted }]}>
                {environment.modeLabel} · {environment.observedAt}
              </Text>
            </View>
          </View>

          <View style={styles.topActions}>
            <Pressable
              onPress={() => {
                hapticLight();
                updateSettings({ voiceEnabled: !settings.voiceEnabled });
              }}
              style={[
                styles.iconPill,
                {
                  backgroundColor: settings.voiceEnabled ? theme.primaryBg : theme.cardAlt,
                  borderColor: settings.voiceEnabled ? theme.primaryBorder : theme.borderStrong,
                },
              ]}
            >
              <Ionicons
                name={settings.voiceEnabled ? 'volume-high' : 'volume-mute'}
                size={16}
                color={settings.voiceEnabled ? theme.primary : theme.textMuted}
              />
              <Text
                style={[
                  styles.iconPillText,
                  { color: settings.voiceEnabled ? theme.primary : theme.textMuted },
                ]}
              >
                {settings.voiceEnabled ? '语音开' : '静音'}
              </Text>
            </Pressable>

            <Pressable
              onPress={() => {
                hapticLight();
                setSosModalOpen(true);
              }}
              style={[
                styles.sosBtn,
                { backgroundColor: theme.dangerBg, borderColor: theme.dangerBorder },
              ]}
            >
              <Ionicons name="alert-circle" size={16} color={theme.danger} />
              <Text style={[styles.sosBtnText, { color: theme.danger }]}>高温求助</Text>
            </Pressable>
          </View>
        </View>

        {/* Multi-worker switcher when crew > 1 */}
        {workerCount > 1 && (
          <View style={[styles.crewRow, { borderTopColor: theme.border }]}>
            <Text style={[styles.crewLabel, { color: theme.textMuted }]}>当前队员</Text>
            <View style={styles.crewChips}>
              {Array.from({ length: workerCount }, (_, i) => i + 1).map((wid) => {
                const active = settings.workerId === wid;
                return (
                  <Pressable
                    key={wid}
                    onPress={() => {
                      hapticLight();
                      updateSettings({ workerId: wid });
                    }}
                    style={[
                      styles.crewChip,
                      {
                        backgroundColor: active ? theme.primary : theme.cardAlt,
                        borderColor: active ? theme.primary : theme.borderStrong,
                      },
                    ]}
                  >
                    <Text style={{ color: active ? '#ffffff' : theme.textSecondary, fontSize: 12, fontWeight: '600' }}>
                      {wid}号队员
                    </Text>
                  </Pressable>
                );
              })}
            </View>
          </View>
        )}
      </View>

      {/* Active SOS Notice if any */}
      {latestAlert && (
        <Pressable
          onPress={() => setSosModalOpen(true)}
          style={[
            styles.alertBanner,
            {
              backgroundColor:
                latestAlert.status === 'RESOLVED' ? theme.successBg : theme.dangerBg,
              borderColor:
                latestAlert.status === 'RESOLVED' ? theme.success : theme.dangerBorder,
            },
          ]}
        >
          <Ionicons
            name={latestAlert.status === 'RESOLVED' ? 'checkmark-circle' : 'warning'}
            size={18}
            color={latestAlert.status === 'RESOLVED' ? theme.success : theme.danger}
          />
          <Text
            style={[
              styles.alertBannerText,
              { color: latestAlert.status === 'RESOLVED' ? theme.success : theme.danger },
            ]}
            numberOfLines={1}
          >
            {latestAlert.status === 'RESOLVED'
              ? '主管已接单重排剩余任务，请安心休整'
              : `求助已上报（${latestAlert.symptom}）· 点击前往最近驿站`}
          </Text>
          <Ionicons
            name="chevron-forward"
            size={16}
            color={latestAlert.status === 'RESOLVED' ? theme.success : theme.danger}
          />
        </Pressable>
      )}

      {/* Offline / Connection error banner */}
      {!connected && errorMessage ? (
        <View style={[styles.emptyCard, { backgroundColor: theme.card, borderColor: theme.dangerBorder }]}>
          <Ionicons name="cloud-offline-outline" size={34} color={theme.danger} />
          <Text style={[styles.emptyTitle, { color: theme.text }]}>未连接到调度服务</Text>
          <Text style={[styles.emptySub, { color: theme.textSecondary }]}>{errorMessage}</Text>
          <View style={styles.emptyActions}>
            <Pressable
              onPress={() => refreshData(false)}
              style={[styles.btnPrimary, { backgroundColor: theme.primary }]}
            >
              <Text style={styles.btnPrimaryText}>重试连接</Text>
            </Pressable>
            <Pressable
              onPress={() => setActiveTab('settings')}
              style={[styles.btnGhost, { borderColor: theme.borderStrong }]}
            >
              <Text style={[styles.btnGhostText, { color: theme.text }]}>配置地址</Text>
            </Pressable>
          </View>
        </View>
      ) : visibleTasks.length === 0 || planStatus !== 'CONFIRMED' ? (
        <View style={[styles.emptyCard, { backgroundColor: theme.card, borderColor: theme.border }]}>
          <Ionicons name="clipboard-outline" size={36} color={theme.primary} />
          <Text style={[styles.emptyTitle, { color: theme.text, fontSize: 16 * theme.fontScale }]}>
            {visibleTasks.length === 0 ? '等待主管创建今日任务' : '排班尚未下发'}
          </Text>
          <Text style={[styles.emptySub, { color: theme.textMuted }]}>
            {visibleTasks.length === 0
              ? '主管在调度台选定巡检道路并确认下发后，任务将自动推送到本机。'
              : `当前有 ${visibleTasks.length} 项待排任务，待主管确认下发后自动同步路线。`}
          </Text>
          <Pressable
            onPress={() => refreshData(false)}
            style={[styles.btnPrimary, { backgroundColor: theme.primary }]}
          >
            <Ionicons name="refresh" size={16} color="#ffffff" />
            <Text style={styles.btnPrimaryText}>刷新任务</Text>
          </Pressable>
        </View>
      ) : (
        <>
          {/* Current Actionable Task Hero Card */}
          {currentTask && (
            <View
              style={[
                styles.heroCard,
                {
                  backgroundColor: theme.card,
                  borderColor: theme.isSunlight ? theme.primary : theme.primaryBorder,
                },
              ]}
            >
              <View style={styles.heroTop}>
                <View style={styles.heroOrderWrap}>
                  <View style={[styles.orderBadge, { backgroundColor: theme.primary }]}>
                    <Text style={styles.orderBadgeText}>第 {currentTask.planOrder} 站</Text>
                  </View>
                  <View
                    style={[
                      styles.statusTag,
                      {
                        backgroundColor:
                          currentTask.executionStatus === 'COMPLETED'
                            ? theme.successBg
                            : currentTask.executionStatus === 'IN_PROGRESS'
                            ? theme.primaryBg
                            : theme.cardAlt,
                      },
                    ]}
                  >
                    <Text
                      style={{
                        fontSize: 12,
                        fontWeight: '600',
                        color:
                          currentTask.executionStatus === 'COMPLETED'
                            ? theme.success
                            : currentTask.executionStatus === 'IN_PROGRESS'
                            ? theme.primary
                            : theme.textSecondary,
                      }}
                    >
                      {currentTask.executionStatus === 'COMPLETED'
                        ? '已完单'
                        : currentTask.executionStatus === 'IN_PROGRESS'
                        ? '巡检中'
                        : '下一站待办'}
                    </Text>
                  </View>
                </View>

                <Pressable
                  onPress={() => handleSpeakTask(currentTask)}
                  style={[styles.speakMiniBtn, { backgroundColor: theme.cardAlt, borderColor: theme.borderStrong }]}
                >
                  <Ionicons name="volume-medium-outline" size={15} color={theme.primary} />
                  <Text style={{ fontSize: 12, fontWeight: '600', color: theme.primary }}>播报</Text>
                </Pressable>
              </View>

              <Text style={[styles.heroTitle, { color: theme.text, fontSize: 22 * theme.fontScale }]}>
                {currentTask.roadName}
              </Text>

              <View style={styles.heroMetaRow}>
                <View style={styles.metaItem}>
                  <Ionicons name="time-outline" size={15} color={theme.textMuted} />
                  <Text style={[styles.metaText, { color: theme.textSecondary, fontSize: 13 * theme.fontScale }]}>
                    {currentTask.start} – {currentTask.end}
                  </Text>
                </View>
                <View style={styles.metaItem}>
                  <Ionicons name="hourglass-outline" size={15} color={theme.textMuted} />
                  <Text style={[styles.metaText, { color: theme.textSecondary, fontSize: 13 * theme.fontScale }]}>
                    约 {currentTask.durationMinutes} 分钟
                  </Text>
                </View>
              </View>

              <View style={styles.heroBtnRow}>
                {currentTask.executionStatus !== 'COMPLETED' && (
                  <Pressable
                    disabled={busyTaskId === currentTask.id}
                    onPress={() => handleStatusAction(currentTask)}
                    style={[
                      styles.btnPrimary,
                      {
                        flex: 1.2,
                        backgroundColor:
                          currentTask.executionStatus === 'IN_PROGRESS'
                            ? theme.success
                            : theme.primary,
                      },
                    ]}
                  >
                    {busyTaskId === currentTask.id ? (
                      <ActivityIndicator size="small" color="#ffffff" />
                    ) : (
                      <>
                        <Ionicons
                          name={
                            currentTask.executionStatus === 'IN_PROGRESS'
                              ? 'checkmark-circle'
                              : 'play-circle'
                          }
                          size={18}
                          color="#ffffff"
                        />
                        <Text style={[styles.btnPrimaryText, { fontSize: 15 * theme.fontScale }]}>
                          {currentTask.executionStatus === 'IN_PROGRESS' ? '完成本站' : '开始巡检'}
                        </Text>
                      </>
                    )}
                  </Pressable>
                )}

                <Pressable
                  onPress={() => handleGoNav(currentTask)}
                  style={[
                    styles.btnGhost,
                    {
                      flex: 1,
                      backgroundColor: theme.primaryBg,
                      borderColor: theme.primaryBorder,
                    },
                  ]}
                >
                  <Ionicons name="navigate" size={16} color={theme.primary} />
                  <Text
                    style={[
                      styles.btnGhostText,
                      { color: theme.primary, fontSize: 14 * theme.fontScale },
                    ]}
                  >
                    避晒导航
                  </Text>
                </Pressable>
              </View>
            </View>
          )}

          {/* Queue & Progress Card */}
          <View style={[styles.queueCard, { backgroundColor: theme.card, borderColor: theme.border }]}>
            <View style={styles.queueHead}>
              <Text style={[styles.queueTitle, { color: theme.text, fontSize: 15 * theme.fontScale }]}>
                今日巡检队列
              </Text>
              <Text style={[styles.queueProgress, { color: theme.primary }]}>
                已完成 {completedCount} / {visibleTasks.length}（{progressPct}%）
              </Text>
            </View>

            <View style={[styles.progressTrack, { backgroundColor: theme.border }]}>
              <View
                style={[
                  styles.progressFill,
                  { backgroundColor: theme.success, width: `${progressPct}%` },
                ]}
              />
            </View>

            <View style={styles.timelineList}>
              {visibleTasks.map((task, idx) => {
                const isCurrent = currentTask?.id === task.id;
                const isDone = task.executionStatus === 'COMPLETED';
                const isDoing = task.executionStatus === 'IN_PROGRESS';
                return (
                  <Pressable
                    key={task.id}
                    onPress={() => handleGoNav(task)}
                    style={[
                      styles.taskRow,
                      {
                        borderBottomColor: theme.border,
                        borderBottomWidth: idx === visibleTasks.length - 1 ? 0 : 1,
                        backgroundColor: isCurrent ? theme.cardAlt : 'transparent',
                      },
                    ]}
                  >
                    <View
                      style={[
                        styles.stepCircle,
                        {
                          backgroundColor: isDone
                            ? theme.success
                            : isDoing || isCurrent
                            ? theme.primary
                            : theme.cardAlt,
                          borderColor: isDone
                            ? theme.success
                            : isDoing || isCurrent
                            ? theme.primary
                            : theme.borderStrong,
                        },
                      ]}
                    >
                      {isDone ? (
                        <Ionicons name="checkmark" size={14} color="#ffffff" />
                      ) : (
                        <Text
                          style={{
                            fontSize: 12,
                            fontWeight: '700',
                            color: isDoing || isCurrent ? '#ffffff' : theme.textSecondary,
                          }}
                        >
                          {task.planOrder}
                        </Text>
                      )}
                    </View>

                    <View style={styles.taskBody}>
                      <Text
                        style={[
                          styles.taskName,
                          {
                            color: isDone ? theme.textMuted : theme.text,
                            textDecorationLine: isDone ? 'line-through' : 'none',
                            fontSize: 15 * theme.fontScale,
                          },
                        ]}
                      >
                        {task.roadName}
                      </Text>
                      <Text style={[styles.taskSub, { color: theme.textMuted }]}>
                        {task.start}–{task.end} · {task.durationMinutes} 分钟
                      </Text>
                    </View>

                    <Ionicons name="navigate-circle-outline" size={22} color={theme.primary} />
                  </Pressable>
                );
              })}
            </View>
          </View>
        </>
      )}
    </ScrollView>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1 },
  content: { padding: 14, gap: 12, paddingBottom: 28 },
  envCard: {
    borderRadius: 14,
    borderWidth: 1,
    padding: 14,
    gap: 10,
  },
  envRow: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: 10,
  },
  envMetrics: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 10,
  },
  tempText: {
    fontWeight: '800',
    letterSpacing: -0.5,
  },
  envTags: {
    gap: 4,
  },
  pill: {
    alignSelf: 'flex-start',
    paddingHorizontal: 8,
    paddingVertical: 2,
    borderRadius: 999,
  },
  pillText: {
    fontSize: 11,
    fontWeight: '700',
  },
  envMeta: {
    fontSize: 11,
  },
  topActions: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 8,
  },
  iconPill: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 4,
    paddingHorizontal: 10,
    paddingVertical: 7,
    borderRadius: 999,
    borderWidth: 1,
  },
  iconPillText: {
    fontSize: 12,
    fontWeight: '600',
  },
  sosBtn: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 4,
    paddingHorizontal: 10,
    paddingVertical: 7,
    borderRadius: 999,
    borderWidth: 1,
  },
  sosBtnText: {
    fontSize: 12,
    fontWeight: '700',
  },
  crewRow: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    borderTopWidth: 1,
    paddingTop: 10,
  },
  crewLabel: {
    fontSize: 12,
    fontWeight: '500',
  },
  crewChips: {
    flexDirection: 'row',
    gap: 6,
  },
  crewChip: {
    paddingHorizontal: 10,
    paddingVertical: 5,
    borderRadius: 999,
    borderWidth: 1,
  },
  alertBanner: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 8,
    paddingHorizontal: 12,
    paddingVertical: 10,
    borderRadius: 12,
    borderWidth: 1,
  },
  alertBannerText: {
    flex: 1,
    fontSize: 13,
    fontWeight: '700',
  },
  emptyCard: {
    borderRadius: 16,
    borderWidth: 1,
    padding: 28,
    alignItems: 'center',
    gap: 10,
  },
  emptyTitle: {
    fontSize: 16,
    fontWeight: '700',
  },
  emptySub: {
    fontSize: 13,
    textAlign: 'center',
    lineHeight: 20,
  },
  emptyActions: {
    flexDirection: 'row',
    gap: 10,
    marginTop: 6,
  },
  heroCard: {
    borderRadius: 16,
    borderWidth: 1.5,
    padding: 16,
    gap: 12,
  },
  heroTop: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
  },
  heroOrderWrap: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 8,
  },
  orderBadge: {
    paddingHorizontal: 10,
    paddingVertical: 4,
    borderRadius: 999,
  },
  orderBadgeText: {
    color: '#ffffff',
    fontSize: 12,
    fontWeight: '700',
  },
  statusTag: {
    paddingHorizontal: 8,
    paddingVertical: 4,
    borderRadius: 6,
  },
  speakMiniBtn: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 4,
    paddingHorizontal: 10,
    paddingVertical: 5,
    borderRadius: 999,
    borderWidth: 1,
  },
  heroTitle: {
    fontWeight: '800',
    letterSpacing: -0.3,
  },
  heroMetaRow: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 16,
  },
  metaItem: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 5,
  },
  metaText: {
    fontWeight: '500',
  },
  heroBtnRow: {
    flexDirection: 'row',
    gap: 10,
    marginTop: 4,
  },
  btnPrimary: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    gap: 6,
    paddingVertical: 12,
    paddingHorizontal: 16,
    borderRadius: 10,
  },
  btnPrimaryText: {
    color: '#ffffff',
    fontSize: 14,
    fontWeight: '700',
  },
  btnGhost: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    gap: 6,
    paddingVertical: 12,
    paddingHorizontal: 14,
    borderRadius: 10,
    borderWidth: 1,
  },
  btnGhostText: {
    fontSize: 14,
    fontWeight: '700',
  },
  queueCard: {
    borderRadius: 14,
    borderWidth: 1,
    padding: 14,
    gap: 10,
  },
  queueHead: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
  },
  queueTitle: {
    fontWeight: '700',
  },
  queueProgress: {
    fontSize: 12,
    fontWeight: '700',
  },
  progressTrack: {
    height: 6,
    borderRadius: 999,
    overflow: 'hidden',
  },
  progressFill: {
    height: '100%',
    borderRadius: 999,
  },
  timelineList: {
    marginTop: 2,
  },
  taskRow: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 12,
    paddingVertical: 12,
    paddingHorizontal: 6,
    borderRadius: 8,
  },
  stepCircle: {
    width: 26,
    height: 26,
    borderRadius: 13,
    borderWidth: 1.5,
    alignItems: 'center',
    justifyContent: 'center',
  },
  taskBody: {
    flex: 1,
    gap: 2,
  },
  taskName: {
    fontWeight: '600',
  },
  taskSub: {
    fontSize: 12,
  },
});
