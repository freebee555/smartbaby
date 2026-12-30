from __future__ import annotations

import logging
from collections.abc import AsyncIterator

import websockets

from common.protocol import HubCommand, SatelliteEventType, SatelliteMessage

logger = logging.getLogger(__name__)


class HubClient:
    """Lightweight WebSocket client supporting request/reply and pipelined streaming TTS."""

    def __init__(self, hub_ws_url: str, room_id: str) -> None:
        self.hub_ws_url = hub_ws_url
        self.room_id = room_id
        self._ws = None

    async def connect(self) -> None:
        if self._ws is None:
            self._ws = await websockets.connect(self.hub_ws_url, max_size=16 * 1024 * 1024)
            logger.info("Connected satellite (room=%s) to hub %s", self.room_id, self.hub_ws_url)

    async def close(self) -> None:
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None

    async def send_event(self, message: SatelliteMessage) -> HubCommand:
        if self._ws is None:
            await self.connect()
        assert self._ws is not None
        try:
            await self._ws.send(message.model_dump_json())
            raw = await self._ws.recv()
            return HubCommand.model_validate_json(raw)
        except Exception:
            await self.close()
            await self.connect()
            assert self._ws is not None
            await self._ws.send(message.model_dump_json())
            raw = await self._ws.recv()
            return HubCommand.model_validate_json(raw)

    async def stream_utterance(self, message: SatelliteMessage) -> AsyncIterator[HubCommand]:
        """Send UTTERANCE_AUDIO and yield streamed HubCommands until is_final=True."""
        if self._ws is None:
            await self.connect()
        assert self._ws is not None
        try:
            await self._ws.send(message.model_dump_json())
        except Exception:
            await self.close()
            await self.connect()
            assert self._ws is not None
            await self._ws.send(message.model_dump_json())

        while True:
            raw = await self._ws.recv()
            cmd = HubCommand.model_validate_json(raw)
            yield cmd
            if cmd.is_final:
                break

    async def send_barge_in(self, wake_word: str | None = None) -> None:
        """Notify Hub to cancel remaining TTS synthesis and reset WS so no stale chunks bleed over."""
        if self._ws is not None:
            try:
                msg = SatelliteMessage(
                    type=SatelliteEventType.BARGE_IN,
                    room_id=self.room_id,
                    wake_word=wake_word,
                )
                await self._ws.send(msg.model_dump_json())
            except Exception:
                pass
        # Closing the local loopback WS guarantees clean frame alignment for the next turn
        await self.close()
