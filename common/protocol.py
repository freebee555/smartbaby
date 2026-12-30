from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class SatelliteEventType(str, Enum):
    WAKE_DETECTED = "wake_detected"
    WAKE_VERIFY = "wake_verify"
    UTTERANCE_AUDIO = "utterance_audio"
    BARGE_IN = "barge_in"
    SESSION_END = "session_end"
    HEARTBEAT = "heartbeat"


class HubCommandType(str, Enum):
    PLAY_CACHE = "play_cache"
    PLAY_AUDIO = "play_audio"
    ENTER_FOLLOW_UP = "enter_follow_up"
    RETURN_IDLE = "return_idle"


class SatelliteMessage(BaseModel):
    """Lightweight protocol payload sent from a room satellite to the hub."""

    type: SatelliteEventType
    room_id: str
    wake_word: str | None = None
    wake_score: float | None = None
    sample_rate: int = 16000
    audio_b64: str | None = None
    vad_duration_ms: int | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


class HubCommand(BaseModel):
    """Command returned by the hub to control satellite playback and FSM transitions.

    For sentence-streamed TTS, the hub emits one or more PLAY_AUDIO commands with
    incrementing chunk_index until is_final=True.
    """

    type: HubCommandType
    room_id: str
    cache_key: str | None = None
    audio_b64: str | None = None
    text: str | None = None
    follow_up_sec: float | None = None
    chunk_index: int = 0
    is_final: bool = True
