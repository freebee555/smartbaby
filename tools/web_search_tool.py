from __future__ import annotations

import logging
import re
from typing import Any

import httpx

from tools.base import BaseTool, RiskLevel, ToolResult

logger = logging.getLogger(__name__)


class WebSearchTool(BaseTool):
    """Adapter 3 (extended): Read-only web search via self-hosted Firecrawl (/v2/search)."""

    name = "web_search"
    description = (
        "当遇到实时新闻、最新事实、节假日安排、指定城市天气或明天/未来几天天气预报（如“北京明天天气如何”）、"
        "百科冷知识、菜谱、电影/赛事或你不确定/答不上来的咨询类问题时，"
        "通过本地部署的 Firecrawl 联网搜索公开网页摘要。请传入精简的脱敏搜索关键词，严禁包含家庭设备或个人隐私。"
    )
    default_risk = RiskLevel.LOW

    _WEATHER_TRIGGER_RE = re.compile(r"(天气|气温|温度|下雨|降雨|台风|空气质量|预报)")
    _GENERIC_WEATHER_TOKENS_RE = re.compile(
        r"(?:\d{4}年|\d{1,2}月|\d{1,2}[日号]|今天|明天|后天|大后天|本周|这周|下周|周末|未来|最近|近|这几|\d+天|"
        r"天气预报|天气情况|天气怎么样|什么天气|天气如何|天气|气温|温度|会不会|有没有|下雨|降雨|台风|空气质量|预报|"
        r"查询|怎么|如何|多少度|穿什么|[的了呢吗呀啊？?，,。\s]+)"
    )

    def __init__(self, search_config: dict[str, Any], default_city: str = "北京") -> None:
        self.enabled = bool(search_config.get("enabled", False))
        self.base_url = str(search_config.get("base_url", "")).rstrip("/")
        self.api_key = str(search_config.get("api_key", "")).strip()
        self.timeout_sec = float(search_config.get("timeout_sec", 8.0))
        self.default_limit = max(1, min(6, int(search_config.get("default_limit", 4))))
        self.default_city = str(search_config.get("default_city", default_city)).strip() or "北京"

    def _normalize_weather_query(self, query: str) -> str:
        """If query asks for weather without specifying a city, automatically prepend default_city."""
        if not self.default_city or not self._WEATHER_TRIGGER_RE.search(query):
            return query
        if self.default_city in query:
            return query
        residual = self._GENERIC_WEATHER_TOKENS_RE.sub("", query).strip()
        if not residual:
            enriched = f"{self.default_city}{query}"
            if "预报" not in enriched:
                enriched += "预报"
            logger.info("Injected default_city into cityless weather query: %r -> %r", query, enriched)
            return enriched
        return query

    def parameters_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "精简、准确的脱敏中文或英文搜索关键词（不含隐私信息）",
                },
                "detail_level": {
                    "type": "string",
                    "enum": ["concise", "detailed"],
                    "description": "默认 concise（简洁回答）；当用户明确说“详细一点/展开说说/具体介绍”时传 detailed",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 6,
                    "description": "返回摘要条数，默认 concise=4、detailed=6",
                },
            },
            "required": ["query"],
        }

    async def execute(self, arguments: dict[str, Any], source_room: str) -> ToolResult:
        if not self.enabled or not self.base_url:
            return ToolResult(ok=False, reply_text="联网搜索功能尚未启用。", skip_llm_summary=True)

        query = str(arguments.get("query", "")).strip()
        if not query:
            return ToolResult(ok=False, reply_text="请告诉我需要搜索什么内容。", skip_llm_summary=True)
        query = self._normalize_weather_query(query)

        detail_level = str(arguments.get("detail_level") or "concise").strip().lower()
        is_detailed = detail_level == "detailed"
        default_n = 6 if is_detailed else self.default_limit
        limit = max(1, min(6, int(arguments.get("limit") or default_n)))
        snippet_cap = 450 if is_detailed else 260
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        try:
            async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
                resp = await client.post(
                    f"{self.base_url}/v2/search",
                    headers=headers,
                    json={"query": query, "limit": limit},
                )
                resp.raise_for_status()
                body = resp.json()
        except Exception as exc:
            logger.warning("Firecrawl search failed for query=%r: %s", query, exc)
            return ToolResult(
                ok=False,
                reply_text="联网搜索暂时不可用，请稍后再试。",
                skip_llm_summary=True,
            )

        data = body.get("data")
        if isinstance(data, dict):
            raw_items = data.get("web") or data.get("news") or []
        elif isinstance(data, list):
            raw_items = data
        else:
            raw_items = []

        snippets: list[str] = []
        compact_items: list[dict[str, str]] = []
        for idx, item in enumerate(raw_items[:limit], start=1):
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            desc = str(item.get("description") or item.get("markdown") or "").strip()
            if len(desc) > snippet_cap:
                desc = desc[:snippet_cap] + "..."
            if title or desc:
                snippets.append(f"{idx}. {title}: {desc}")
                compact_items.append({"title": title, "description": desc})

        if not snippets:
            return ToolResult(
                ok=True,
                reply_text=f"网上没有检索到关于“{query}”的有效结果。",
                skip_llm_summary=True,
                data={"query": query, "results": []},
            )

        if is_detailed:
            style_hint = (
                "用户明确要求详细介绍。请严格基于以上检索摘要，用自然流畅、条理清晰的中文口语展开介绍"
                "（约120至220字，涵盖时间地点、规模、亮点或赛果等已知信息，不要念网址或Markdown符号，也不要编造摘要里没有的事实）。"
            )
        else:
            style_hint = (
                "请严格基于以上检索摘要，用自然简短的中文口语直接回答用户"
                "（控制在60字以内，不要念网址或Markdown符号）。"
            )

        context_text = f"搜索词：{query}\n" + "\n".join(snippets) + "\n" + style_hint
        return ToolResult(
            ok=True,
            reply_text=context_text,
            skip_llm_summary=False,
            data={"query": query, "detail_level": detail_level, "results": compact_items},
        )
