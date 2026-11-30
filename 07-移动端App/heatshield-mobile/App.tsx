import React from 'react';
import { Pressable, StyleSheet, Text, View } from 'react-native';
import { StatusBar } from 'expo-status-bar';
import { Ionicons } from '@expo/vector-icons';
import { SafeAreaProvider, useSafeAreaInsets } from 'react-native-safe-area-context';
import { AppProvider, useApp } from './src/context/AppContext';
import { SosModal } from './src/components/SosModal';
import { TasksScreen } from './src/screens/TasksScreen';
import { MapScreen } from './src/screens/MapScreen';
import { SafetyScreen } from './src/screens/SafetyScreen';
import { SettingsScreen } from './src/screens/SettingsScreen';
import { hapticLight } from './src/services/native';
import type { TabKey } from './src/types';

const TABS: Array<{
  key: TabKey;
  label: string;
  icon: keyof typeof Ionicons.glyphMap;
  activeIcon: keyof typeof Ionicons.glyphMap;
}> = [
  { key: 'tasks', label: '今日任务', icon: 'clipboard-outline', activeIcon: 'clipboard' },
  { key: 'map', label: '避晒导航', icon: 'map-outline', activeIcon: 'map' },
  { key: 'safety', label: '防暑求助', icon: 'medkit-outline', activeIcon: 'medkit' },
  { key: 'settings', label: '连接设置', icon: 'settings-outline', activeIcon: 'settings' },
];

const TITLES: Record<TabKey, string> = {
  tasks: 'HeatShield 避晒巡检',
  map: '避晒路线导航',
  safety: '高温应急与防暑速查',
  settings: '连接与作业偏好',
};

function MainShell() {
  const insets = useSafeAreaInsets();
  const { theme, activeTab, setActiveTab, connected, toastText, latestAlert } = useApp();

  return (
    <View style={[styles.root, { backgroundColor: theme.bg }]}>
      <StatusBar style="dark" />

      {/* Top Native Header with SafeArea */}
      <View
        style={[
          styles.header,
          {
            paddingTop: Math.max(insets.top, 12) + 6,
            backgroundColor: theme.card,
            borderBottomColor: theme.border,
          },
        ]}
      >
        <View style={styles.brandRow}>
          <View style={[styles.brandBadge, { backgroundColor: theme.primary }]}>
            <Ionicons name="shield-checkmark" size={16} color="#ffffff" />
          </View>
          <Text style={[styles.headerTitle, { color: theme.text }]}>
            {TITLES[activeTab]}
          </Text>
        </View>

        <View style={styles.statusChip}>
          <View
            style={[
              styles.statusDot,
              { backgroundColor: connected ? theme.success : theme.danger },
            ]}
          />
          <Text style={[styles.statusText, { color: theme.textMuted }]}>
            {connected ? '已联机' : '未连接'}
          </Text>
        </View>
      </View>

      {/* Active Screen */}
      <View style={styles.body}>
        {activeTab === 'tasks' && <TasksScreen />}
        {activeTab === 'map' && <MapScreen />}
        {activeTab === 'safety' && <SafetyScreen />}
        {activeTab === 'settings' && <SettingsScreen />}
      </View>

      {/* Floating Toast */}
      {toastText ? (
        <View
          pointerEvents="none"
          style={[
            styles.toast,
            { bottom: Math.max(insets.bottom, 8) + 68 },
          ]}
        >
          <Text style={styles.toastText}>{toastText}</Text>
        </View>
      ) : null}

      {/* Bottom Native Tab Bar */}
      <View
        style={[
          styles.tabBar,
          {
            paddingBottom: Math.max(insets.bottom, 8),
            backgroundColor: theme.tabBg,
            borderTopColor: theme.border,
          },
        ]}
      >
        {TABS.map((tab) => {
          const active = activeTab === tab.key;
          const showBadge =
            tab.key === 'safety' && latestAlert && latestAlert.status !== 'RESOLVED';
          return (
            <Pressable
              key={tab.key}
              onPress={() => {
                if (activeTab !== tab.key) {
                  hapticLight();
                  setActiveTab(tab.key);
                }
              }}
              style={styles.tabItem}
            >
              <View style={styles.iconWrap}>
                <Ionicons
                  name={active ? tab.activeIcon : tab.icon}
                  size={22}
                  color={active ? theme.primary : theme.textMuted}
                />
                {showBadge ? <View style={[styles.redDot, { backgroundColor: theme.danger }]} /> : null}
              </View>
              <Text
                style={[
                  styles.tabLabel,
                  {
                    color: active ? theme.primary : theme.textMuted,
                    fontWeight: active ? '700' : '500',
                  },
                ]}
              >
                {tab.label}
              </Text>
            </Pressable>
          );
        })}
      </View>

      <SosModal />
    </View>
  );
}

export default function App() {
  return (
    <SafeAreaProvider>
      <AppProvider>
        <MainShell />
      </AppProvider>
    </SafeAreaProvider>
  );
}

const styles = StyleSheet.create({
  root: { flex: 1 },
  header: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    paddingHorizontal: 16,
    paddingBottom: 12,
    borderBottomWidth: 1,
  },
  brandRow: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 8,
  },
  brandBadge: {
    width: 28,
    height: 28,
    borderRadius: 8,
    alignItems: 'center',
    justifyContent: 'center',
  },
  headerTitle: {
    fontSize: 17,
    fontWeight: '700',
    letterSpacing: -0.2,
  },
  statusChip: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 5,
  },
  statusDot: {
    width: 8,
    height: 8,
    borderRadius: 4,
  },
  statusText: {
    fontSize: 12,
    fontWeight: '600',
  },
  body: {
    flex: 1,
  },
  toast: {
    position: 'absolute',
    left: 20,
    right: 20,
    backgroundColor: 'rgba(15, 23, 42, 0.92)',
    paddingVertical: 11,
    paddingHorizontal: 16,
    borderRadius: 12,
    alignItems: 'center',
  },
  toastText: {
    color: '#ffffff',
    fontSize: 13,
    fontWeight: '600',
    textAlign: 'center',
  },
  tabBar: {
    flexDirection: 'row',
    borderTopWidth: 1,
    paddingTop: 8,
  },
  tabItem: {
    flex: 1,
    alignItems: 'center',
    justifyContent: 'center',
    gap: 3,
  },
  iconWrap: {
    position: 'relative',
  },
  redDot: {
    position: 'absolute',
    top: -1,
    right: -4,
    width: 8,
    height: 8,
    borderRadius: 4,
  },
  tabLabel: {
    fontSize: 11,
  },
});
