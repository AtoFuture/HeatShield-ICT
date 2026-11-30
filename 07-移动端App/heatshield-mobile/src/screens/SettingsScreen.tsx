import React, { useState } from 'react';
import {
  ActivityIndicator,
  Platform,
  Pressable,
  ScrollView,
  StyleSheet,
  Switch,
  Text,
  TextInput,
  View,
} from 'react-native';
import { Ionicons } from '@expo/vector-icons';
import { useApp } from '../context/AppContext';
import { normalizeBaseUrl, pingServer } from '../services/api';
import { hapticLight, hapticSuccess, hapticWarning, speakZh } from '../services/native';

export function SettingsScreen() {
  const { theme, settings, updateSettings, connected, refreshData, showToast } = useApp();
  const [urlInput, setUrlInput] = useState(settings.serverUrl);
  const [testing, setTesting] = useState(false);
  const [pingNote, setPingNote] = useState<string | null>(null);

  const handleSaveAndTest = async () => {
    const clean = normalizeBaseUrl(urlInput);
    setUrlInput(clean);
    setTesting(true);
    setPingNote(null);
    try {
      const res = await pingServer(clean);
      await updateSettings({ serverUrl: clean });
      setPingNote(`连接正常 · 延迟 ${res.latencyMs}ms`);
      hapticSuccess();
      showToast('服务器已保存并连通');
      await refreshData(true);
    } catch (err: any) {
      hapticWarning();
      setPingNote(err?.message || '连接失败');
    } finally {
      setTesting(false);
    }
  };

  return (
    <ScrollView
      style={[styles.container, { backgroundColor: theme.bg }]}
      contentContainerStyle={styles.content}
      keyboardShouldPersistTaps="handled"
    >
      {/* Server connection card */}
      <View style={[styles.card, { backgroundColor: theme.card, borderColor: theme.border }]}>
        <View style={styles.headRow}>
          <Ionicons name="server-outline" size={19} color={theme.primary} />
          <Text style={[styles.cardTitle, { color: theme.text, fontSize: 15 * theme.fontScale }]}>
            调度服务地址
          </Text>
          <View
            style={[
              styles.connDot,
              { backgroundColor: connected ? theme.success : theme.danger },
            ]}
          />
        </View>

        <TextInput
          value={urlInput}
          onChangeText={setUrlInput}
          autoCapitalize="none"
          autoCorrect={false}
          keyboardType="url"
          placeholder="http://192.168.x.x:18176"
          placeholderTextColor={theme.textMuted}
          style={[
            styles.input,
            {
              color: theme.text,
              backgroundColor: theme.cardAlt,
              borderColor: theme.borderStrong,
            },
          ]}
        />

        <Pressable
          disabled={testing}
          onPress={handleSaveAndTest}
          style={[styles.saveBtn, { backgroundColor: theme.primary }]}
        >
          {testing ? (
            <ActivityIndicator size="small" color="#ffffff" />
          ) : (
            <Text style={styles.saveBtnText}>保存并测试连接</Text>
          )}
        </Pressable>

        {pingNote ? (
          <Text
            style={[
              styles.pingNote,
              { color: pingNote.includes('正常') ? theme.success : theme.danger },
            ]}
          >
            {pingNote}
          </Text>
        ) : null}
      </View>

      {/* Worker Identity Card */}
      <View style={[styles.card, { backgroundColor: theme.card, borderColor: theme.border }]}>
        <View style={styles.headRow}>
          <Ionicons name="person-outline" size={19} color={theme.primary} />
          <Text style={[styles.cardTitle, { color: theme.text, fontSize: 15 * theme.fontScale }]}>
            队员身份
          </Text>
        </View>

        <View style={styles.workerRow}>
          {[1, 2, 3].map((wid) => {
            const active = settings.workerId === wid;
            return (
              <Pressable
                key={wid}
                onPress={() => {
                  hapticLight();
                  updateSettings({ workerId: wid });
                  showToast(`已切换为 ${wid}号队员`);
                }}
                style={[
                  styles.workerBtn,
                  {
                    backgroundColor: active ? theme.primary : theme.cardAlt,
                    borderColor: active ? theme.primary : theme.borderStrong,
                  },
                ]}
              >
                <Text
                  style={{
                    color: active ? '#ffffff' : theme.text,
                    fontWeight: '700',
                    fontSize: 14,
                  }}
                >
                  {wid}号队员
                </Text>
              </Pressable>
            );
          })}
        </View>
      </View>

      {/* Field Accessibility Preferences */}
      <View style={[styles.card, { backgroundColor: theme.card, borderColor: theme.border }]}>
        <View style={styles.toggleRow}>
          <View style={styles.toggleText}>
            <Text style={[styles.toggleTitle, { color: theme.text, fontSize: 15 * theme.fontScale }]}>
              户外烈日强光模式
            </Text>
            <Text style={[styles.toggleSub, { color: theme.textMuted }]}>
              高对比边框与放大字号，强光下更清晰
            </Text>
          </View>
          <Switch
            value={settings.sunlightMode}
            onValueChange={(val) => {
              hapticLight();
              updateSettings({ sunlightMode: val });
            }}
            trackColor={{ false: '#d9d9d9', true: theme.primary }}
            thumbColor="#ffffff"
          />
        </View>

        <View style={[styles.divider, { backgroundColor: theme.border }]} />

        <View style={styles.toggleRow}>
          <View style={styles.toggleText}>
            <Text style={[styles.toggleTitle, { color: theme.text, fontSize: 15 * theme.fontScale }]}>
              离线中文语音播报
            </Text>
            <Text style={[styles.toggleSub, { color: theme.textMuted }]}>
              派单、路线与求助响应自动语音提醒
            </Text>
          </View>
          <Switch
            value={settings.voiceEnabled}
            onValueChange={(val) => {
              hapticLight();
              updateSettings({ voiceEnabled: val });
            }}
            trackColor={{ false: '#d9d9d9', true: theme.primary }}
            thumbColor="#ffffff"
          />
        </View>

        <Pressable
          onPress={() => {
            hapticLight();
            speakZh('HeatShield 避晒巡检语音播报正常，祝您作业顺利，注意防暑降温。');
          }}
          style={[styles.testVoiceBtn, { backgroundColor: theme.primaryBg, borderColor: theme.primaryBorder }]}
        >
          <Ionicons name="volume-high-outline" size={16} color={theme.primary} />
          <Text style={{ color: theme.primary, fontSize: 13, fontWeight: '700' }}>试听语音播报</Text>
        </Pressable>
      </View>

      {/* App Info Footer */}
      <Text style={[styles.footer, { color: theme.textMuted }]}>
        HeatShield Mobile v1.0.0 · {Platform.OS.toUpperCase()} 原生端
      </Text>
    </ScrollView>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1 },
  content: { padding: 14, gap: 12, paddingBottom: 28 },
  card: {
    borderRadius: 14,
    borderWidth: 1,
    padding: 15,
    gap: 12,
  },
  headRow: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 8,
  },
  cardTitle: {
    flex: 1,
    fontWeight: '700',
  },
  connDot: {
    width: 10,
    height: 10,
    borderRadius: 5,
  },
  input: {
    borderRadius: 10,
    borderWidth: 1,
    paddingHorizontal: 12,
    paddingVertical: 11,
    fontSize: 14,
  },
  saveBtn: {
    paddingVertical: 12,
    borderRadius: 10,
    alignItems: 'center',
  },
  saveBtnText: {
    color: '#ffffff',
    fontSize: 14,
    fontWeight: '700',
  },
  pingNote: {
    fontSize: 13,
    fontWeight: '600',
  },
  workerRow: {
    flexDirection: 'row',
    gap: 10,
  },
  workerBtn: {
    flex: 1,
    paddingVertical: 11,
    borderRadius: 10,
    borderWidth: 1,
    alignItems: 'center',
  },
  toggleRow: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: 12,
  },
  toggleText: {
    flex: 1,
    gap: 2,
  },
  toggleTitle: {
    fontWeight: '700',
  },
  toggleSub: {
    fontSize: 12,
  },
  divider: {
    height: 1,
  },
  testVoiceBtn: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    gap: 6,
    paddingVertical: 10,
    borderRadius: 10,
    borderWidth: 1,
  },
  footer: {
    textAlign: 'center',
    fontSize: 12,
    marginTop: 4,
  },
});
