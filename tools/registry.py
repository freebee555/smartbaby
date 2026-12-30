from __future__ import annotations

import logging
from typing import Any

from tools.base import BaseTool, RiskLevel

logger = logging.getLogger(__name__)


class ToolRegistry:
    """Explicit allowlist registry generating OpenAI tool definitions for the LLM."""

    def __init__(self) -> None:
        self._tools: dict[str, BaseTool] = {}

    def register(self, tool: BaseTool) -> None:
        if tool.default_risk == RiskLevel.BLOCKED:
            logger.warning("Refusing to register blocked tool: %s", tool.name)
            return
        self._tools[tool.name] = tool

    def get(self, name: str) -> BaseTool | None:
        return self._tools.get(name)

    def list_names(self) -> list[str]:
        return sorted(self._tools.keys())

    def openai_tools_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters_schema(),
                },
            }
            for tool in self._tools.values()
        ]
