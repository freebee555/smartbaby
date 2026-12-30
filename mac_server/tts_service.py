from __future__ import annotations

import io
import logging
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import soundfile as sf

logger = logging.getLogger(__name__)

# Allowed Qwen3-TTS CustomVoice preset speakers kept on this host (8-11)
QWEN3_PRESET_SPEAKERS = ("Vivian", "Serena", "Uncle_Fu", "Dylan")


@dataclass(frozen=True)
class TTSResult:
    wav_bytes: bytes
    sample_rate: int
    duration_ms: int
    engine: str
    speaker: str


class LocalTTSService:
    """Offline TTS service supporting:
    - qwen3_tts: MLX-native Qwen3-TTS CustomVoice (8:Vivian, 9:Serena, 10:Uncle_Fu, 11:Dylan)
    - melo_zh_en: sherpa-onnx MeloTTS 44.1kHz Chinese-English bilingual (5)
    - macos_say: macOS built-in fallback
    """

    def __init__(
        self,
        engine: str,
        qwen3_model: str,
        speaker: str = "Uncle_Fu",
        instruct: str = "沉稳温和、自然亲切、节奏适中的家庭智能助手语气",
        melo_model_dir: str = "",
        num_threads: int = 4,
        default_speed: float = 1.0,
    ) -> None:
        self.engine = engine
        self.qwen3_model_id = qwen3_model
        self.default_speaker = speaker
        self.default_instruct = instruct
        self.melo_model_dir = Path(melo_model_dir) if melo_model_dir else None
        self.num_threads = num_threads
        self.default_speed = default_speed

        self._lock = threading.Lock()
        self._qwen3_model = None
        self._melo_tts = None
        self._sample_rate = 24000
        self._active_engine = engine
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
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def error(self) -> str | None:
        return self._error

    @property
    def last_used_at(self) -> float:
        return self._last_used_at

    @property
    def last_keepwarm_ms(self) -> int | None:
        return self._last_keepwarm_ms

    def keepwarm_ping(self) -> int | None:
        """Run a minimal non-blocking silent forward pass to keep Qwen3-TTS weights hot in RAM."""
        if self._active_engine != "qwen3_tts" or self._qwen3_model is None:
            return None
        if not self._lock.acquire(blocking=False):
            return None
        t0 = time.perf_counter()
        try:
            _ = list(
                self._qwen3_model.generate_custom_voice(
                    text="嗯。",
                    speaker=self.default_speaker,
                    language="Chinese",
                    instruct=self.default_instruct,
                )
            )
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            self._last_used_at = time.monotonic()
            self._last_keepwarm_ms = elapsed_ms
            logger.info("TTS keep-warm ping complete (%s) in %d ms", self.default_speaker, elapsed_ms)
            return elapsed_ms
        except Exception as exc:
            logger.warning("TTS keep-warm ping failed: %s", exc)
            return None
        finally:
            self._lock.release()

    def load(self) -> None:
        if self.engine == "macos_say":
            self._active_engine = "macos_say"
            self._sample_rate = 22050
            self._ready = True
            self._error = None
            logger.info("TTS initialized using macOS built-in 'say' engine.")
            return

        if self.engine == "qwen3_tts":
            try:
                self._load_qwen3_tts()
                self._active_engine = "qwen3_tts"
                self._ready = True
                self._error = None
                return
            except Exception as exc:
                self._error = str(exc)
                logger.warning("Failed to load qwen3_tts (%s); attempting melo_zh_en fallback.", exc)

        if self.engine in ("melo_zh_en", "qwen3_tts"):
            try:
                self._load_melo_zh_en()
                self._active_engine = "melo_zh_en"
                self._ready = True
                return
            except Exception as exc:
                self._error = str(exc)
                logger.warning("Failed to load melo_zh_en (%s); falling back to macOS 'say'.", exc)

        self._active_engine = "macos_say"
        self._sample_rate = 22050
        self._ready = True

    def _load_qwen3_tts(self) -> None:
        from mlx_audio.tts.utils import load_model

        t0 = time.perf_counter()
        with self._lock:
            self._qwen3_model = load_model(self.qwen3_model_id)
            self._sample_rate = int(getattr(self._qwen3_model, "sample_rate", 24000))
            # Warmup MLX Metal kernels
            _ = list(
                self._qwen3_model.generate_custom_voice(
                    text="你好。",
                    speaker=self.default_speaker,
                    language="Chinese",
                    instruct=self.default_instruct,
                )
            )
        logger.info(
            "Loaded Qwen3-TTS (%s, speaker=%s, sr=%d) in %.0f ms",
            self.qwen3_model_id,
            self.default_speaker,
            self._sample_rate,
            (time.perf_counter() - t0) * 1000,
        )

    def _load_melo_zh_en(self) -> None:
        import sherpa_onnx

        if not self.melo_model_dir or not self.melo_model_dir.exists():
            raise FileNotFoundError(f"MeloTTS directory not found: {self.melo_model_dir}")
        d = self.melo_model_dir
        model_file = d / "model.onnx"
        lexicon = d / "lexicon.txt"
        tokens = d / "tokens.txt"
        for req in (model_file, lexicon, tokens):
            if not req.exists():
                raise FileNotFoundError(f"Missing MeloTTS asset: {req}")

        fsts = ",".join(
            str(d / name)
            for name in ("phone.fst", "date.fst", "number.fst", "new_heteronym.fst")
            if (d / name).exists()
        )
        cfg = sherpa_onnx.OfflineTtsConfig(
            model=sherpa_onnx.OfflineTtsModelConfig(
                vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                    model=str(model_file),
                    lexicon=str(lexicon),
                    tokens=str(tokens),
                ),
                provider="cpu",
                num_threads=self.num_threads,
                debug=False,
            ),
            rule_fsts=fsts,
            max_num_sentences=1,
        )
        if not cfg.validate():
            raise RuntimeError("Invalid sherpa-onnx OfflineTtsConfig for MeloTTS")

        t0 = time.perf_counter()
        with self._lock:
            self._melo_tts = sherpa_onnx.OfflineTts(cfg)
            self._sample_rate = int(self._melo_tts.sample_rate)
            _ = self._melo_tts.generate("你好", sid=0, speed=self.default_speed)
        logger.info(
            "Loaded sherpa-onnx MeloTTS zh-en (sr=%d) in %.0f ms",
            self._sample_rate,
            (time.perf_counter() - t0) * 1000,
        )

    def synthesize(
        self,
        text: str,
        speed: float | None = None,
        speaker_id: int = 0,
        speaker: str | None = None,
        instruct: str | None = None,
    ) -> TTSResult:
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("TTS text cannot be empty")
        use_speed = self.default_speed if speed is None else max(0.5, min(2.0, float(speed)))

        t0 = time.perf_counter()
        if self._active_engine == "qwen3_tts" and self._qwen3_model is not None:
            use_speaker = (speaker or self.default_speaker).strip() or self.default_speaker
            if use_speaker not in QWEN3_PRESET_SPEAKERS:
                use_speaker = self.default_speaker
            use_instruct = self.default_instruct if instruct is None else instruct

            chunks: list[np.ndarray] = []
            sr = self._sample_rate
            with self._lock:
                for res in self._qwen3_model.generate_custom_voice(
                    text=cleaned,
                    speaker=use_speaker,
                    language="Chinese",
                    instruct=use_instruct,
                ):
                    chunks.append(np.asarray(res.audio, dtype=np.float32).reshape(-1))
                    if getattr(res, "sample_rate", None):
                        sr = int(res.sample_rate)
            samples = np.concatenate(chunks) if chunks else np.zeros(1, dtype=np.float32)
            self._last_used_at = time.monotonic()
            buf = io.BytesIO()
            sf.write(buf, samples, sr, format="WAV", subtype="PCM_16")
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            return TTSResult(
                wav_bytes=buf.getvalue(),
                sample_rate=sr,
                duration_ms=elapsed_ms,
                engine="qwen3_tts",
                speaker=use_speaker,
            )

        if self._active_engine == "melo_zh_en" and self._melo_tts is not None:
            with self._lock:
                audio = self._melo_tts.generate(cleaned, sid=speaker_id, speed=use_speed)
            samples = np.asarray(audio.samples, dtype=np.float32)
            buf = io.BytesIO()
            sf.write(buf, samples, int(audio.sample_rate), format="WAV", subtype="PCM_16")
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            return TTSResult(
                wav_bytes=buf.getvalue(),
                sample_rate=int(audio.sample_rate),
                duration_ms=elapsed_ms,
                engine="melo_zh_en",
                speaker="melo_zh_en",
            )

        wav_bytes, sr = self._synthesize_macos_say(cleaned, use_speed)
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return TTSResult(
            wav_bytes=wav_bytes,
            sample_rate=sr,
            duration_ms=elapsed_ms,
            engine="macos_say",
            speaker="Tingting",
        )

    @staticmethod
    def _synthesize_macos_say(text: str, speed: float) -> tuple[bytes, int]:
        rate = int(round(190 * speed))
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=True) as tmp:
            cmd = [
                "say",
                "-v",
                "Tingting",
                "-r",
                str(rate),
                "-o",
                tmp.name,
                "--data-format=LEI16@22050",
                text,
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                fallback_cmd = [
                    "say",
                    "-r",
                    str(rate),
                    "-o",
                    tmp.name,
                    "--data-format=LEI16@22050",
                    text,
                ]
                subprocess.run(fallback_cmd, capture_output=True, text=True, check=True)
            data, sr = sf.read(tmp.name, dtype="float32")
        buf = io.BytesIO()
        sf.write(buf, data, int(sr), format="WAV", subtype="PCM_16")
        return buf.getvalue(), int(sr)
