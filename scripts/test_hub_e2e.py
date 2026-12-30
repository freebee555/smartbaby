"""End-to-end verification script run on Debian 13 VM (<VM_IP>) before SP92 arrives."""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from common.config import load_yaml
from satellite.wakeword import SherpaOnnxWakeWordEngine, SileroVadDetector

HUB_URL = "http://127.0.0.1:8765"


def main() -> int:
    settings = load_yaml(PROJECT_ROOT / "config" / "settings.yaml")

    with httpx.Client(timeout=30.0) as client:
        # 1. Hub health (also checks Mac Studio STT/TTS/oMLX)
        r = client.get(f"{HUB_URL}/health")
        r.raise_for_status()
        health = r.json()
        print("[1/5] Hub /health:", health["status"], "tools:", health["registered_tools"])
        assert health["status"] == "ok", f"Hub health not ok: {health}"

        # 2. Sonos discovery check (read-only, does not interrupt playback)
        r = client.get(f"{HUB_URL}/api/v1/sonos/speakers")
        r.raise_for_status()
        speakers = r.json().get("speakers", [])
        print(f"[2/5] Sonos LAN discovery found {len(speakers)} speaker(s):", speakers)

        # 3. Text -> oMLX LLM -> InfoTool -> TTS
        r = client.post(
            f"{HUB_URL}/api/v1/simulate/text",
            json={"text": "现在几点了", "room_id": "living_room", "synthesize_tts": True},
        )
        r.raise_for_status()
        res3 = r.json()
        print("[3/5] Text->LLM->Tool->TTS:", res3["meta"])
        assert res3["audio_bytes"] > 1000, "Expected synthesized TTS WAV bytes"

        # 4. Full Audio Round-Trip: ask Mac Studio TTS to synthesize a spoken query,
        #    then send WAV into Hub /api/v1/simulate/audio -> Mac STT -> oMLX LLM -> Tool -> Mac TTS
        mac_cfg = settings["mac_studio"]
        tts_r = client.post(
            f"{mac_cfg['base_url'].rstrip('/')}/v1/tts",
            headers={"Authorization": f"Bearer {mac_cfg['api_token']}"},
            json={"text": "今天几号了"},
        )
        tts_r.raise_for_status()
        r = client.post(
            f"{HUB_URL}/api/v1/simulate/audio",
            files={"file": ("sim.wav", tts_r.content, "audio/wav")},
            data={"room_id": "living_room", "synthesize_tts": "true"},
        )
        r.raise_for_status()
        res4 = r.json()
        print("[4/5] Audio->STT->LLM->Tool->TTS:", res4["meta"])
        assert res4["audio_bytes"] > 1000, "Expected synthesized TTS WAV bytes"

    # 5. Offline sherpa-onnx KWS + Silero VAD load & silent frame check on N100 VM
    wake_cfg = settings["satellite"]["wake_word"]
    vad_cfg = settings["satellite"]["vad"]
    kws = SherpaOnnxWakeWordEngine(
        model_dir=wake_cfg["model_dir"],
        keywords_file=wake_cfg["keywords_file"],
        threshold=float(wake_cfg.get("threshold", 0.25)),
        num_threads=int(wake_cfg.get("num_threads", 2)),
    )
    vad_model = vad_cfg.get("model_path", str(Path(wake_cfg["model_dir"]).parent / "silero_vad.onnx"))
    vad = SileroVadDetector(model_path=vad_model)
    silence = np.zeros(512, dtype=np.float32)
    assert kws.process_chunk(silence) is None
    vad.accept_waveform(silence)
    assert not vad.is_speech_detected()
    print("[5/5] sherpa-onnx KWS + Silero VAD loaded and verified on N100 CPU!")
    print("\nALL VM END-TO-END TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
