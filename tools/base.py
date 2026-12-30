from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class RiskLevel(str, Enum):
    LOW = "LOW"
    CONFIRM = "CONFIRM"
    BLOCKED = "BLOCKED"


@dataclass
class ToolResult:
    ok: bool
    reply_text: str
    # Deterministic controls set skip_llm_summary=True to save a second LLM round-trip.
    skip_llm_summary: bool = True
    needs_confirmation: bool = False
    confirmation_prompt: str | None = None
    data: dict[str, Any] = field(default_factory=dict)


class BaseTool(ABC):
    name: str
    description: str
    default_risk: RiskLevel = RiskLevel.LOW

    @abstractmethod
    def parameters_schema(self) -> dict[str, Any]:
        """Return OpenAI-compatible JSON schema for LLM function calling."""

    def assess_risk(self, arguments: dict[str, Any], source_room: str) -> RiskLevel:
        return self.default_risk

    @abstractmethod
    async def execute(self, arguments: dict[str, Any], source_room: str) -> ToolResult:
        """Run the validated atomic action."""
