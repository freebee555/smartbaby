from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import httpx

from tools.base import BaseTool, RiskLevel, ToolResult

logger = logging.getLogger(__name__)

_WEATHER_ZH: dict[str, str] = {
    "sunny": "晴天",
    "clear-night": "晴朗",
    "partlycloudy": "多云间晴",
    "cloudy": "多云",
    "fog": "有雾",
    "rainy": "下雨",
    "pouring": "大雨",
    "lightning": "雷电",
    "lightning-rainy": "雷阵雨",
    "snowy": "下雪",
    "snowy-rainy": "雨夹雪",
    "windy": "大风",
    "windy-variant": "大风多云",
    "hail": "冰雹",
}


class InfoTool(BaseTool):
    """Adapter 3: Read-only utility plugin (local time, date, and HA weather)."""

    name = "info_query"
    description = (
        "查询本地当前时间、今天日期/星期，或查询「家里当前此刻」的实时室外天气。"
        "注意：weather 仅支持查询家里当前实时状态，绝对不能用于查询明天/未来几天天气预报或其他指定城市（如上海、北京等）的天气。"
    )
    default_risk = RiskLevel.LOW

    def __init__(self, ha_config: dict[str, Any] | None = None) -> None:
        cfg = ha_config or {}
        self.ha_enabled = bool(cfg.get("enabled", False))
        self.ha_base_url = str(cfg.get("base_url", "")).rstrip("/")
        self.ha_token = str(cfg.get("access_token", ""))
        self.ha_timeout = float(cfg.get("timeout_sec", 4.0))
        self.weather_entity = str(cfg.get("weather_entity", "weather.forecast_home"))

    def parameters_schema(self) -> dict[str, Any]:
        topics = ["current_time", "current_date"]
        if self.ha_enabled and self.ha_base_url and self.ha_token:
            topics.append("weather")
        return {
            "type": "object",
            "properties": {
                "topic": {
                    "type": "string",
                    "enum": topics,
                }
            },
            "required": ["topic"],
        }

    async def _query_weather(self) -> ToolResult:
        if not (self.ha_enabled and self.ha_base_url and self.ha_token):
            return ToolResult(ok=False, reply_text="天气查询尚未配置。")
        headers = {"Authorization": f"Bearer {self.ha_token}"}
        try:
            async with httpx.AsyncClient(timeout=self.ha_timeout) as client:
                resp = await client.get(
                    f"{self.ha_base_url}/api/states/{self.weather_entity}",
                    headers=headers,
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception:
            logger.exception("HA weather query failed for %s", self.weather_entity)
            return ToolResult(ok=False, reply_text="查询实时天气失败，请稍后再试。")

        raw_state = str(data.get("state", "unknown"))
        attrs = data.get("attributes") or {}
        cond = _WEATHER_ZH.get(raw_state, raw_state)
        temp = attrs.get("temperature")
        humidity = attrs.get("humidity")
        parts = [f"现在室外{cond}"]
        if temp is not None:
            parts.append(f"气温{temp}度")
        if humidity is not None:
            parts.append(f"湿度百分之{humidity}")
        return ToolResult(ok=True, reply_text="，".join(parts) + "。", data=attrs)

    async def execute(self, arguments: dict[str, Any], source_room: str) -> ToolResult:
        now = datetime.now()
        topic = arguments.get("topic")
        if topic == "current_time":
            return ToolResult(ok=True, reply_text=f"现在是{now.hour}点{now.minute:02d}分。")
        if topic == "current_date":
            weekdays = ["一", "二", "三", "四", "五", "六", "日"]
            wd = weekdays[now.weekday()]
            return ToolResult(
                ok=True,
                reply_text=f"今天是{now.year}年{now.month}月{now.day}日，星期{wd}。",
            )
        if topic == "weather":
            return await self._query_weather()
        return ToolResult(ok=False, reply_text="暂时还不支持这项查询。")
