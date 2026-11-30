import React, { useState } from 'react';
import {
  ActivityIndicator,
  Modal,
  Pressable,
  StyleSheet,
  Text,
  View,
} from 'react-native';
import { Ionicons } from '@expo/vector-icons';
import { useApp } from '../context/AppContext';
import { submitFieldDistress } from '../services/api';
import { getDeviceLocation, hapticWarning, speakZh } from '../services/native';

const SYMPTOMS = [
  { key: '头晕乏力', icon: 'medical-outline' as const },
  { key: '大量出汗口渴', icon: 'water-outline' as const },
  { key: '恶心心悸', icon: 'heart-dislike-outline' as const },
];

export function SosModal() {
  const {
    theme,
    settings,
    sosModalOpen,
    setSosModalOpen,
    currentTask,
    depot,
    scenarioId,
    latestAlert,
    setLatestAlert,
    navigateToStation,
    showToast,
  } = useApp();

  const [submitting, setSubmitting] = useState(false);
  const [selectedSymptom, setSelectedSymptom] = useState('头晕乏力');

  const handleSubmit = async (symptom: string) => {
    setSelectedSymptom(symptom);
    setSubmitting(true);
    hapticWarning();
    try {
      const gps = await getDeviceLocation();
      const lon = gps?.lon ?? currentTask?.location?.longitude ?? depot.longitude;
      const lat = gps?.lat ?? currentTask?.location?.latitude ?? depot.latitude;
      const res = await submitFieldDistress(settings.serverUrl, {
        worker_id: settings.workerId,
        worker_label: `${settings.workerId}号队员`,
        task_id: currentTask?.id || null,
        task_title: currentTask?.roadName || '当前巡检点',
        road_name: currentTask?.roadName || '4号大街',
        lon,
        lat,
        symptom,
        scenario_id: scenarioId,
      });
      setLatestAlert(res.alert);
      showToast('已上报调度台并定位最近爱心驿站');
      if (settings.voiceEnabled) {
        const stTitle = res.nearest_station?.title || '附近爱心驿站';
        speakZh(`已通知主管安排替班，最近的${stTitle}已为您标出，请立即前往阴凉处休息补水。`);
      }
    } catch (err: any) {
      showToast(err?.message || '上报失败，请检查网络连接');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      visible={sosModalOpen}
      transparent
      animationType="slide"
      onRequestClose={() => setSosModalOpen(false)}
    >
      <View style={styles.backdrop}>
        <View style={[styles.sheet, { backgroundColor: theme.card, borderColor: theme.dangerBorder }]}>
          <View style={styles.head}>
            <View style={styles.headLeft}>
              <Ionicons name="alert-circle" size={22} color={theme.danger} />
              <Text style={[styles.title, { color: theme.text, fontSize: 17 * theme.fontScale }]}>
                高温不适求助
              </Text>
            </View>
            <Pressable
              onPress={() => setSosModalOpen(false)}
              hitSlop={12}
              style={styles.closeBtn}
            >
              <Ionicons name="close" size={22} color={theme.textMuted} />
            </Pressable>
          </View>

          <Text style={[styles.desc, { color: theme.textSecondary }]}>
            点击症状立即通知主管，并自动查找最近城管爱心驿站：
          </Text>

          <View style={styles.symptomList}>
            {SYMPTOMS.map((item) => {
              const active = selectedSymptom === item.key && submitting;
              return (
                <Pressable
                  key={item.key}
                  disabled={submitting}
                  onPress={() => handleSubmit(item.key)}
                  style={({ pressed }) => [
                    styles.symptomBtn,
                    {
                      backgroundColor: pressed ? theme.danger : theme.dangerBg,
                      borderColor: theme.dangerBorder,
                    },
                  ]}
                >
                  <Ionicons name={item.icon} size={20} color={theme.danger} />
                  <Text style={[styles.symptomText, { color: theme.danger, fontSize: 15 * theme.fontScale }]}>
                    {item.key}
                  </Text>
                  {active ? (
                    <ActivityIndicator size="small" color={theme.danger} />
                  ) : (
                    <Ionicons name="chevron-forward" size={18} color={theme.danger} />
                  )}
                </Pressable>
              );
            })}
          </View>

          {latestAlert && (
            <View
              style={[
                styles.resultBox,
                {
                  backgroundColor:
                    latestAlert.status === 'RESOLVED' ? theme.successBg : theme.primaryBg,
                  borderColor:
                    latestAlert.status === 'RESOLVED' ? theme.success : theme.primaryBorder,
                },
              ]}
            >
              <Text
                style={[
                  styles.resultHead,
                  {
                    color: latestAlert.status === 'RESOLVED' ? theme.success : theme.primary,
                  },
                ]}
              >
                {latestAlert.status === 'RESOLVED'
                  ? '主管已接单并重排剩余任务，请安心休整'
                  : `已上报调度台（${latestAlert.created_at_local} · ${latestAlert.symptom}）`}
              </Text>
              {latestAlert.nearest_station ? (
                <>
                  <Text style={[styles.stationTitle, { color: theme.text }]}>
                    最近驿站：{latestAlert.nearest_station.title}
                    {latestAlert.nearest_station.distance_m != null
                      ? `（约 ${Math.round(latestAlert.nearest_station.distance_m)} 米）`
                      : ''}
                  </Text>
                  <Pressable
                    onPress={() => navigateToStation(latestAlert.nearest_station!)}
                    style={[styles.navBtn, { backgroundColor: theme.primary }]}
                  >
                    <Ionicons name="navigate" size={16} color="#ffffff" />
                    <Text style={styles.navBtnText}>避晒导航前往该驿站</Text>
                  </Pressable>
                </>
              ) : null}
            </View>
          )}
        </View>
      </View>
    </Modal>
  );
}

const styles = StyleSheet.create({
  backdrop: {
    flex: 1,
    backgroundColor: 'rgba(15, 23, 42, 0.48)',
    justifyContent: 'flex-end',
  },
  sheet: {
    borderTopLeftRadius: 20,
    borderTopRightRadius: 20,
    borderTopWidth: 2,
    padding: 20,
    paddingBottom: 32,
    gap: 14,
  },
  head: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
  },
  headLeft: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 8,
  },
  title: {
    fontWeight: '700',
  },
  closeBtn: {
    padding: 4,
  },
  desc: {
    fontSize: 13,
    lineHeight: 19,
  },
  symptomList: {
    gap: 10,
  },
  symptomBtn: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    paddingVertical: 14,
    paddingHorizontal: 16,
    borderRadius: 12,
    borderWidth: 1,
  },
  symptomText: {
    flex: 1,
    marginLeft: 10,
    fontWeight: '700',
  },
  resultBox: {
    borderRadius: 12,
    borderWidth: 1,
    padding: 14,
    gap: 8,
  },
  resultHead: {
    fontSize: 13,
    fontWeight: '700',
  },
  stationTitle: {
    fontSize: 14,
    fontWeight: '600',
  },
  navBtn: {
    marginTop: 4,
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    gap: 6,
    paddingVertical: 11,
    borderRadius: 10,
  },
  navBtnText: {
    color: '#ffffff',
    fontSize: 14,
    fontWeight: '700',
  },
});
