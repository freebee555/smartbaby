from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from common.config import load_yaml
from common.logging_setup import MetadataLogger
from common.protocol import (
    HubCommand,
    HubCommandType,
    SatelliteEventType,
    SatelliteMessage,
)
from hub.mac_client import MacStudioClient
from hub.memory import RoomMemoryStore
from hub.router import IntentRouter, RouteOutcome
from hub.text_split import split_for_streaming_tts
from tools.ha_tool import HomeAssistantTool
from tools.info_tool import InfoTool
from tools.registry import ToolRegistry
from tools.sonos_tool import SonosTool
from tools.web_search_tool import WebSearchTool

logger = logging.getLogger("smartbaby.hub")


class SimulateTextRequest(BaseModel):
    text: str
    room_id: str = "living_room"
    synthesize_tts: bool = True


class HubRuntime:
    """Central coordinator tying together MacStudioClient, Router, Tools, Ducking, and Metadata logging."""

    def __init__(self, settings_path: str | Path, config_dir: Path | None = None) -> None:
        settings_file = Path(settings_path).resolve()
        cfg_dir = config_dir or settings_file.parent
        self.settings = load_yaml(settings_file)

        devices_file = cfg_dir / "devices.yaml"
        if not devices_file.exists():
            devices_file = cfg_dir / "devices.example.yaml"
        self.devices_cfg = load_yaml(devices_file) if devices_file.exists() else {}

        fast_rules_file = cfg_dir / "fast_rules.yaml"
        fast_rules_cfg = load_yaml(fast_rules_file) if fast_rules_file.exists() else {}

        self.hub_cfg = self.settings.get("hub", {})
        self.ducking_cfg = self.hub_cfg.get("ducking", {})
        self.follow_up_sec = float(
            self.settings.get("satellite", {}).get("vad", {}).get("follow_up_window_sec", 6.0)
        )

        self.mac_client = MacStudioClient(self.settings["mac_studio"])
        self.memory = RoomMemoryStore(ttl_sec=int(self.hub_cfg.get("context_ttl_sec", 60)))

        default_city = str(self.hub_cfg.get("default_city", "北京")).strip() or "北京"
        self.sonos_tool = SonosTool(self.devices_cfg.get("rooms", {}))
        self.ha_tool = HomeAssistantTool(
            self.settings.get("home_assistant", {}),
            self.devices_cfg,
        )
        self.info_tool = InfoTool(self.settings.get("home_assistant", {}))
        self.web_search_tool = WebSearchTool(
            self.settings.get("web_search", {}),
            default_city=default_city,
        )

        self.registry = ToolRegistry()
        self.registry.register(self.sonos_tool)
        if self.ha_tool.enabled:
            self.registry.register(self.ha_tool)
        self.registry.register(self.info_tool)
        if self.web_search_tool.enabled:
            self.registry.register(self.web_search_tool)

        self.router = IntentRouter(
            fast_rules=fast_rules_cfg.get("rules", []),
            registry=self.registry,
            mac_client=self.mac_client,
            memory=self.memory,
            rooms_config=self.devices_cfg.get("rooms", {}),
            default_city=default_city,
        )

        log_file = self.settings.get("logging", {}).get("metadata_log_file")
        self.metadata_log_path = Path(log_file) if log_file else None
        self.meta_logger = MetadataLogger(log_file=log_file)

    async def on_wake_detected(self, msg: SatelliteMessage) -> HubCommand:
        extra = msg.extra or {}
        self.meta_logger.log_event(
            "wake_detected",
            room_id=msg.room_id,
            wake_word=msg.wake_word,
            wake_score=msg.wake_score,
            rms_db=extra.get("rms_db"),
        )
        if self.ducking_cfg.get("enabled", True):
            duck_vol = int(self.ducking_cfg.get("duck_volume", 15))
            asyncio.create_task(self.sonos_tool.duck_room(msg.room_id, duck_volume=duck_vol))
        return HubCommand(type=HubCommandType.PLAY_CACHE, room_id=msg.room_id, cache_key="wake_ding")

    # Phonetic homophone / Southern-Mandarin near-match patterns for Stage-2 ASR wake verification.
    # KWS already verified the acoustic wake phonemes; Stage-2 ASR filters unrelated TV/music speech
    # while tolerating front/back nasal (-in/-ing, -an/-ang) and tone drift on isolated wake words.
    _WAKE_ASR_PATTERNS: dict[str, re.Pattern[str]] = {
        # Match either near-homophone 3-char wake or clear "叮当/丁当" core when background music masks "小"
        "小叮当": re.compile(r"(?:小[叮丁订定钉盯金精斤今听][当丹单担铛咚东]|叮当|丁当)"),
        "小宝小宝": re.compile(r"(?:小[宝保包报抱]小[宝保包报抱]|宝小宝)"),
        "小花小花": re.compile(r"(?:小[花华划画话]小[花华划画话]|花小花)"),
    }

    @classmethod
    def _wake_matches_asr(cls, expected_wake: str, asr_text: str) -> bool:
        clean_expected = re.sub(r"[，。！？、,.!?\s]+", "", expected_wake.strip())
        clean_asr = re.sub(r"[，。！？、,.!?\s]+", "", asr_text.strip())
        if not clean_expected:
            return True
        if not clean_asr:
            return False
        if clean_expected in clean_asr:
            return True
        pattern = cls._WAKE_ASR_PATTERNS.get(clean_expected)
        if pattern is not None and pattern.search(clean_asr):
            return True
        return False

    async def on_wake_verify(self, msg: SatelliteMessage) -> HubCommand:
        """Secondary Qwen3-ASR verification of KWS pre-roll audio to filter TV/music false triggers."""
        expected = str(msg.wake_word or "").strip()
        if not msg.audio_b64:
            return await self.on_wake_detected(msg)

        wav_bytes = base64.b64decode(msg.audio_b64)
        t0 = time.perf_counter()
        asr_text = ""
        fallback_reason: str | None = None
        try:
            stt = await self.mac_client.transcribe(wav_bytes, language="zh")
            asr_text = str(stt.get("text", "")).strip()
            accepted = self._wake_matches_asr(expected, asr_text)
        except Exception as exc:
            # Fail open if Mac Studio is temporarily unreachable so local fallback still works
            fallback_reason = f"{type(exc).__name__}: {exc}"
            accepted = True
            logger.warning("Wake ASR verify failed (%s); failing open for '%s'", fallback_reason, expected)

        verify_ms = int((time.perf_counter() - t0) * 1000)
        extra = msg.extra or {}
        self.meta_logger.log_event(
            "wake_verify",
            room_id=msg.room_id,
            wake_word=expected,
            wake_score=msg.wake_score,
            rms_db=extra.get("rms_db"),
            asr_text=asr_text,
            accepted=accepted,
            verify_ms=verify_ms,
            fallback=fallback_reason,
        )

        if not accepted:
            logger.info(
                "Wake false-trigger rejected by Qwen3-ASR: expected=%r, asr=%r (%dms)",
                expected,
                asr_text,
                verify_ms,
            )
            return HubCommand(
                type=HubCommandType.RETURN_IDLE,
                room_id=msg.room_id,
                text=asr_text,
                is_final=True,
            )

        if self.ducking_cfg.get("enabled", True):
            duck_vol = int(self.ducking_cfg.get("duck_volume", 15))
            asyncio.create_task(self.sonos_tool.duck_room(msg.room_id, duck_volume=duck_vol))
        return HubCommand(
            type=HubCommandType.PLAY_CACHE,
            room_id=msg.room_id,
            cache_key="wake_ding",
            text=asr_text,
            is_final=True,
        )

    def get_wake_stats(self) -> dict[str, Any]:
        """Compute KWS trigger frequency and ASR secondary-verification correction rate from events.jsonl."""
        now_utc = datetime.now(timezone.utc)
        cutoff_24h = now_utc - timedelta(hours=24)

        total_verified = 0
        accepted = 0
        rejected = 0
        unverified_direct = 0
        triggers_24h = 0
        rejected_24h = 0
        verify_ms_list: list[int] = []
        by_keyword: dict[str, dict[str, Any]] = {}
        recent_rejected: list[dict[str, Any]] = []

        if self.metadata_log_path and self.metadata_log_path.exists():
            for raw_line in self.metadata_log_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue

                etype = ev.get("event")
                if etype not in ("wake_verify", "wake_detected"):
                    continue

                ts_raw = ev.get("ts")
                in_24h = False
                if ts_raw:
                    try:
                        ts = datetime.fromisoformat(str(ts_raw))
                        if ts.tzinfo is None:
                            ts = ts.replace(tzinfo=timezone.utc)
                        in_24h = ts >= cutoff_24h
                    except ValueError:
                        pass

                kw = str(ev.get("wake_word") or "unknown")
                bucket = by_keyword.setdefault(
                    kw, {"triggers": 0, "accepted": 0, "rejected": 0, "correction_rate_pct": 0.0}
                )
                bucket["triggers"] += 1
                if in_24h:
                    triggers_24h += 1

                if etype == "wake_detected":
                    unverified_direct += 1
                    bucket["accepted"] += 1
                elif etype == "wake_verify":
                    total_verified += 1
                    if isinstance(ev.get("verify_ms"), (int, float)):
                        verify_ms_list.append(int(ev["verify_ms"]))
                    if ev.get("accepted"):
                        accepted += 1
                        bucket["accepted"] += 1
                    else:
                        rejected += 1
                        bucket["rejected"] += 1
                        if in_24h:
                            rejected_24h += 1
                        recent_rejected.append(
                            {
                                "ts": ts_raw,
                                "room_id": ev.get("room_id"),
                                "wake_word": kw,
                                "asr_text": ev.get("asr_text"),
                                "verify_ms": ev.get("verify_ms"),
                            }
                        )

        for bucket in by_keyword.values():
            denom = bucket["accepted"] + bucket["rejected"]
            bucket["correction_rate_pct"] = round(bucket["rejected"] * 100.0 / denom, 2) if denom else 0.0

        corr_rate = round(rejected * 100.0 / total_verified, 2) if total_verified else 0.0
        avg_verify_ms = round(sum(verify_ms_list) / len(verify_ms_list), 1) if verify_ms_list else 0.0

        return {
            "total_kws_triggers": total_verified + unverified_direct,
            "verified_total": total_verified,
            "verified_accepted": accepted,
            "verified_rejected": rejected,
            "correction_rate_pct": corr_rate,
            "avg_verify_ms": avg_verify_ms,
            "last_24h": {
                "triggers": triggers_24h,
                "rejected": rejected_24h,
                "triggers_per_hour": round(triggers_24h / 24.0, 2),
            },
            "by_keyword": by_keyword,
            "recent_rejected": recent_rejected[-10:],
        }

    async def on_session_end(self, room_id: str) -> None:
        if self.ducking_cfg.get("enabled", True):
            delay = float(self.ducking_cfg.get("restore_delay_sec", 0.4))
            if delay > 0:
                await asyncio.sleep(delay)
            await self.sonos_tool.restore_room(room_id)

    async def process_audio_bytes(
        self,
        wav_bytes: bytes,
        room_id: str,
        vad_duration_ms: int | None = None,
        synthesize_tts: bool = True,
    ) -> tuple[HubCommand, dict[str, Any]]:
        t0 = time.perf_counter()
        try:
            stt = await self.mac_client.transcribe(wav_bytes, language="zh")
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            logger.warning("Mac Studio STT failed: %s", err_msg)
            self.meta_logger.log_event("stt_error", room_id=room_id, error=err_msg)
            return (
                HubCommand(type=HubCommandType.PLAY_CACHE, room_id=room_id, cache_key="offline"),
                {"error": err_msg},
            )

        text = str(stt.get("text", "")).strip()
        stt_ms = int(stt.get("duration_ms", 0))
        return await self.process_text(
            text=text,
            room_id=room_id,
            stt_ms=stt_ms,
            vad_duration_ms=vad_duration_ms,
            synthesize_tts=synthesize_tts,
            started_at=t0,
        )

    async def process_text(
        self,
        text: str,
        room_id: str,
        stt_ms: int = 0,
        vad_duration_ms: int | None = None,
        synthesize_tts: bool = True,
        started_at: float | None = None,
        wake_word: str | None = None,
    ) -> tuple[HubCommand, dict[str, Any]]:
        t0 = started_at or time.perf_counter()
        try:
            outcome = await self.router.handle_text(text, room_id, wake_word=wake_word)
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            logger.exception("Router/LLM handling failed: %s", err_msg)
            self.meta_logger.log_event("route_error", room_id=room_id, stt_text=text, error=err_msg)
            return (
                HubCommand(type=HubCommandType.PLAY_CACHE, room_id=room_id, cache_key="offline"),
                {"stt_text": text, "error": err_msg},
            )

        tts_ms = 0
        cmd: HubCommand
        if outcome.reply_cache and not outcome.needs_follow_up:
            cmd = HubCommand(
                type=HubCommandType.PLAY_CACHE,
                room_id=room_id,
                cache_key=outcome.reply_cache,
                text=outcome.reply_text,
            )
        elif synthesize_tts:
            t_tts = time.perf_counter()
            try:
                wav = await self.mac_client.synthesize(outcome.reply_text)
                tts_ms = int((time.perf_counter() - t_tts) * 1000)
                cmd = HubCommand(
                    type=HubCommandType.PLAY_AUDIO,
                    room_id=room_id,
                    audio_b64=base64.b64encode(wav).decode("ascii"),
                    text=outcome.reply_text,
                    follow_up_sec=self.follow_up_sec if outcome.needs_follow_up else None,
                )
            except Exception as exc:
                logger.warning("Mac Studio TTS failed: %s", exc)
                cmd = HubCommand(
                    type=HubCommandType.PLAY_CACHE,
                    room_id=room_id,
                    cache_key="done",
                    text=outcome.reply_text,
                )
        else:
            cmd = HubCommand(
                type=HubCommandType.RETURN_IDLE,
                room_id=room_id,
                text=outcome.reply_text,
                follow_up_sec=self.follow_up_sec if outcome.needs_follow_up else None,
            )

        total_ms = int((time.perf_counter() - t0) * 1000)
        meta = {
            "room_id": room_id,
            "vad_duration_ms": vad_duration_ms,
            "stt_text": text,
            "stt_ms": stt_ms,
            "route_path": outcome.path,
            "tool": outcome.tool_name,
            "blocked": outcome.blocked,
            "route_ms": outcome.duration_ms,
            "tts_ms": tts_ms,
            "total_ms": total_ms,
            "reply_text": outcome.reply_text,
            "reply_cache": outcome.reply_cache,
            "needs_follow_up": outcome.needs_follow_up,
        }
        self.meta_logger.log_event("utterance_processed", **meta)
        return cmd, meta

    async def stream_utterance_to_ws(
        self,
        websocket: WebSocket,
        room_id: str,
        wav_bytes: bytes | None = None,
        text_override: str | None = None,
        wake_word: str | None = None,
        one_shot: bool = False,
        rms_db: float | None = None,
        vad_duration_ms: int | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        """Process an utterance and stream TTS sentence chunks over WebSocket as soon as each finishes."""
        t0 = time.perf_counter()
        stt_ms = 0
        if text_override is not None:
            text = text_override.strip()
        elif wav_bytes:
            try:
                stt = await self.mac_client.transcribe(wav_bytes, language="zh")
                text = str(stt.get("text", "")).strip()
                stt_ms = int(stt.get("duration_ms", 0))
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                logger.warning("Mac Studio STT failed: %s", err_msg)
                self.meta_logger.log_event("stt_error", room_id=room_id, error=err_msg)
                await websocket.send_json(
                    HubCommand(
                        type=HubCommandType.PLAY_CACHE,
                        room_id=room_id,
                        cache_key="offline",
                        is_final=True,
                    ).model_dump()
                )
                return
        else:
            await websocket.send_json(
                HubCommand(
                    type=HubCommandType.PLAY_CACHE,
                    room_id=room_id,
                    cache_key="not_heard",
                    is_final=True,
                ).model_dump()
            )
            return

        try:
            outcome = await self.router.handle_text(text, room_id, wake_word=wake_word)
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            logger.exception("Router/LLM handling failed: %s", err_msg)
            self.meta_logger.log_event("route_error", room_id=room_id, stt_text=text, error=err_msg)
            await websocket.send_json(
                HubCommand(
                    type=HubCommandType.PLAY_CACHE,
                    room_id=room_id,
                    cache_key="offline",
                    is_final=True,
                ).model_dump()
            )
            return

        if outcome.reply_cache and not outcome.needs_follow_up:
            await websocket.send_json(
                HubCommand(
                    type=HubCommandType.PLAY_CACHE,
                    room_id=room_id,
                    cache_key=outcome.reply_cache,
                    text=outcome.reply_text,
                    is_final=True,
                ).model_dump()
            )
            self.meta_logger.log_event(
                "utterance_processed",
                room_id=room_id,
                vad_duration_ms=vad_duration_ms,
                rms_db=rms_db,
                stt_text=text,
                stt_ms=stt_ms,
                route_path=outcome.path,
                tool=outcome.tool_name,
                blocked=outcome.blocked,
                route_ms=outcome.duration_ms,
                tts_ms=0,
                first_tts_ms=0,
                tts_chunks=0,
                total_ms=int((time.perf_counter() - t0) * 1000),
                reply_text=outcome.reply_text,
                reply_cache=outcome.reply_cache,
                needs_follow_up=outcome.needs_follow_up,
            )
            return

        chunks = split_for_streaming_tts(outcome.reply_text)
        total_tts_ms = 0
        first_tts_ms = 0
        sent_chunks = 0
        cancelled = False

        for idx, sentence in enumerate(chunks):
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                logger.info(
                    "Streaming TTS cancelled by barge-in before chunk %d/%d (room=%s)",
                    idx + 1,
                    len(chunks),
                    room_id,
                )
                break

            is_last = idx == len(chunks) - 1
            t_tts = time.perf_counter()
            try:
                wav = await self.mac_client.synthesize(sentence)
                chunk_ms = int((time.perf_counter() - t_tts) * 1000)
                total_tts_ms += chunk_ms
                if idx == 0:
                    first_tts_ms = chunk_ms
            except Exception as exc:
                logger.warning("Mac Studio streaming TTS failed on chunk %d: %s", idx, exc)
                if sent_chunks == 0:
                    await websocket.send_json(
                        HubCommand(
                            type=HubCommandType.PLAY_CACHE,
                            room_id=room_id,
                            cache_key="done",
                            text=outcome.reply_text,
                            is_final=True,
                        ).model_dump()
                    )
                else:
                    await websocket.send_json(
                        HubCommand(
                            type=HubCommandType.RETURN_IDLE,
                            room_id=room_id,
                            chunk_index=idx,
                            is_final=True,
                        ).model_dump()
                    )
                break

            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                logger.info(
                    "Streaming TTS discarded chunk %d/%d after barge-in (room=%s)",
                    idx + 1,
                    len(chunks),
                    room_id,
                )
                break

            await websocket.send_json(
                HubCommand(
                    type=HubCommandType.PLAY_AUDIO,
                    room_id=room_id,
                    audio_b64=base64.b64encode(wav).decode("ascii"),
                    text=sentence,
                    follow_up_sec=(self.follow_up_sec if (is_last and outcome.needs_follow_up) else None),
                    chunk_index=idx,
                    is_final=is_last,
                ).model_dump()
            )
            sent_chunks += 1

        self.meta_logger.log_event(
            "utterance_processed",
            room_id=room_id,
            vad_duration_ms=vad_duration_ms,
            rms_db=rms_db,
            stt_text=text,
            stt_ms=stt_ms,
            route_path=outcome.path,
            tool=outcome.tool_name,
            blocked=outcome.blocked,
            route_ms=outcome.duration_ms,
            tts_ms=total_tts_ms,
            first_tts_ms=first_tts_ms,
            tts_chunks=sent_chunks,
            one_shot=one_shot,
            barge_in_cancelled=cancelled,
            total_ms=int((time.perf_counter() - t0) * 1000),
            reply_text=outcome.reply_text,
            reply_cache=None,
            needs_follow_up=outcome.needs_follow_up,
        )


def create_hub_app(settings_path: str | Path = "config/settings.yaml") -> FastAPI:
    runtime = HubRuntime(settings_path=settings_path)

    async def _sonos_recovery_loop() -> None:
        """Retry Sonos discovery/favorites after power outages when routers/speakers boot slower than VM."""
        while not runtime.sonos_tool.has_favorites():
            await asyncio.sleep(60.0)
            try:
                await runtime.sonos_tool.warmup()
            except Exception as exc:
                logger.warning("Background Sonos warmup retry failed: %s", exc)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await runtime.sonos_tool.warmup()
        recovery_task: asyncio.Task[None] | None = None
        if not runtime.sonos_tool.has_favorites():
            logger.info("Sonos favorites not cached at boot; scheduling background retry every 60s.")
            recovery_task = asyncio.create_task(_sonos_recovery_loop())
        try:
            yield
        finally:
            if recovery_task is not None:
                recovery_task.cancel()
                try:
                    await recovery_task
                except asyncio.CancelledError:
                    pass

    app = FastAPI(title="SmartBaby Hub", version="0.2.0", lifespan=lifespan)
    app.state.runtime = runtime

    @app.get("/health")
    async def health() -> dict[str, Any]:
        try:
            mac_health = await runtime.mac_client.health()
            mac_ok = mac_health.get("status") == "ok"
        except Exception as exc:
            mac_health = {"error": str(exc)}
            mac_ok = False
        return {
            "status": "ok" if mac_ok else "degraded",
            "role": "hub",
            "registered_tools": runtime.registry.list_names(),
            "mac_studio": mac_health,
        }

    @app.get("/api/v1/sonos/speakers")
    async def list_sonos_speakers() -> dict[str, Any]:
        speakers = await runtime.sonos_tool.list_speakers()
        return {"speakers": speakers}

    @app.get("/api/v1/sonos/favorites")
    async def list_sonos_favorites() -> dict[str, Any]:
        favorites = await runtime.sonos_tool.list_favorites()
        return {"favorites": favorites}

    @app.get("/api/v1/sonos/catalog")
    async def list_sonos_catalog() -> dict[str, Any]:
        return await runtime.sonos_tool.list_catalog()

    @app.get("/api/v1/ha/devices")
    async def list_ha_devices() -> dict[str, Any]:
        return {
            "enabled": runtime.ha_tool.enabled,
            "devices": runtime.ha_tool.list_whitelisted_devices(),
        }

    @app.get("/api/v1/stats/wake")
    async def wake_stats() -> dict[str, Any]:
        return runtime.get_wake_stats()

    @app.post("/api/v1/simulate/text")
    async def simulate_text(req: SimulateTextRequest) -> dict[str, Any]:
        cmd, meta = await runtime.process_text(
            text=req.text,
            room_id=req.room_id,
            synthesize_tts=req.synthesize_tts,
        )
        return {
            "command_type": cmd.type.value,
            "cache_key": cmd.cache_key,
            "audio_bytes": len(base64.b64decode(cmd.audio_b64)) if cmd.audio_b64 else 0,
            "meta": meta,
        }

    @app.post("/api/v1/simulate/audio")
    async def simulate_audio(
        file: UploadFile = File(...),
        room_id: str = Form(default="living_room"),
        synthesize_tts: bool = Form(default=True),
    ) -> dict[str, Any]:
        wav_bytes = await file.read()
        if not wav_bytes:
            raise HTTPException(status_code=400, detail="Empty audio upload")
        cmd, meta = await runtime.process_audio_bytes(
            wav_bytes=wav_bytes,
            room_id=room_id,
            synthesize_tts=synthesize_tts,
        )
        return {
            "command_type": cmd.type.value,
            "cache_key": cmd.cache_key,
            "audio_bytes": len(base64.b64decode(cmd.audio_b64)) if cmd.audio_b64 else 0,
            "meta": meta,
        }

    @app.websocket("/ws/satellite")
    async def satellite_ws(websocket: WebSocket) -> None:
        await websocket.accept()
        logger.info("Satellite connected from %s", websocket.client)
        active_tts_task: asyncio.Task[None] | None = None
        active_cancel_event: asyncio.Event | None = None

        async def _cancel_active_tts() -> None:
            nonlocal active_tts_task, active_cancel_event
            if active_cancel_event is not None:
                active_cancel_event.set()
            if active_tts_task is not None and not active_tts_task.done():
                active_tts_task.cancel()
                try:
                    await active_tts_task
                except asyncio.CancelledError:
                    pass
            active_tts_task = None
            active_cancel_event = None

        try:
            while True:
                raw = await websocket.receive_json()
                msg = SatelliteMessage.model_validate(raw)
                if msg.type == SatelliteEventType.BARGE_IN:
                    await _cancel_active_tts()
                    runtime.meta_logger.log_event(
                        "barge_in",
                        room_id=msg.room_id,
                        wake_word=msg.wake_word,
                    )
                elif msg.type == SatelliteEventType.WAKE_DETECTED:
                    await _cancel_active_tts()
                    cmd = await runtime.on_wake_detected(msg)
                    await websocket.send_json(cmd.model_dump())
                elif msg.type == SatelliteEventType.WAKE_VERIFY:
                    await _cancel_active_tts()
                    cmd = await runtime.on_wake_verify(msg)
                    await websocket.send_json(cmd.model_dump())
                elif msg.type == SatelliteEventType.UTTERANCE_AUDIO:
                    await _cancel_active_tts()
                    cancel_ev = asyncio.Event()
                    active_cancel_event = cancel_ev
                    wav_bytes = base64.b64decode(msg.audio_b64) if msg.audio_b64 else None
                    extra = msg.extra or {}
                    text_override = extra.get("text_override")
                    wake_word = msg.wake_word or extra.get("wake_word")
                    one_shot = bool(extra.get("one_shot", False))
                    rms_db = extra.get("rms_db")
                    active_tts_task = asyncio.create_task(
                        runtime.stream_utterance_to_ws(
                            websocket=websocket,
                            room_id=msg.room_id,
                            wav_bytes=wav_bytes,
                            text_override=text_override,
                            wake_word=wake_word,
                            one_shot=one_shot,
                            rms_db=rms_db,
                            vad_duration_ms=msg.vad_duration_ms,
                            cancel_event=cancel_ev,
                        )
                    )
                elif msg.type == SatelliteEventType.SESSION_END:
                    await _cancel_active_tts()
                    await runtime.on_session_end(msg.room_id)
                    await websocket.send_json(
                        HubCommand(type=HubCommandType.RETURN_IDLE, room_id=msg.room_id).model_dump()
                    )
                elif msg.type == SatelliteEventType.HEARTBEAT:
                    await websocket.send_json(
                        HubCommand(type=HubCommandType.RETURN_IDLE, room_id=msg.room_id).model_dump()
                    )
        except WebSocketDisconnect:
            await _cancel_active_tts()
            logger.info("Satellite disconnected")

    return app
