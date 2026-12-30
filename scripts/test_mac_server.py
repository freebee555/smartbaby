"""End-to-end smoke test for Mac Studio compute server (Auth + Health + TTS -> STT round-trip)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

BASE_URL = os.getenv("TEST_MAC_SERVER_URL", f"http://127.0.0.1:{os.getenv('MAC_SERVER_PORT', '8900')}")
API_TOKEN = os.getenv("MAC_SERVER_API_TOKEN", "")


def main() -> int:
    headers = {"Authorization": f"Bearer {API_TOKEN}"} if API_TOKEN else {}

    with httpx.Client(timeout=30.0) as client:
        # 1. Health check
        resp = client.get(f"{BASE_URL}/health")
        resp.raise_for_status()
        health = resp.json()
        print("[1/4] /health:", health)

        # 2. Auth rejection check (when token is configured)
        if API_TOKEN:
            bad = client.post(f"{BASE_URL}/v1/tts", json={"text": "鉴权测试"})
            assert bad.status_code == 401, f"Expected 401 without token, got {bad.status_code}"
            print("[2/4] Auth guard verified (401 without Bearer token)")
        else:
            print("[2/4] Auth token empty, skipping 401 check")

        # 3. TTS synthesis
        sample_text = "请帮我把客厅夜灯打开，然后把音量调小一点。"
        tts_resp = client.post(
            f"{BASE_URL}/v1/tts",
            headers=headers,
            json={"text": sample_text, "speed": 1.0},
        )
        tts_resp.raise_for_status()
        wav_bytes = tts_resp.content
        print(
            f"[3/4] /v1/tts OK: engine={tts_resp.headers.get('X-TTS-Engine')} "
            f"latency={tts_resp.headers.get('X-TTS-Duration-Ms')}ms "
            f"sr={tts_resp.headers.get('X-Audio-Sample-Rate')}Hz "
            f"size={len(wav_bytes)} bytes"
        )

        # 4. Feed TTS WAV directly back into STT (mlx-whisper)
        stt_resp = client.post(
            f"{BASE_URL}/v1/stt",
            headers=headers,
            files={"file": ("roundtrip.wav", wav_bytes, "audio/wav")},
            data={"language": "zh"},
        )
        stt_resp.raise_for_status()
        stt_data = stt_resp.json()
        print(
            f"[4/4] /v1/stt OK: latency={stt_data['duration_ms']}ms "
            f"audio={stt_data['audio_duration_sec']}s "
            f"text={stt_data['text']!r}"
        )

        assert "客厅" in stt_data["text"] and "夜灯" in stt_data["text"], (
            f"Round-trip transcription mismatch: expected keywords in {stt_data['text']!r}"
        )
        print("\nALL SMOKE TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
