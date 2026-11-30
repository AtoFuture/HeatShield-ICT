import React, { useMemo } from 'react';
import { StyleSheet, Text, View } from 'react-native';
import Svg, { Line, Path, Polyline, Text as SvgText } from 'react-native-svg';
import type { AppTheme } from '../theme';
import type { RouteOption } from '../types';

interface Props {
  theme: AppTheme;
  fastest?: RouteOption;
  selected?: RouteOption;
}

export function ThermalProfileChart({ theme, fastest, selected }: Props) {
  const width = 340;
  const height = 112;
  const padL = 28;
  const padR = 12;
  const padT = 12;
  const padB = 22;

  const data = useMemo(() => {
    const selPts = selected?.thermalProfile || [];
    const fastPts = fastest?.thermalProfile || [];
    const all = [...selPts, ...fastPts];
    if (all.length < 2) return null;

    const maxKm = Math.max(0.2, ...all.map((p) => p.km));
    const minR = Math.max(0, Math.min(...all.map((p) => p.rhes)) - 8);
    const maxR = Math.min(100, Math.max(...all.map((p) => p.rhes)) + 6);
    const spanR = Math.max(12, maxR - minR);

    const toXY = (km: number, rhes: number): [number, number] => {
      const x = padL + (km / maxKm) * (width - padL - padR);
      const y = height - padB - ((rhes - minR) / spanR) * (height - padT - padB);
      return [Math.round(x * 10) / 10, Math.round(y * 10) / 10];
    };

    const selLine = selPts.map((p) => toXY(p.km, p.rhes).join(',')).join(' ');
    const fastLine = fastPts.map((p) => toXY(p.km, p.rhes).join(',')).join(' ');

    let areaPath = '';
    if (selPts.length >= 2) {
      const coords = selPts.map((p) => toXY(p.km, p.rhes));
      const baseY = height - padB;
      areaPath =
        `M ${coords[0][0]} ${baseY} ` +
        coords.map(([x, y]) => `L ${x} ${y}`).join(' ') +
        ` L ${coords[coords.length - 1][0]} ${baseY} Z`;
    }

    return { maxKm, minR, maxR, selLine, fastLine, areaPath };
  }, [fastest, selected]);

  if (!data) return null;

  const selColor =
    selected?.key === 'low_heat'
      ? '#16a34a'
      : selected?.key === 'balanced'
      ? '#1677ff'
      : '#ef4444';

  return (
    <View style={[styles.card, { backgroundColor: theme.card, borderColor: theme.border }]}>
      <View style={styles.header}>
        <Text style={[styles.title, { color: theme.text }]}>沿程热暴露变化（RHES）</Text>
        <Text style={[styles.sub, { color: theme.textMuted }]}>虚线为最快 · 实线为当前</Text>
      </View>
      <Svg width="100%" height={height} viewBox={`0 0 ${width} ${height}`}>
        {/* Baseline grid */}
        <Line x1={padL} y1={padT} x2={width - padR} y2={padT} stroke={theme.border} strokeWidth={1} />
        <Line
          x1={padL}
          y1={(padT + height - padB) / 2}
          x2={width - padR}
          y2={(padT + height - padB) / 2}
          stroke={theme.border}
          strokeDasharray="3,3"
          strokeWidth={1}
        />
        <Line
          x1={padL}
          y1={height - padB}
          x2={width - padR}
          y2={height - padB}
          stroke={theme.borderStrong}
          strokeWidth={1}
        />

        {/* Y labels */}
        <SvgText x={padL - 4} y={padT + 4} fontSize="9" fill={theme.textMuted} textAnchor="end">
          {Math.round(data.maxR)}
        </SvgText>
        <SvgText x={padL - 4} y={height - padB + 3} fontSize="9" fill={theme.textMuted} textAnchor="end">
          {Math.round(data.minR)}
        </SvgText>

        {/* X labels */}
        <SvgText x={padL} y={height - 6} fontSize="9" fill={theme.textMuted}>
          0 km
        </SvgText>
        <SvgText x={width - padR} y={height - 6} fontSize="9" fill={theme.textMuted} textAnchor="end">
          {data.maxKm.toFixed(2)} km
        </SvgText>

        {data.areaPath ? <Path d={data.areaPath} fill={selColor} fillOpacity={0.14} /> : null}
        {data.fastLine && selected?.key !== 'fastest' ? (
          <Polyline
            points={data.fastLine}
            fill="none"
            stroke="#ef4444"
            strokeWidth={1.6}
            strokeDasharray="4,3"
            strokeOpacity={0.75}
          />
        ) : null}
        {data.selLine ? (
          <Polyline
            points={data.selLine}
            fill="none"
            stroke={selColor}
            strokeWidth={2.6}
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        ) : null}
      </Svg>
    </View>
  );
}

const styles = StyleSheet.create({
  card: {
    borderRadius: 12,
    borderWidth: 1,
    padding: 12,
    gap: 6,
  },
  header: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
  },
  title: {
    fontSize: 13,
    fontWeight: '600',
  },
  sub: {
    fontSize: 11,
  },
});
