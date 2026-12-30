"""Pre-generate local WAV audio cache (ding chime + frequent short replies) for Debian 13."""

from __future__ import annotations

import os
from pathlib import Path

import httpx
import numpy as np
import soundfile as sf
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

BASE_URL = os.getenv("TEST_MAC_SERVER_URL", f"http://127.0.0.1:{os.getenv('MAC_SERVER_PORT', '8900')}")
API_TOKEN = os.getenv("MAC_SERVER_API_TOKEN", "")
CACHE_DIR = PROJECT_ROOT / "assets" / "audio_cache"

CACHED_PHRASES: dict[str, str] = {
    "ok": "好的。",
    "done": "已执行。",
    "not_heard": "不好意思，没听清，请再说一次。",
    "offline": "算力主机暂时离线，请稍后再试。",
    "blocked": "这项操作不在允许范围内，已拒绝执行。",
}


def generate_chime(path: Path, freqs: tuple[float, ...], duration_sec: float = 0.22) -> None:
    sr = 22050
    t = np.linspace(0.0, duration_sec, int(sr * duration_sec), endpoint=False)
    wave = np.zeros_like(t)
    for idx, f in enumerate(freqs):
        wave += (0.5 / (idx + 1)) * np.sin(2.0 * np.pi * f * t)
    envelope = np.exp(-t * 14.0) * np.minimum(1.0, t / 0.008)
    samples = (wave * envelope * 0.6).astype(np.float32)
    sf.write(path, samples, sr, format="WAV", subtype="PCM_16")
    print(f"[chime] Saved {path}")


def main() -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    generate_chime(CACHE_DIR / "wake_ding.wav", (880.0, 1318.5), duration_sec=0.22)
    generate_chime(CACHE_DIR / "end_ding.wav", (659.25, 523.25), duration_sec=0.18)

    headers = {"Authorization": f"Bearer {API_TOKEN}"} if API_TOKEN else {}
    with httpx.Client(timeout=20.0) as client:
        for key, phrase in CACHED_PHRASES.items():
            resp = client.post(
                f"{BASE_URL}/v1/tts",
                headers=headers,
                json={"text": phrase, "speed": 1.0},
            )
            resp.raise_for_status()
            out = CACHE_DIR / f"{key}.wav"
            out.write_bytes(resp.content)
            print(f"[tts] Saved {out} ({len(resp.content)} bytes)")


if __name__ == "__main__":
    main()
