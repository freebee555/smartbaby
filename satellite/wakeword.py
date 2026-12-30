from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WakeHit:
    keyword: str
    score: float


class WakeWordEngine(ABC):
    """Abstract interface for hot-swappable offline wake-word engines."""

    @abstractmethod
    def process_chunk(self, pcm_float32: np.ndarray) -> WakeHit | None:
        """Feed 16kHz mono float32 samples; return WakeHit if triggered."""

    @abstractmethod
    def reset(self) -> None:
        """Reset internal streaming state after a trigger or playback."""


class SherpaOnnxWakeWordEngine(WakeWordEngine):
    """Primary offline KWS backend (hot-swap Chinese wake words via keywords.txt)."""

    def __init__(
        self,
        model_dir: str | Path,
        keywords_file: str | Path,
        threshold: float = 0.25,
        keywords_score: float = 1.5,
        num_threads: int = 1,
        max_active_paths: int = 12,
        sample_rate: int = 16000,
    ) -> None:
        self.model_dir = Path(model_dir)
        self.keywords_file = Path(keywords_file)
        self.threshold = threshold
        self.keywords_score = keywords_score
        self.num_threads = num_threads
        self.max_active_paths = max_active_paths
        self.sample_rate = sample_rate
        self._spotter = None
        self._stream = None
        self._load()

    def _find_onnx(self, prefix: str) -> Path:
        # Prefer int8 quantized models on low-power N100 CPU for lower latency/RAM
        int8_matches = sorted(self.model_dir.glob(f"{prefix}*.int8.onnx"))
        if int8_matches:
            return int8_matches[0]
        matches = sorted(self.model_dir.glob(f"{prefix}*.onnx"))
        if not matches:
            raise FileNotFoundError(f"Missing '{prefix}*.onnx' in {self.model_dir}")
        return matches[0]

    def _load(self) -> None:
        import sherpa_onnx

        tokens = self.model_dir / "tokens.txt"
        if not tokens.exists():
            raise FileNotFoundError(f"Missing tokens.txt in {self.model_dir}")
        if not self.keywords_file.exists():
            raise FileNotFoundError(f"Missing keywords file: {self.keywords_file}")

        encoder = self._find_onnx("encoder")
        decoder = self._find_onnx("decoder")
        joiner = self._find_onnx("joiner")

        self._spotter = sherpa_onnx.KeywordSpotter(
            tokens=str(tokens),
            encoder=str(encoder),
            decoder=str(decoder),
            joiner=str(joiner),
            num_threads=self.num_threads,
            max_active_paths=self.max_active_paths,
            keywords_file=str(self.keywords_file),
            keywords_score=self.keywords_score,
            keywords_threshold=self.threshold,
            provider="cpu",
        )
        self._stream = self._spotter.create_stream()
        logger.info(
            "Loaded sherpa-onnx KWS (%s, keywords=%s, paths=%d, score=%.2f, threshold=%.2f, words=%s)",
            encoder.name,
            self.keywords_file.name,
            self.max_active_paths,
            self.keywords_score,
            self.threshold,
            self.list_display_keywords(),
        )

    def reload(self) -> list[str]:
        """Hot-reload keywords.txt and per-keyword boost/threshold without restarting Hub."""
        self._load()
        return self.list_display_keywords()

    def list_display_keywords(self) -> list[str]:
        """Extract @DisplayName entries from keywords.txt."""
        names: list[str] = []
        if not self.keywords_file.exists():
            return names
        for raw in self.keywords_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if "@" in line:
                name = line.split("@", 1)[1].strip()
                if name:
                    names.append(name)
        return names

    def process_chunk(self, pcm_float32: np.ndarray) -> WakeHit | None:
        assert self._spotter is not None and self._stream is not None
        self._stream.accept_waveform(self.sample_rate, pcm_float32.tolist())
        while self._spotter.is_ready(self._stream):
            self._spotter.decode_stream(self._stream)
        keyword = self._spotter.get_result(self._stream).strip()
        if keyword:
            self._spotter.reset_stream(self._stream)
            return WakeHit(keyword=keyword, score=1.0)
        return None

    def reset(self) -> None:
        if self._spotter is not None and self._stream is not None:
            self._spotter.reset_stream(self._stream)


class SileroVadDetector:
    """Lightweight Silero VAD powered by sherpa-onnx (no PyTorch dependency on N100)."""

    def __init__(
        self,
        model_path: str | Path,
        threshold: float = 0.5,
        min_silence_duration: float = 1.0,
        min_speech_duration: float = 0.25,
        max_speech_duration: float = 9.0,
        sample_rate: int = 16000,
    ) -> None:
        import sherpa_onnx

        model_file = Path(model_path)
        if not model_file.exists():
            raise FileNotFoundError(f"Missing Silero VAD onnx model: {model_file}")

        config = sherpa_onnx.VadModelConfig()
        config.silero_vad.model = str(model_file)
        config.silero_vad.threshold = threshold
        config.silero_vad.min_silence_duration = min_silence_duration
        config.silero_vad.min_speech_duration = min_speech_duration
        config.silero_vad.max_speech_duration = max_speech_duration
        config.sample_rate = sample_rate
        config.num_threads = 1
        config.provider = "cpu"

        self.window_size = config.silero_vad.window_size
        self._vad = sherpa_onnx.VoiceActivityDetector(config, buffer_size_in_seconds=30)

    def accept_waveform(self, pcm_float32: np.ndarray) -> None:
        self._vad.accept_waveform(pcm_float32.tolist())

    def is_speech_detected(self) -> bool:
        return bool(self._vad.is_speech_detected())

    def has_completed_segments(self) -> bool:
        return not self._vad.empty()

    def pop_completed_segments(self) -> list[np.ndarray]:
        segments: list[np.ndarray] = []
        while not self._vad.empty():
            seg = self._vad.front
            samples = np.asarray(seg.samples, dtype=np.float32)
            self._vad.pop()
            if samples.size > 0:
                segments.append(samples)
        return segments

    def flush_and_collect(self) -> list[np.ndarray]:
        self._vad.flush()
        return self.pop_completed_segments()

    def reset(self) -> None:
        self._vad.reset()
