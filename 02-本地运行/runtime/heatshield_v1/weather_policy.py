"""Weather-to-route presentation policy for the Worker surface.

This module only selects which of the three already-computed routes is shown as
the contextual recommendation. It never changes route geometry, distance,
RHES, or the routing objective.
"""

from __future__ import annotations

from typing import Any


SEVERE_CODES = {45, 48, 56, 57, 66, 67, 71, 73, 75, 77, 85, 86, 95, 96, 99}
RAIN_CODES = {51, 53, 55, 61, 63, 65, 80, 81, 82}


def classify_weather_policy(*, rhes: float | None = None,
                            solar_radiation_wm2: float | None = None,
                            precipitation_mm: float | None = None,
                            weather_code: int | None = None,
                            condition: str | None = None) -> dict[str, Any]:
    """Return a display recommendation without mutating any route input."""
    text = str(condition or "").lower()
    code = int(weather_code) if weather_code is not None else None
    severe = code in SEVERE_CODES or any(token in text for token in (
        "雷", "雷暴", "冻雨", "降雪", "暴雨", "大雨", "浓雾", "thunder", "freezing", "snow", "heavy"))
    rain = ((precipitation_mm or 0) > 0 or code in RAIN_CODES or
            any(token in text for token in ("雨", "rain", "drizzle", "shower")))
    if severe:
        return {"key": "manual", "recommended_key": None, "title": "特殊天气",
                "explanation": "当前天气条件需要人工确认。",
                "disclaimer": "不判断积水、防滑、雷电等道路安全风险。"}
    if rain:
        return {"key": "rain", "recommended_key": "fastest", "title": "有降雨",
                "explanation": "优先减少在外时长。",
                "disclaimer": "不判断积水、防滑或道路安全。"}
    if (rhes is not None and rhes >= 55) or (solar_radiation_wm2 is not None and solar_radiation_wm2 >= 500):
        return {"key": "hot", "recommended_key": "lowHeat", "title": "强日照 / 热暴露较高",
                "explanation": "优先降低累计相对热暴露。",
                "disclaimer": "RHES 是相对决策指标，不是安全阈值。"}
    return {"key": "mild", "recommended_key": "recommended", "title": "一般天气",
            "explanation": "综合考虑行程时间与相对热暴露。",
            "disclaimer": "三条路线仍由用户最终选择。"}
