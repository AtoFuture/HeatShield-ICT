// APP_CANDIDATE weatherPolicy presentation rules, preserved from app.js.
// Only adapts DOM-sourced RHES to an explicit input and legacy selector keys.
export function weatherPolicy(environment, rhes) {
  const env = environment || {};
  const finite = (value, fallback = null) => Number.isFinite(Number(value)) ? Number(value) : fallback;
  const condition = env.weather_condition || {};
  const value = String(condition.value || '').toLowerCase();
  const code = finite(condition.weather_code);
  const rain = finite(condition.precipitation_mm, 0) > 0 || /雨|rain|drizzle|shower/.test(value) || [51,53,55,61,63,65,80,81,82].includes(code);
  const severe = [45,48,56,57,66,67,71,73,75,77,85,86,95,96,99].includes(code) || /雷|雷暴|冻雨|降雪|暴雨|大雨|浓雾|thunder|freezing|snow|heavy/.test(value);
  const solar = finite(env.solar_radiation_wm2);
  if (!environment || env.status === 'ERROR') return { recommended_key: null, explanation: '天气信息暂不可用，请自行确认路线。' };
  if (severe) return { recommended_key: null, explanation: '当前天气条件需要人工确认。' };
  if (rain) return { recommended_key: 'fastest', explanation: '有降雨，优先减少在外时长。' };
  if ((rhes != null && rhes >= 55) || (solar != null && solar >= 500)) return { recommended_key: 'low_heat', explanation: '优先降低累计相对热暴露。' };
  return { recommended_key: 'balanced', explanation: '综合考虑行程时间与相对热暴露。' };
}
