from __future__ import annotations

import logging
from enum import Enum

logger = logging.getLogger(__name__)


class VoiceState(str, Enum):
    IDLE = "IDLE"
    WAKENED = "WAKENED"
    LISTENING = "LISTENING"
    THINKING = "THINKING"
    SPEAKING = "SPEAKING"
    FOLLOW_UP = "FOLLOW_UP"


_ALLOWED_TRANSITIONS: dict[VoiceState, set[VoiceState]] = {
    VoiceState.IDLE: {VoiceState.WAKENED},
    VoiceState.WAKENED: {VoiceState.LISTENING, VoiceState.IDLE},
    VoiceState.LISTENING: {VoiceState.THINKING, VoiceState.IDLE},
    VoiceState.THINKING: {VoiceState.SPEAKING, VoiceState.IDLE},
    VoiceState.SPEAKING: {VoiceState.FOLLOW_UP, VoiceState.WAKENED, VoiceState.IDLE},
    VoiceState.FOLLOW_UP: {VoiceState.LISTENING, VoiceState.THINKING, VoiceState.IDLE},
}


class VoiceStateMachine:
    """Explicit FSM guarding wake-word gating and safe recovery to IDLE."""

    def __init__(self) -> None:
        self._state = VoiceState.IDLE

    @property
    def state(self) -> VoiceState:
        return self._state

    @property
    def wake_detection_enabled(self) -> bool:
        """Disable wake word detection during playback/thinking to prevent self-triggering."""
        return self._state == VoiceState.IDLE

    def transition(self, target: VoiceState, reason: str = "") -> VoiceState:
        if target == self._state:
            return self._state
        if target not in _ALLOWED_TRANSITIONS[self._state]:
            logger.warning(
                "Unexpected FSM transition %s -> %s (%s); forcing reset if IDLE",
                self._state.value,
                target.value,
                reason,
            )
            if target != VoiceState.IDLE:
                raise ValueError(f"Invalid transition {self._state} -> {target}")
        logger.debug("FSM: %s -> %s (%s)", self._state.value, target.value, reason)
        self._state = target
        return self._state

    def reset(self, reason: str = "reset") -> None:
        self._state = VoiceState.IDLE
        logger.debug("FSM reset to IDLE (%s)", reason)
