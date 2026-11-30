export interface AppTheme {
  isSunlight: boolean;
  bg: string;
  card: string;
  cardAlt: string;
  border: string;
  borderStrong: string;
  text: string;
  textSecondary: string;
  textMuted: string;
  primary: string;
  primaryBg: string;
  primaryBorder: string;
  success: string;
  successBg: string;
  warning: string;
  warningBg: string;
  danger: string;
  dangerBg: string;
  dangerBorder: string;
  tabBg: string;
  fontScale: number;
}

export const LIGHT_THEME: AppTheme = {
  isSunlight: false,
  bg: '#f5f5f5',
  card: '#ffffff',
  cardAlt: '#fafafa',
  border: '#f0f0f0',
  borderStrong: '#d9d9d9',
  text: '#1f2329',
  textSecondary: '#4e5969',
  textMuted: '#86909c',
  primary: '#1677ff',
  primaryBg: '#e6f4ff',
  primaryBorder: '#91caff',
  success: '#16a34a',
  successBg: '#f0fdf4',
  warning: '#d97706',
  warningBg: '#fffbeb',
  danger: '#dc2626',
  dangerBg: '#fef2f2',
  dangerBorder: '#fecaca',
  tabBg: '#ffffff',
  fontScale: 1,
};

export const SUNLIGHT_THEME: AppTheme = {
  isSunlight: true,
  bg: '#ffffff',
  card: '#ffffff',
  cardAlt: '#f8fafc',
  border: '#111827',
  borderStrong: '#000000',
  text: '#000000',
  textSecondary: '#111827',
  textMuted: '#374151',
  primary: '#0050d8',
  primaryBg: '#dbeafe',
  primaryBorder: '#0050d8',
  success: '#14532d',
  successBg: '#dcfce7',
  warning: '#92400e',
  warningBg: '#fef3c7',
  danger: '#b91c1c',
  dangerBg: '#fee2e2',
  dangerBorder: '#b91c1c',
  tabBg: '#ffffff',
  fontScale: 1.12,
};

export function getTheme(sunlightMode: boolean): AppTheme {
  return sunlightMode ? SUNLIGHT_THEME : LIGHT_THEME;
}

export function rhesTone(rhes: number | null | undefined): {
  label: string;
  color: string;
  bg: string;
} {
  if (rhes == null || !Number.isFinite(rhes)) {
    return { label: '热评估待测', color: '#4e5969', bg: '#f2f3f5' };
  }
  if (rhes >= 72) {
    return { label: `高热 ${rhes.toFixed(0)}`, color: '#dc2626', bg: '#fef2f2' };
  }
  if (rhes >= 56) {
    return { label: `中等 ${rhes.toFixed(0)}`, color: '#d97706', bg: '#fffbeb' };
  }
  return { label: `舒适 ${rhes.toFixed(0)}`, color: '#16a34a', bg: '#f0fdf4' };
}
