import React, { useMemo } from 'react';
import { StyleSheet, Text, View } from 'react-native';
import Svg, { Circle, G, Line, Polyline, Rect, Text as SvgText } from 'react-native-svg';
import type { AppTheme } from '../theme';
import type { GeoPoint, RouteOption, ShadeHighlight } from '../types';

interface Props {
  theme: AppTheme;
  origin: GeoPoint | null;
  destination: GeoPoint | null;
  options: RouteOption[];
  selectedKey: 'fastest' | 'balanced' | 'low_heat';
  shadeHighlights: ShadeHighlight[];
  height?: number;
}

const ROUTE_COLORS: Record<'fastest' | 'balanced' | 'low_heat', string> = {
  fastest: '#ef4444',
  balanced: '#1677ff',
  low_heat: '#16a34a',
};

export function RouteMapCanvas({
  theme,
  origin,
  destination,
  options,
  selectedKey,
  shadeHighlights,
  height = 248,
}: Props) {
  const width = 360;
  const pad = 28;

  const projection = useMemo(() => {
    const pts: Array<[number, number]> = [];
    for (const opt of options) {
      for (const c of opt.coords) pts.push(c);
    }
    if (origin?.resolved) pts.push([origin.longitude, origin.latitude]);
    if (destination?.resolved) pts.push([destination.longitude, destination.latitude]);
    for (const s of shadeHighlights) {
      if (Number.isFinite(Number(s.lon)) && Number.isFinite(Number(s.lat))) {
        pts.push([Number(s.lon), Number(s.lat)]);
      }
    }
    if (pts.length === 0) return null;

    let minLon = Infinity;
    let maxLon = -Infinity;
    let minLat = Infinity;
    let maxLat = -Infinity;
    for (const [lon, lat] of pts) {
      if (lon < minLon) minLon = lon;
      if (lon > maxLon) maxLon = lon;
      if (lat < minLat) minLat = lat;
      if (lat > maxLat) maxLat = lat;
    }
    const spanLon = Math.max(0.0025, maxLon - minLon);
    const spanLat = Math.max(0.0025, maxLat - minLat);
    const usableW = width - pad * 2;
    const usableH = height - pad * 2;
    const cosLat = Math.cos(((minLat + maxLat) / 2) * (Math.PI / 180));
    const scale = Math.min(usableW / (spanLon * cosLat), usableH / spanLat);
    const midLon = (minLon + maxLon) / 2;
    const midLat = (minLat + maxLat) / 2;

    const project = (lon: number, lat: number): [number, number] => {
      const x = width / 2 + (lon - midLon) * cosLat * scale;
      const y = height / 2 - (lat - midLat) * scale;
      return [Math.round(x * 10) / 10, Math.round(y * 10) / 10];
    };

    return { project };
  }, [options, origin, destination, shadeHighlights, height]);

  // Order so selected route is rendered on top
  const orderedOptions = useMemo(() => {
    return [...options].sort((a, b) => {
      if (a.key === selectedKey) return 1;
      if (b.key === selectedKey) return -1;
      return 0;
    });
  }, [options, selectedKey]);

  return (
    <View
      style={[
        styles.wrap,
        {
          backgroundColor: theme.isSunlight ? '#f8fafc' : '#eef4fa',
          borderColor: theme.borderStrong,
        },
      ]}
    >
      <Svg width="100%" height={height} viewBox={`0 0 ${width} ${height}`}>
        {/* Subtle street grid backdrop */}
        {[1, 2, 3, 4, 5].map((i) => (
          <Line
            key={`gx-${i}`}
            x1={(width / 6) * i}
            y1={0}
            x2={(width / 6) * i}
            y2={height}
            stroke={theme.isSunlight ? '#cbd5e1' : '#dce7f3'}
            strokeWidth={1}
          />
        ))}
        {[1, 2, 3].map((i) => (
          <Line
            key={`gy-${i}`}
            x1={0}
            y1={(height / 4) * i}
            x2={width}
            y2={(height / 4) * i}
            stroke={theme.isSunlight ? '#cbd5e1' : '#dce7f3'}
            strokeWidth={1}
          />
        ))}

        {/* Route polylines */}
        {projection &&
          orderedOptions.map((opt) => {
            if (opt.coords.length < 2) return null;
            const isSelected = opt.key === selectedKey;
            const color = ROUTE_COLORS[opt.key];
            const ptsStr = opt.coords
              .map(([lon, lat]) => projection.project(lon, lat).join(','))
              .join(' ');
            return (
              <G key={opt.key}>
                {isSelected && (
                  <Polyline
                    points={ptsStr}
                    fill="none"
                    stroke="#ffffff"
                    strokeWidth={8}
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  />
                )}
                <Polyline
                  points={ptsStr}
                  fill="none"
                  stroke={color}
                  strokeWidth={isSelected ? 4.5 : 2.5}
                  strokeOpacity={isSelected ? 1 : 0.48}
                  strokeDasharray={opt.key === 'fastest' && !isSelected ? '6,5' : undefined}
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
              </G>
            );
          })}

        {/* Shade highlights along corridor */}
        {projection &&
          shadeHighlights.slice(0, 4).map((sh, idx) => {
            if (!Number.isFinite(Number(sh.lon)) || !Number.isFinite(Number(sh.lat))) return null;
            const [cx, cy] = projection.project(Number(sh.lon), Number(sh.lat));
            return (
              <G key={`shade-${idx}`}>
                <Circle cx={cx} cy={cy} r={8.5} fill="#16a34a" stroke="#ffffff" strokeWidth={1.8} />
                <SvgText
                  x={cx}
                  y={cy + 3.2}
                  fontSize="8.5"
                  fontWeight="700"
                  fill="#ffffff"
                  textAnchor="middle"
                >
                  荫
                </SvgText>
              </G>
            );
          })}

        {/* Origin marker */}
        {projection && origin?.resolved && (() => {
          const [ox, oy] = projection.project(origin.longitude, origin.latitude);
          return (
            <G>
              <Circle cx={ox} cy={oy} r={10} fill="#1677ff" stroke="#ffffff" strokeWidth={2.5} />
              <SvgText x={ox} y={oy + 3.5} fontSize="9.5" fontWeight="700" fill="#ffffff" textAnchor="middle">
                起
              </SvgText>
            </G>
          );
        })()}

        {/* Destination marker */}
        {projection && destination?.resolved && (() => {
          const [dx, dy] = projection.project(destination.longitude, destination.latitude);
          return (
            <G>
              <Circle cx={dx} cy={dy} r={11} fill="#dc2626" stroke="#ffffff" strokeWidth={2.5} />
              <SvgText x={dx} y={dy + 3.5} fontSize="9.5" fontWeight="700" fill="#ffffff" textAnchor="middle">
                终
              </SvgText>
            </G>
          );
        })()}

        {/* Compass tag */}
        <Rect x={10} y={10} width={74} height={22} rx={11} fill="rgba(255,255,255,0.92)" />
        <SvgText x={47} y={24.5} fontSize="10" fontWeight="600" fill="#1f2329" textAnchor="middle">
          钱塘下沙路网
        </SvgText>
      </Svg>

      {/* Legend bar */}
      <View style={[styles.legend, { borderTopColor: theme.border, backgroundColor: theme.card }]}>
        <View style={styles.legendItem}>
          <View style={[styles.dot, { backgroundColor: '#16a34a' }]} />
          <Text style={[styles.legendText, { color: theme.textSecondary }]}>低热避晒</Text>
        </View>
        <View style={styles.legendItem}>
          <View style={[styles.dot, { backgroundColor: '#1677ff' }]} />
          <Text style={[styles.legendText, { color: theme.textSecondary }]}>综合推荐</Text>
        </View>
        <View style={styles.legendItem}>
          <View style={[styles.dot, { backgroundColor: '#ef4444' }]} />
          <Text style={[styles.legendText, { color: theme.textSecondary }]}>最快路线</Text>
        </View>
        <View style={styles.legendItem}>
          <View style={[styles.shadeBadge]}>
            <Text style={styles.shadeBadgeText}>荫</Text>
          </View>
          <Text style={[styles.legendText, { color: theme.textSecondary }]}>林荫段</Text>
        </View>
      </View>
    </View>
  );
}

const styles = StyleSheet.create({
  wrap: {
    borderRadius: 14,
    borderWidth: 1,
    overflow: 'hidden',
  },
  legend: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-around',
    paddingVertical: 8,
    paddingHorizontal: 10,
    borderTopWidth: 1,
  },
  legendItem: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 5,
  },
  dot: {
    width: 10,
    height: 4,
    borderRadius: 2,
  },
  shadeBadge: {
    width: 15,
    height: 15,
    borderRadius: 8,
    backgroundColor: '#16a34a',
    alignItems: 'center',
    justifyContent: 'center',
  },
  shadeBadgeText: {
    color: '#ffffff',
    fontSize: 9,
    fontWeight: '700',
  },
  legendText: {
    fontSize: 12,
    fontWeight: '500',
  },
});
