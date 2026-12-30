from __future__ import annotations

import io
import logging
import threading
import time
from dataclasses import dataclass

import numpy as np
import soundfile as sf

logger = logging.getLogger(__name__)

TARGET_SAMPLE_RATE = 16000

_QWEN_LANG_MAP: dict[str, str] = {
    "zh": "Chinese",
    "zh-cn": "Chinese",
    "chinese": "Chinese",
    "en": "English",
    "english": "English",
    "ja": "Japanese",
    "ko": "Korean",
}


@dataclass(frozen=True)
class STTResult:
    text: str
    language: str
    duration_ms: int
    audio_duration_sec: float
    engine: str


def _decode_wav_to_16k_mono(audio_bytes: bytes) -> tuple[np.ndarray, float]:
    """Decode WAV/FLAC bytes completely in memory to 16kHz mono float32 ndarray."""
    data, sample_rate = sf.read(io.BytesIO(audio_bytes), dtype="float32", always_2d=False)
    if data.ndim > 1:
        data = np.mean(data, axis=1, dtype=np.float32)
    else:
        data = np.asarray(data, dtype=np.float32)

    if data.size == 0:
        return data, 0.0

    audio_duration_sec = float(data.shape[0]) / float(sample_rate)

    if sample_rate != TARGET_SAMPLE_RATE:
        target_len = max(1, int(round(data.shape[0] * TARGET_SAMPLE_RATE / sample_rate)))
        old_idx = np.linspace(0.0, 1.0, num=data.shape[0], endpoint=False)
        new_idx = np.linspace(0.0, 1.0, num=target_len, endpoint=False)
        data = np.interp(new_idx, old_idx, data).astype(np.float32)

    return data, audio_duration_sec


class LocalSTTService:
    """In-memory Apple Silicon MLX STT supporting Qwen3-ASR (default) and mlx-whisper (fallback)."""

    def __init__(
        self,
        engine: str = "qwen3_asr",
        model_name: str = "mlx-community/Qwen3-ASR-1.7B-8bit",
        whisper_model: str = "mlx-community/whisper-large-v3-turbo",
        default_language: str = "zh",
        initial_prompt: str = "以下是普通话简体中文家庭语音指令。",
    ) -> None:
        self.engine = engine
        self.model_name = model_name
        self.whisper_model = whisper_model
        self.default_language = default_language
        self.initial_prompt = initial_prompt

        self._lock = threading.Lock()
        self._qwen_model = None
        self._active_engine = engine
        self._active_model = model_name
        self._ready = False
        self._error: str | None = None
        self._last_used_at: float = time.monotonic()
        self._last_keepwarm_ms: int | None = None

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def active_engine(self) -> str:
        return self._active_engine

    @property
    def active_model(self) -> str:
        return self._active_model

    @property
    def error(self) -> str | None:
        return self._error

    @property
    def last_used_at(self) -> float:
        return self._last_used_at

    @property
    def last_keepwarm_ms(self) -> int | None:
        return self._last_keepwarm_ms

    @staticmethod
    def _qwen_language(lang: str | None) -> str:
        if not lang:
            return "Chinese"
        return _QWEN_LANG_MAP.get(lang.strip().lower(), lang.strip())

    def warmup(self) -> None:
        """Pre-load weights and compile MLX Metal kernels."""
        if self.engine == "qwen3_asr":
            try:
                self._warmup_qwen3()
                return
            except Exception as exc:
                self._error = str(exc)
                logger.warning(
                    "Qwen3-ASR warmup failed (%s); falling back to mlx-whisper (%s).",
                    exc,
                    self.whisper_model,
                )
        self._warmup_whisper()

    def _warmup_qwen3(self) -> None:
        from mlx_audio.stt.utils import load_model

        t0 = time.perf_counter()
        silence = np.zeros(int(TARGET_SAMPLE_RATE * 0.5), dtype=np.float32)
        with self._lock:
            self._qwen_model = load_model(self.model_name)
            _ = self._qwen_model.generate(
                silence,
                language=self._qwen_language(self.default_language),
            )
            self._active_engine = "qwen3_asr"
            self._active_model = self.model_name
            self._ready = True
            self._error = None
            self._last_used_at = time.monotonic()
        logger.info(
            "STT warmup complete (qwen3_asr: %s) in %.0f ms",
            self.model_name,
            (time.perf_counter() - t0) * 1000,
        )

    def _warmup_whisper(self) -> None:
        t0 = time.perf_counter()
        try:
            import mlx_whisper

            silence = np.zeros(int(TARGET_SAMPLE_RATE * 0.5), dtype=np.float32)
            model_id = self.whisper_model if self.engine == "qwen3_asr" else self.model_name
            with self._lock:
                mlx_whisper.transcribe(
                    silence,
                    path_or_hf_repo=model_id,
                    language=self.default_language,
                    condition_on_previous_text=False,
                    verbose=False,
                )
                self._active_engine = "mlx_whisper"
                self._active_model = model_id
                self._ready = True
                self._error = None
                self._last_used_at = time.monotonic()
            logger.info(
                "STT warmup complete (mlx_whisper: %s) in %.0f ms",
                model_id,
                (time.perf_counter() - t0) * 1000,
            )
        except Exception as exc:
            self._ready = False
            self._error = str(exc)
            logger.exception("STT warmup failed for mlx-whisper")

    def keepwarm_ping(self) -> int | None:
        """Minimal non-blocking silent forward pass to keep STT weights hot in unified memory."""
        if not self._ready:
            return None
        if not self._lock.acquire(blocking=False):
            return None
        t0 = time.perf_counter()
        silence = np.zeros(int(TARGET_SAMPLE_RATE * 0.3), dtype=np.float32)
        try:
            if self._active_engine == "qwen3_asr" and self._qwen_model is not None:
                _ = self._qwen_model.generate(
                    silence,
                    language=self._qwen_language(self.default_language),
                )
            else:
                import mlx_whisper

                mlx_whisper.transcribe(
                    silence,
                    path_or_hf_repo=self._active_model,
                    language=self.default_language,
                    condition_on_previous_text=False,
                    verbose=False,
                )
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            self._last_used_at = time.monotonic()
            self._last_keepwarm_ms = elapsed_ms
            logger.info("STT keep-warm ping complete (%s) in %d ms", self._active_engine, elapsed_ms)
            return elapsed_ms
        except Exception as exc:
            logger.warning("STT keep-warm ping failed: %s", exc)
            return None
        finally:
            self._lock.release()

    def transcribe_bytes(
        self,
        audio_bytes: bytes,
        language: str | None = None,
        prompt: str | None = None,
    ) -> STTResult:
        audio_np, audio_sec = _decode_wav_to_16k_mono(audio_bytes)
        if audio_np.size == 0:
            return STTResult(
                text="",
                language=language or self.default_language,
                duration_ms=0,
                audio_duration_sec=0.0,
                engine=self._active_engine,
            )

        # Energy gate: reject near-silent audio before ASR to prevent hallucinations
        rms = float(np.sqrt(np.mean(audio_np * audio_np)))
        peak = float(np.max(np.abs(audio_np)))
        if rms < 0.002 or peak < 0.008:
            return STTResult(
                text="",
                language=language or self.default_language,
                duration_ms=0,
                audio_duration_sec=round(audio_sec, 3),
                engine=self._active_engine,
            )

        lang = (language or self.default_language).strip() or None
        t0 = time.perf_counter()

        if self._active_engine == "qwen3_asr" and self._qwen_model is not None:
            q_lang = self._qwen_language(lang)
            with self._lock:
                res = self._qwen_model.generate(audio_np, language=q_lang)
                self._ready = True
                self._error = None
                self._last_used_at = time.monotonic()
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            text = str(getattr(res, "text", res)).strip()
            return STTResult(
                text=text,
                language=q_lang,
                duration_ms=elapsed_ms,
                audio_duration_sec=round(audio_sec, 3),
                engine="qwen3_asr",
            )

        import mlx_whisper

        use_prompt = self.initial_prompt if prompt is None else prompt
        with self._lock:
            result = mlx_whisper.transcribe(
                audio_np,
                path_or_hf_repo=self._active_model,
                language=lang,
                initial_prompt=use_prompt or None,
                condition_on_previous_text=False,
                verbose=False,
            )
            self._ready = True
            self._error = None
            self._last_used_at = time.monotonic()

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        segments = result.get("segments") or []
        if segments and all(
            float(seg.get("no_speech_prob", 0.0)) > 0.75 and float(seg.get("avg_logprob", 0.0)) < -1.0
            for seg in segments
        ):
            text = ""
        else:
            text = str(result.get("text", "")).strip()
        detected_lang = str(result.get("language", lang or ""))
        return STTResult(
            text=text,
            language=detected_lang,
            duration_ms=elapsed_ms,
            audio_duration_sec=round(audio_sec, 3),
            engine="mlx_whisper",
        )


# Backward-compatible alias
MlxWhisperSTTService = LocalSTTService
