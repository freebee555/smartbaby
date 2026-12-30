from __future__ import annotations

import asyncio
import base64
from collections import deque
import io
import logging
import queue
import re
import signal
import time
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

from common.protocol import (
    HubCommand,
    HubCommandType,
    SatelliteEventType,
    SatelliteMessage,
)
from satellite.hub_client import HubClient
from satellite.state_machine import VoiceState, VoiceStateMachine
from satellite.wakeword import SherpaOnnxWakeWordEngine, SileroVadDetector, WakeHit

logger = logging.getLogger("smartbaby.satellite")


def pcm_float32_to_wav_bytes(samples: np.ndarray, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, samples, sample_rate, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def calc_rms_db(samples: np.ndarray) -> float:
    if samples.size == 0:
        return -120.0
    rms = float(np.sqrt(np.mean(np.square(samples, dtype=np.float64)) + 1e-12))
    return round(float(20.0 * np.log10(rms + 1e-12)), 1)


_WAKE_STRIP_PATTERNS: dict[str, re.Pattern[str]] = {
    "小叮当": re.compile(r"^.{0,2}?(?:小[叮丁订定钉盯金精斤今听][当丹单担铛咚东]|叮当|丁当)[啊呀呢啦哦哇吧，,。！？!、\s]*"),
    "小宝小宝": re.compile(r"^.{0,2}?(?:小[宝保包报抱][，,\s]*小[宝保包报抱]|宝[，,\s]*小宝)[啊呀呢啦哦哇吧，,。！？!、\s]*"),
    "小花小花": re.compile(r"^.{0,2}?(?:小[花华划画话][，,\s]*小[花华划画话]|花[，,\s]*小花)[啊呀呢啦哦哇吧，,。！？!、\s]*"),
}


def has_trailing_command(asr_text: str | None, wake_word: str) -> bool:
    """Return True if Stage-2 wake ASR text already contains command words after the wake word."""
    if not asr_text:
        return False
    text = asr_text.strip()
    if not text:
        return False
    pattern = _WAKE_STRIP_PATTERNS.get(wake_word.strip())
    if pattern is not None:
        rest = pattern.sub("", text, count=1)
    else:
        rest = re.sub(rf"^{re.escape(wake_word.strip())}[啊呀呢啦哦哇吧，,。！？!、\s]*", "", text)
    clean_rest = re.sub(r"[，。！？、,.!?\s啊呀呢啦哦哇吧]+", "", rest)
    return len(clean_rest) >= 1


class AudioListener:
    """PipeWire audio capture/playback loop with USB reconnect watchdog, KWS (with Debounce,
    per-keyword thresholds & SIGHUP hot-reload), Silero VAD, One-Shot continuous speech,
    pipelined sentence-streaming TTS playback, and hardware-AEC Barge-in interruption.

    Audio frames remain strictly in memory and are never persisted to disk.
    """

    def __init__(self, settings: dict[str, Any]) -> None:
        sat_cfg = settings.get("satellite", {})
        self.room_id = str(sat_cfg.get("room_id", "living_room"))
        self.audio_cfg = sat_cfg.get("audio", {})
        self.wake_cfg = sat_cfg.get("wake_word", {})
        self.vad_cfg = sat_cfg.get("vad", {})
        self.cache_dir = Path(sat_cfg.get("audio_cache_dir", "assets/audio_cache"))

        self.sample_rate = int(self.audio_cfg.get("sample_rate", 16000))
        self.chunk_ms = int(self.audio_cfg.get("chunk_ms", 32))
        self.chunk_samples = int(self.sample_rate * self.chunk_ms / 1000)
        self.reconnect_interval = float(self.audio_cfg.get("reconnect_interval_sec", 3.0))
        self.input_gain_db = float(self.audio_cfg.get("input_gain_db", 10.0))
        self._input_gain_linear = float(10.0 ** (self.input_gain_db / 20.0))
        self.barge_in_enabled = bool(self.audio_cfg.get("barge_in", True))
        self.barge_in_guard_sec = float(self.audio_cfg.get("barge_in_guard_sec", 0.4))

        self.debounce_sec = float(self.wake_cfg.get("debounce_sec", 0.8))
        self.one_shot_enabled = bool(self.wake_cfg.get("one_shot_enabled", True))
        self.one_shot_probe_sec = float(self.wake_cfg.get("one_shot_probe_sec", 0.35))
        self.verify_wake_with_asr = bool(self.wake_cfg.get("verify_wake_with_asr", True))
        self.pre_roll_sec = float(self.wake_cfg.get("pre_roll_sec", 1.5))
        self._pre_roll_maxlen = max(10, int(round(self.pre_roll_sec * 1000.0 / max(1, self.chunk_ms))))
        self._last_wake_ts: float = 0.0
        self._reload_requested = False

        self.max_record_sec = float(self.vad_cfg.get("max_record_sec", 9.0))
        self.silence_timeout_sec = float(self.vad_cfg.get("silence_timeout_sec", 1.0))
        self.follow_up_window_sec = float(self.vad_cfg.get("follow_up_window_sec", 6.0))

        self.fsm = VoiceStateMachine()
        self.hub_client = HubClient(
            hub_ws_url=str(sat_cfg.get("hub_ws_url", "ws://127.0.0.1:8765/ws/satellite")),
            room_id=self.room_id,
        )
        self.kws = SherpaOnnxWakeWordEngine(
            model_dir=self.wake_cfg["model_dir"],
            keywords_file=self.wake_cfg["keywords_file"],
            threshold=float(self.wake_cfg.get("threshold", 0.25)),
            keywords_score=float(self.wake_cfg.get("keywords_score", 1.5)),
            num_threads=int(self.wake_cfg.get("num_threads", 1)),
            max_active_paths=int(self.wake_cfg.get("max_active_paths", 12)),
            sample_rate=self.sample_rate,
        )
        vad_model_path = self.vad_cfg.get(
            "model_path",
            str(Path(self.wake_cfg["model_dir"]).parent / "silero_vad.onnx"),
        )
        self.vad = SileroVadDetector(
            model_path=vad_model_path,
            threshold=float(self.vad_cfg.get("threshold", 0.5)),
            min_silence_duration=self.silence_timeout_sec,
            max_speech_duration=self.max_record_sec,
            sample_rate=self.sample_rate,
        )

    def request_reload(self) -> None:
        self._reload_requested = True

    def _maybe_reload_kws(self) -> None:
        if not self._reload_requested:
            return
        self._reload_requested = False
        try:
            words = self.kws.reload()
            logger.info("Hot-reloaded wake words via SIGHUP: %s", words)
        except Exception as exc:
            logger.error("Failed to hot-reload wake words: %s", exc)

    def _accept_wake_hit(self, hit: WakeHit | None) -> WakeHit | None:
        if hit is None:
            return None
        now = time.monotonic()
        if (now - self._last_wake_ts) < self.debounce_sec:
            logger.debug(
                "Ignored duplicate wake hit '%s' within %.2fs debounce window",
                hit.keyword,
                self.debounce_sec,
            )
            return None
        self._last_wake_ts = now
        return hit

    @staticmethod
    def _find_device(hint: str | None, is_input: bool) -> int | None:
        import sounddevice as sd

        if not hint:
            return None
        key = "max_input_channels" if is_input else "max_output_channels"
        for idx, dev in enumerate(sd.query_devices()):
            if dev.get(key, 0) > 0 and hint.lower() in str(dev.get("name", "")).lower():
                return idx
        return None

    @staticmethod
    def _drain_queue(audio_queue: queue.Queue[np.ndarray]) -> None:
        while not audio_queue.empty():
            try:
                audio_queue.get_nowait()
            except queue.Empty:
                break

    async def _play_wav_bytes(
        self,
        wav_bytes: bytes,
        output_device: int | None,
        audio_queue: queue.Queue[np.ndarray] | None = None,
        allow_barge_in: bool = False,
        guard_sec: float | None = None,
    ) -> WakeHit | None:
        import sounddevice as sd

        data, sr = sf.read(io.BytesIO(wav_bytes), dtype="float32", always_2d=False)
        duration_sec = float(len(data)) / float(sr) if sr else 0.0
        use_guard = self.barge_in_guard_sec if guard_sec is None else max(0.0, float(guard_sec))

        if not (allow_barge_in and self.barge_in_enabled and audio_queue is not None and duration_sec > use_guard):
            await asyncio.to_thread(sd.play, data, samplerate=sr, device=output_device, blocking=True)
            return None

        if use_guard > 0:
            self.kws.reset()
            self._drain_queue(audio_queue)
        started_at = time.monotonic()
        expected_end = started_at + duration_sec + 0.08
        sd.play(data, samplerate=sr, device=output_device, blocking=False)

        try:
            while time.monotonic() < expected_end:
                try:
                    chunk = await asyncio.to_thread(audio_queue.get, True, 0.05)
                except queue.Empty:
                    try:
                        stream = sd.get_stream()
                        if stream is None or not stream.active:
                            break
                    except Exception:
                        break
                    continue

                if use_guard > 0 and (time.monotonic() - started_at) < use_guard:
                    continue

                hit = self._accept_wake_hit(self.kws.process_chunk(chunk))
                if hit is not None:
                    logger.info("Barge-in triggered during playback: %s (score=%.2f)", hit.keyword, hit.score)
                    sd.stop()
                    return hit
            return None
        finally:
            if use_guard > 0:
                self.kws.reset()

    async def _play_cache(
        self,
        cache_key: str,
        output_device: int | None,
        audio_queue: queue.Queue[np.ndarray] | None = None,
        allow_barge_in: bool = False,
    ) -> WakeHit | None:
        wav_path = self.cache_dir / f"{cache_key}.wav"
        if not wav_path.exists():
            logger.warning("Audio cache missing: %s", wav_path)
            return None
        return await self._play_wav_bytes(
            wav_path.read_bytes(),
            output_device,
            audio_queue=audio_queue,
            allow_barge_in=allow_barge_in,
        )

    async def _execute_streaming_utterance(
        self,
        utterance_msg: SatelliteMessage,
        output_device: int | None,
        audio_queue: queue.Queue[np.ndarray],
    ) -> tuple[float | None, WakeHit | None]:
        """Play sentence chunks as soon as each arrives while Hub synthesizes remaining sentences."""
        cmd_queue: asyncio.Queue[HubCommand | None] = asyncio.Queue()
        stream_err: list[Exception] = []

        async def _producer() -> None:
            try:
                async for cmd in self.hub_client.stream_utterance(utterance_msg):
                    await cmd_queue.put(cmd)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                stream_err.append(exc)
            finally:
                await cmd_queue.put(None)

        producer_task = asyncio.create_task(_producer())
        follow_up_sec: float | None = None
        barge_hit: WakeHit | None = None
        entered_speaking = False

        try:
            while True:
                cmd = await cmd_queue.get()
                if cmd is None:
                    break
                if not entered_speaking:
                    self.fsm.transition(VoiceState.SPEAKING, reason=cmd.type.value)
                    entered_speaking = True

                if cmd.type == HubCommandType.PLAY_CACHE and cmd.cache_key:
                    barge_hit = await self._play_cache(
                        cmd.cache_key,
                        output_device,
                        audio_queue=audio_queue,
                        allow_barge_in=False,
                    )
                elif cmd.type == HubCommandType.PLAY_AUDIO and cmd.audio_b64:
                    chunk_guard = self.barge_in_guard_sec if cmd.chunk_index == 0 else 0.0
                    barge_hit = await self._play_wav_bytes(
                        base64.b64decode(cmd.audio_b64),
                        output_device,
                        audio_queue=audio_queue,
                        allow_barge_in=True,
                        guard_sec=chunk_guard,
                    )

                if barge_hit is not None:
                    producer_task.cancel()
                    try:
                        await producer_task
                    except asyncio.CancelledError:
                        pass
                    await self.hub_client.send_barge_in(barge_hit.keyword)
                    return None, barge_hit

                if cmd.is_final:
                    follow_up_sec = cmd.follow_up_sec
                    break

            if stream_err and not entered_speaking:
                raise stream_err[0]
            return follow_up_sec, None
        finally:
            if not producer_task.done():
                producer_task.cancel()
                try:
                    await producer_task
                except asyncio.CancelledError:
                    pass
            self.kws.reset()
            self.vad.reset()

    async def _probe_one_shot(
        self,
        audio_queue: queue.Queue[np.ndarray],
    ) -> tuple[bool, list[np.ndarray]]:
        """Probe incoming audio right after wake word to detect continuous One-Shot speech.

        Returns (is_continuing_speech, buffered_chunks). If user kept speaking immediately after
        saying '小叮当', we skip the blocking wake ding and capture their command seamlessly.
        """
        self.vad.reset()
        buffered: list[np.ndarray] = []
        started = time.monotonic()
        speech_detected = False

        while (time.monotonic() - started) < self.one_shot_probe_sec:
            remaining = max(0.02, self.one_shot_probe_sec - (time.monotonic() - started))
            try:
                chunk = await asyncio.to_thread(audio_queue.get, True, min(0.05, remaining))
            except queue.Empty:
                continue
            buffered.append(chunk)
            self.vad.accept_waveform(chunk)
            if self.vad.is_speech_detected() or self.vad.has_completed_segments():
                speech_detected = True
                break

        return speech_detected, buffered

    async def _capture_utterance(
        self,
        audio_queue: queue.Queue[np.ndarray],
        wait_speech_timeout: float,
        initial_chunks: list[np.ndarray] | None = None,
        speech_already_started: bool = False,
    ) -> tuple[np.ndarray | None, int]:
        if not initial_chunks:
            self.vad.reset()
        collected: list[np.ndarray] = list(initial_chunks) if initial_chunks else []
        started = time.monotonic()
        speech_started_at: float | None = started if speech_already_started else None

        # If Silero VAD already completed a short One-Shot segment during the probe window, return immediately
        if speech_already_started and self.vad.has_completed_segments():
            segments = self.vad.pop_completed_segments()
            if segments:
                return np.concatenate(segments), 0

        while True:
            elapsed = time.monotonic() - started
            if speech_started_at is None and elapsed >= wait_speech_timeout:
                return None, int(elapsed * 1000)
            if speech_started_at is not None and (time.monotonic() - speech_started_at) >= self.max_record_sec:
                break

            try:
                chunk = await asyncio.to_thread(audio_queue.get, True, 0.1)
            except queue.Empty:
                continue

            self.vad.accept_waveform(chunk)
            if self.vad.is_speech_detected():
                if speech_started_at is None:
                    speech_started_at = time.monotonic()
                collected.append(chunk)
            elif speech_started_at is not None:
                collected.append(chunk)

            segments = self.vad.pop_completed_segments()
            if segments:
                return np.concatenate(segments), int((time.monotonic() - started) * 1000)

        flushed = self.vad.flush_and_collect()
        if flushed:
            return np.concatenate(flushed), int((time.monotonic() - started) * 1000)
        if collected:
            return np.concatenate(collected), int((time.monotonic() - started) * 1000)
        return None, int((time.monotonic() - started) * 1000)

    def _install_sighup_handler(self) -> None:
        try:
            loop = asyncio.get_running_loop()
            loop.add_signal_handler(signal.SIGHUP, self.request_reload)
            logger.info("Registered SIGHUP handler for live keywords.txt hot-reload.")
        except (NotImplementedError, RuntimeError):
            pass

    async def run_forever(self) -> None:
        import sounddevice as sd

        self._install_sighup_handler()
        input_hint = self.audio_cfg.get("input_device_hint")
        output_hint = self.audio_cfg.get("output_device_hint")

        while True:
            audio_q: queue.Queue[np.ndarray] = queue.Queue(maxsize=256)
            in_dev = self._find_device(input_hint, is_input=True)
            out_dev = self._find_device(output_hint, is_input=False)
            logger.info(
                "Opening PipeWire audio stream (room=%s, in_dev=%s, out_dev=%s, sr=%d, gain_db=%+.1f, barge_in=%s, one_shot=%s, verify_asr=%s)",
                self.room_id,
                in_dev,
                out_dev,
                self.sample_rate,
                self.input_gain_db,
                self.barge_in_enabled,
                self.one_shot_enabled,
                self.verify_wake_with_asr,
            )

            gain_linear = self._input_gain_linear

            def _callback(indata, _frames, _time_info, status) -> None:
                if status:
                    logger.debug("Audio stream status: %s", status)
                mono = indata[:, 0].astype(np.float32, copy=True)
                if gain_linear != 1.0:
                    np.multiply(mono, gain_linear, out=mono)
                    # Smooth soft-knee limiter above 0.7 so +10dB far-field gain never hard-clips close speech
                    over = np.abs(mono) > 0.7
                    if np.any(over):
                        mono[over] = np.sign(mono[over]) * (0.7 + 0.3 * np.tanh((np.abs(mono[over]) - 0.7) / 0.3))
                try:
                    audio_q.put_nowait(mono)
                except queue.Full:
                    pass

            try:
                with sd.InputStream(
                    samplerate=self.sample_rate,
                    channels=1,
                    dtype="float32",
                    blocksize=self.chunk_samples,
                    device=in_dev,
                    callback=_callback,
                ):
                    self.fsm.reset("stream_opened")
                    pending_hit: WakeHit | None = None
                    pre_roll: deque[np.ndarray] = deque(maxlen=self._pre_roll_maxlen)
                    while True:
                        self._maybe_reload_kws()
                        from_barge_in = False
                        if pending_hit is not None:
                            hit = pending_hit
                            pending_hit = None
                            from_barge_in = True
                        else:
                            chunk = await asyncio.to_thread(audio_q.get, True, 1.0)
                            if not self.fsm.wake_detection_enabled:
                                continue
                            pre_roll.append(chunk)
                            hit = self._accept_wake_hit(self.kws.process_chunk(chunk))
                            if hit is None:
                                continue

                        logger.info("Wake word triggered: %s (score=%.2f)", hit.keyword, hit.score)
                        self.fsm.transition(VoiceState.WAKENED, reason=hit.keyword)
                        barge_interrupted = False
                        rejected_false_wake = False
                        try:
                            pre_chunks = list(pre_roll)
                            pre_roll.clear()
                            if self.verify_wake_with_asr and not from_barge_in and pre_chunks:
                                pre_pcm = np.concatenate(pre_chunks)
                                wake_rms_db = calc_rms_db(pre_pcm)
                                logger.info(
                                    "Verifying wake '%s' with Qwen3-ASR (rms_db=%.1f dBFS)",
                                    hit.keyword,
                                    wake_rms_db,
                                )
                                wake_cmd = await self.hub_client.send_event(
                                    SatelliteMessage(
                                        type=SatelliteEventType.WAKE_VERIFY,
                                        room_id=self.room_id,
                                        wake_word=hit.keyword,
                                        wake_score=hit.score,
                                        sample_rate=self.sample_rate,
                                        audio_b64=base64.b64encode(
                                            pcm_float32_to_wav_bytes(pre_pcm, self.sample_rate)
                                        ).decode("ascii"),
                                        extra={"rms_db": wake_rms_db},
                                    )
                                )
                                if wake_cmd.type == HubCommandType.RETURN_IDLE:
                                    logger.info(
                                        "Silently ignored false wake '%s' (Qwen3-ASR heard: %r)",
                                        hit.keyword,
                                        wake_cmd.text,
                                    )
                                    rejected_false_wake = True
                                    continue
                            else:
                                wake_rms_db = calc_rms_db(np.concatenate(pre_chunks)) if pre_chunks else None
                                if wake_rms_db is not None:
                                    logger.info("Wake '%s' accepted directly (rms_db=%.1f dBFS)", hit.keyword, wake_rms_db)
                                wake_cmd = await self.hub_client.send_event(
                                    SatelliteMessage(
                                        type=SatelliteEventType.WAKE_DETECTED,
                                        room_id=self.room_id,
                                        wake_word=hit.keyword,
                                        wake_score=hit.score,
                                        extra={"rms_db": wake_rms_db} if wake_rms_db is not None else {},
                                    )
                                )

                            # One-Shot detection: check BOTH trailing command already inside pre_roll (due to KWS lookahead)
                            # AND continuing speech arriving in audio_q right after wake word!
                            one_shot_active = False
                            has_pre_command = False
                            probed_speech = False
                            initial_chunks: list[np.ndarray] | None = None
                            if self.one_shot_enabled:
                                has_pre_command = has_trailing_command(wake_cmd.text, hit.keyword)
                                probed_speech, probed = await self._probe_one_shot(audio_q)
                                one_shot_active = has_pre_command or probed_speech
                                if one_shot_active:
                                    logger.info(
                                        "One-Shot detected after '%s' (pre_cmd=%s, post_speech=%s, wake_asr=%r); skipping ding.",
                                        hit.keyword,
                                        has_pre_command,
                                        probed_speech,
                                        wake_cmd.text,
                                    )
                                    initial_chunks = probed

                            if not one_shot_active:
                                if wake_cmd.type == HubCommandType.PLAY_CACHE and wake_cmd.cache_key:
                                    await self._play_cache(wake_cmd.cache_key, out_dev)
                                    # Wait briefly for PipeWire/Bluetooth speaker tail to clear before VAD capture
                                    await asyncio.sleep(0.12)
                                self._drain_queue(audio_q)

                            wait_timeout = 5.0
                            first_turn = True
                            while True:
                                self.fsm.transition(VoiceState.LISTENING, reason="vad_capture")
                                used_one_shot = one_shot_active if first_turn else False
                                if first_turn and one_shot_active and has_pre_command and not probed_speech:
                                    # Short One-Shot command already completed during KWS lookahead + WAKE_VERIFY!
                                    combined = pre_chunks + (initial_chunks or [])
                                    utterance = np.concatenate(combined) if combined else None
                                    vad_ms = 0
                                else:
                                    utterance, vad_ms = await self._capture_utterance(
                                        audio_q,
                                        wait_timeout,
                                        initial_chunks=(initial_chunks if first_turn else None),
                                        speech_already_started=(probed_speech if first_turn else False),
                                    )
                                    # Prepend pre_chunks on One-Shot so syllables spoken during KWS lookahead are never clipped!
                                    if first_turn and used_one_shot and utterance is not None and pre_chunks:
                                        utterance = np.concatenate([*pre_chunks, utterance])
                                first_turn = False
                                if utterance is None:
                                    break

                                self.fsm.transition(VoiceState.THINKING, reason="hub_dispatch")
                                utt_rms_db = calc_rms_db(utterance)
                                wav_bytes = pcm_float32_to_wav_bytes(utterance, self.sample_rate)
                                utterance_msg = SatelliteMessage(
                                    type=SatelliteEventType.UTTERANCE_AUDIO,
                                    room_id=self.room_id,
                                    wake_word=hit.keyword,
                                    sample_rate=self.sample_rate,
                                    audio_b64=base64.b64encode(wav_bytes).decode("ascii"),
                                    vad_duration_ms=vad_ms,
                                    extra={"one_shot": used_one_shot, "rms_db": utt_rms_db},
                                )
                                follow_up, barge_hit = await self._execute_streaming_utterance(
                                    utterance_msg, out_dev, audio_q
                                )
                                if barge_hit is not None:
                                    pending_hit = barge_hit
                                    barge_interrupted = True
                                    break
                                if follow_up and follow_up > 0:
                                    self.fsm.transition(VoiceState.FOLLOW_UP, reason="confirm_or_followup")
                                    wait_timeout = follow_up
                                    self._drain_queue(audio_q)
                                    continue
                                break
                        finally:
                            if not barge_interrupted:
                                if not rejected_false_wake:
                                    try:
                                        await self.hub_client.send_event(
                                            SatelliteMessage(
                                                type=SatelliteEventType.SESSION_END,
                                                room_id=self.room_id,
                                            )
                                        )
                                    except Exception:
                                        pass
                                self.kws.reset()
                                self.vad.reset()
                                self.fsm.reset("false_wake_rejected" if rejected_false_wake else "turn_complete")
            except Exception as exc:
                logger.warning(
                    "Audio stream disconnected or unavailable (%s); retrying in %.1fs...",
                    exc,
                    self.reconnect_interval,
                )
                self.fsm.reset("stream_error")
                await asyncio.sleep(self.reconnect_interval)
