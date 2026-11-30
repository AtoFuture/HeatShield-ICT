import React, { useState } from 'react';
import {
  ActivityIndicator,
  Pressable,
  ScrollView,
  StyleSheet,
  Text,
  TextInput,
  View,
} from 'react-native';
import { Ionicons } from '@expo/vector-icons';
import { useApp } from '../context/AppContext';
import { queryKnowledge } from '../services/api';
import { hapticLight } from '../services/native';
import type { KnowledgeChunk } from '../types';

const QUICK_TOPICS = ['附近驿站', '中暑急救', '高温限工'];

function briefOneLine(text: string): string {
  const clean = String(text || '')
    .replace(/\s+/g, ' ')
    .replace(/^【[^】]+】\s*/, '')
    .trim();
  const first = clean.split(/[。！？]/)[0] || clean;
  return first.length > 44 ? `${first.slice(0, 44)}…` : first;
}

export function SafetyScreen() {
  const {
    theme,
    settings,
    currentTask,
    depot,
    environment,
    setSosModalOpen,
    latestAlert,
    navigateToStation,
    showToast,
  } = useApp();

  const [queryText, setQueryText] = useState('');
  const [searching, setSearching] = useState(false);
  const [results, setResults] = useState<KnowledgeChunk[]>([]);
  const [hasSearched, setHasSearched] = useState(false);

  const runSearch = async (text: string) => {
    const q = String(text || '').trim();
    if (!q) return;
    hapticLight();
    setQueryText(q);
    setSearching(true);
    setHasSearched(true);
    try {
      const lon = currentTask?.location?.longitude ?? depot.longitude;
      const lat = currentTask?.location?.latitude ?? depot.latitude;
      const res = await queryKnowledge(settings.serverUrl, {
        query: q,
        temperature_c: environment.temperatureC,
        active_road_names: currentTask ? [currentTask.roadName] : [],
        lon,
        lat,
        top_k: 3,
      });
      setResults((res.chunks || []).slice(0, 3));
    } catch (err: any) {
      showToast(err?.message || '查询失败');
    } finally {
      setSearching(false);
    }
  };

  return (
    <ScrollView
      style={[styles.container, { backgroundColor: theme.bg }]}
      contentContainerStyle={styles.content}
      keyboardShouldPersistTaps="handled"
    >
      {/* SOS Emergency Card */}
      <View
        style={[
          styles.sosCard,
          { backgroundColor: theme.card, borderColor: theme.dangerBorder },
        ]}
      >
        <View style={styles.sosHead}>
          <Ionicons name="medkit" size={22} color={theme.danger} />
          <Text style={[styles.sosTitle, { color: theme.text, fontSize: 17 * theme.fontScale }]}>
            现场高温应急求助
          </Text>
        </View>
        <Text style={[styles.sosDesc, { color: theme.textSecondary }]}>
          身体不适时一键上报主管调度台，自动定位最近城管爱心驿站并规划避晒路线。
        </Text>

        <Pressable
          onPress={() => {
            hapticLight();
            setSosModalOpen(true);
          }}
          style={[styles.sosTrigger, { backgroundColor: theme.danger }]}
        >
          <Ionicons name="alert-circle" size={20} color="#ffffff" />
          <Text style={[styles.sosTriggerText, { fontSize: 16 * theme.fontScale }]}>
            发起高温不适求助
          </Text>
        </Pressable>

        {latestAlert?.nearest_station ? (
          <View
            style={[
              styles.stationBox,
              { backgroundColor: theme.primaryBg, borderColor: theme.primaryBorder },
            ]}
          >
            <Text style={[styles.stationName, { color: theme.text }]}>
              最近驿站：{latestAlert.nearest_station.title}
            </Text>
            <Pressable
              onPress={() => navigateToStation(latestAlert.nearest_station!)}
              style={[styles.stationBtn, { backgroundColor: theme.primary }]}
            >
              <Ionicons name="navigate" size={15} color="#ffffff" />
              <Text style={styles.stationBtnText}>立即导航前往</Text>
            </Pressable>
          </View>
        ) : null}
      </View>

      {/* Compact Quick Lookup Card (No jargon, max 3 ultra-concise rows) */}
      <View style={[styles.lookupCard, { backgroundColor: theme.card, borderColor: theme.border }]}>
        <View style={styles.lookupHead}>
          <Ionicons name="search-circle" size={22} color={theme.primary} />
          <Text style={[styles.lookupTitle, { color: theme.text, fontSize: 16 * theme.fontScale }]}>
            防暑速查
          </Text>
        </View>

        <View style={styles.inputRow}>
          <TextInput
            value={queryText}
            onChangeText={setQueryText}
            placeholder="查附近驿站、中暑急救或防暑规定…"
            placeholderTextColor={theme.textMuted}
            returnKeyType="search"
            onSubmitEditing={() => runSearch(queryText)}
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
            onPress={() => runSearch(queryText)}
            style={[styles.searchBtn, { backgroundColor: theme.primary }]}
          >
            <Text style={styles.searchBtnText}>查询</Text>
          </Pressable>
        </View>

        <View style={styles.topicRow}>
          {QUICK_TOPICS.map((topic) => (
            <Pressable
              key={topic}
              onPress={() => runSearch(topic)}
              style={[
                styles.topicChip,
                { backgroundColor: theme.primaryBg, borderColor: theme.primaryBorder },
              ]}
            >
              <Text style={[styles.topicText, { color: theme.primary }]}>{topic}</Text>
            </Pressable>
          ))}
        </View>

        {searching ? (
          <View style={styles.centerRow}>
            <ActivityIndicator size="small" color={theme.primary} />
            <Text style={{ color: theme.textMuted, fontSize: 13 }}>查询中…</Text>
          </View>
        ) : hasSearched && results.length === 0 ? (
          <Text style={[styles.emptyHint, { color: theme.textMuted }]}>暂无匹配条目，请换个关键词试试</Text>
        ) : (
          <View style={styles.resultList}>
            {results.map((item) => {
              const hasCoord =
                item.collection === 'station' &&
                Number.isFinite(Number(item.lon)) &&
                Number.isFinite(Number(item.lat));
              return (
                <View
                  key={item.chunk_id}
                  style={[
                    styles.resultRow,
                    { backgroundColor: theme.cardAlt, borderColor: theme.border },
                  ]}
                >
                  <View style={styles.resultTop}>
                    <Text style={[styles.resultTitle, { color: theme.text }]} numberOfLines={1}>
                      {item.title}
                    </Text>
                    {item.distance_m != null && (
                      <Text style={[styles.distTag, { color: theme.primary }]}>
                        {Math.round(item.distance_m)}m
                      </Text>
                    )}
                  </View>
                  <Text style={[styles.resultLine, { color: theme.textSecondary }]} numberOfLines={2}>
                    {briefOneLine(item.content)}
                  </Text>
                  {hasCoord && (
                    <Pressable
                      onPress={() =>
                        navigateToStation({
                          title: item.title,
                          lon: Number(item.lon),
                          lat: Number(item.lat),
                          distance_m: item.distance_m,
                        })
                      }
                      style={styles.inlineNav}
                    >
                      <Ionicons name="navigate-outline" size={14} color={theme.primary} />
                      <Text style={{ color: theme.primary, fontSize: 12, fontWeight: '700' }}>
                        前往该驿站
                      </Text>
                    </Pressable>
                  )}
                </View>
              );
            })}
          </View>
        )}
      </View>
    </ScrollView>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1 },
  content: { padding: 14, gap: 12, paddingBottom: 28 },
  sosCard: {
    borderRadius: 16,
    borderWidth: 1.5,
    padding: 16,
    gap: 10,
  },
  sosHead: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 8,
  },
  sosTitle: {
    fontWeight: '700',
  },
  sosDesc: {
    fontSize: 13,
    lineHeight: 19,
  },
  sosTrigger: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    gap: 8,
    paddingVertical: 14,
    borderRadius: 12,
    marginTop: 4,
  },
  sosTriggerText: {
    color: '#ffffff',
    fontWeight: '800',
  },
  stationBox: {
    borderRadius: 12,
    borderWidth: 1,
    padding: 12,
    gap: 8,
    marginTop: 4,
  },
  stationName: {
    fontSize: 14,
    fontWeight: '700',
  },
  stationBtn: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    gap: 6,
    paddingVertical: 9,
    borderRadius: 8,
  },
  stationBtnText: {
    color: '#ffffff',
    fontSize: 13,
    fontWeight: '700',
  },
  lookupCard: {
    borderRadius: 16,
    borderWidth: 1,
    padding: 16,
    gap: 12,
  },
  lookupHead: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 6,
  },
  lookupTitle: {
    fontWeight: '700',
  },
  inputRow: {
    flexDirection: 'row',
    gap: 8,
  },
  input: {
    flex: 1,
    borderRadius: 10,
    borderWidth: 1,
    paddingHorizontal: 12,
    paddingVertical: 10,
    fontSize: 14,
  },
  searchBtn: {
    paddingHorizontal: 16,
    borderRadius: 10,
    alignItems: 'center',
    justifyContent: 'center',
  },
  searchBtnText: {
    color: '#ffffff',
    fontSize: 14,
    fontWeight: '700',
  },
  topicRow: {
    flexDirection: 'row',
    gap: 8,
    flexWrap: 'wrap',
  },
  topicChip: {
    paddingHorizontal: 12,
    paddingVertical: 6,
    borderRadius: 999,
    borderWidth: 1,
  },
  topicText: {
    fontSize: 12,
    fontWeight: '600',
  },
  centerRow: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    gap: 8,
    paddingVertical: 12,
  },
  emptyHint: {
    fontSize: 13,
    textAlign: 'center',
    paddingVertical: 10,
  },
  resultList: {
    gap: 8,
  },
  resultRow: {
    borderRadius: 10,
    borderWidth: 1,
    padding: 11,
    gap: 4,
  },
  resultTop: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: 8,
  },
  resultTitle: {
    flex: 1,
    fontSize: 14,
    fontWeight: '700',
  },
  distTag: {
    fontSize: 12,
    fontWeight: '700',
  },
  resultLine: {
    fontSize: 13,
    lineHeight: 18,
  },
  inlineNav: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 4,
    marginTop: 4,
  },
});
