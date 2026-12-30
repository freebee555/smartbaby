from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class PendingConfirmation:
    tool_name: str
    arguments: dict[str, Any]
    prompt: str
    expires_at: float


@dataclass
class RoomContext:
    room_id: str
    messages: list[dict[str, str]] = field(default_factory=list)
    updated_at: float = field(default_factory=time.monotonic)
    pending_confirmation: PendingConfirmation | None = None


class RoomMemoryStore:
    """Short-lived per-room conversation memory (TTL) and pending confirmation tracker."""

    def __init__(self, ttl_sec: int = 60, max_turns: int = 4) -> None:
        self.ttl_sec = ttl_sec
        self.max_turns = max_turns
        self._rooms: dict[str, RoomContext] = {}

    def get(self, room_id: str) -> RoomContext:
        now = time.monotonic()
        ctx = self._rooms.get(room_id)
        if ctx is None or (now - ctx.updated_at) > self.ttl_sec:
            ctx = RoomContext(room_id=room_id, updated_at=now)
            self._rooms[room_id] = ctx
        if ctx.pending_confirmation and now > ctx.pending_confirmation.expires_at:
            ctx.pending_confirmation = None
        return ctx

    def append_turn(self, room_id: str, user_text: str, assistant_text: str) -> None:
        ctx = self.get(room_id)
        ctx.messages.append({"role": "user", "content": user_text})
        ctx.messages.append({"role": "assistant", "content": assistant_text})
        ctx.messages = ctx.messages[-(self.max_turns * 2) :]
        ctx.updated_at = time.monotonic()
