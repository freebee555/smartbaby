"""Audition Qwen3-TTS CustomVoice (Alibaba's MLX-native successor to CosyVoice2) on M3 Ultra GPU."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import numpy as np
import soundfile as sf
from mlx_audio.tts.utils import load_model

OUT_DIR = Path("/tmp/smartbaby_tts_audition")
OUT_DIR.mkdir(parents=True, exist_ok=True)

MODEL_ID = "mlx-community/Qwen3-TTS-12Hz-1.7B-CustomVoice-8bit"
SAMPLE_TEXT = "你好，我是小叮当。正在用客厅音箱播放 Apple Music 的 Slow Bach，明天多云，气温十三到二十度。"

SPEAKERS = [
    ("8号：Qwen3-TTS 女声 Vivian（清亮自然）", "08_qwen3_vivian.wav", "Vivian", "自然亲切、轻松温暖的家庭助手语气"),
    ("9号：Qwen3-TTS 女声 Serena（温柔知性）", "09_qwen3_serena.wav", "Serena", "温柔舒缓、自然亲切的语气"),
    ("10号：Qwen3-TTS 男声 Uncle_Fu（沉稳磁性）", "10_qwen3_uncle_fu.wav", "Uncle_Fu", "沉稳温和、自然聊天的语气"),
    ("11号：Qwen3-TTS 男声 Dylan（年轻自然）", "11_qwen3_dylan.wav", "Dylan", "自然轻松、干脆利落的语气"),
]


def main() -> None:
    t0 = time.perf_counter()
    print(f"[load] Loading {MODEL_ID} on Apple Silicon MLX ...")
    model = load_model(MODEL_ID)
    print(f"[loaded] {MODEL_ID} in {(time.perf_counter() - t0)*1000:.0f} ms (sr={model.sample_rate})")

    # Warmup MLX Metal kernels
    _ = list(model.generate_custom_voice(text="你好。", speaker="Vivian", language="Chinese"))

    playlist: list[tuple[str, Path, int, int, float]] = []
    for label, fname, spk, instruct in SPEAKERS:
        t1 = time.perf_counter()
        chunks = []
        sr = int(getattr(model, "sample_rate", 24000))
        for res in model.generate_custom_voice(
            text=SAMPLE_TEXT,
            speaker=spk,
            language="Chinese",
            instruct=instruct,
        ):
            chunks.append(np.asarray(res.audio, dtype=np.float32).reshape(-1))
            if getattr(res, "sample_rate", None):
                sr = int(res.sample_rate)
        ms = int((time.perf_counter() - t1) * 1000)
        wav = np.concatenate(chunks) if chunks else np.zeros(1, dtype=np.float32)
        out_path = OUT_DIR / fname
        sf.write(out_path, wav, sr, format="WAV", subtype="PCM_16")
        dur = len(wav) / float(sr)
        print(f"  -> {label}: synth={ms}ms sr={sr}Hz audio={dur:.2f}s file={out_path}")
        playlist.append((label, out_path, ms, sr, dur))

    print("\n=== Starting sequential playback via afplay ===")
    for label, wav_path, ms, sr, _ in playlist:
        short_num = label.split("：")[0]
        print(f"[playing] {label} ({ms}ms, {sr}Hz)")
        subprocess.run(["say", "-v", "Tingting", "-r", "210", f"下面试听{short_num}"], check=False)
        subprocess.run(["afplay", str(wav_path)], check=True)
        time.sleep(0.6)
    print("All Qwen3-TTS demos finished playing!")


if __name__ == "__main__":
    main()
