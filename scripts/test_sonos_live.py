"""Safe live voice-to-Sonos hardware test (forces volume <= 4 before playback)."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import httpx
import soco

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from common.config import load_yaml

HUB_URL = "http://127.0.0.1:8765"


def main() -> int:
    cfg = load_yaml(PROJECT_ROOT / "config" / "settings.yaml")
    mac_base = cfg["mac_studio"]["base_url"].rstrip("/")
    mac_hdrs = {"Authorization": f"Bearer {cfg['mac_studio']['api_token']}"}

    def tts(client: httpx.Client, text: str) -> bytes:
        r = client.post(f"{mac_base}/v1/tts", headers=mac_hdrs, json={"text": text})
        r.raise_for_status()
        return r.content

    def get_living_room(client: httpx.Client) -> dict | None:
        r = client.get(f"{HUB_URL}/api/v1/sonos/speakers")
        r.raise_for_status()
        for sp in r.json()["speakers"]:
            if sp["name"] == "sonos-客厅":
                return sp
        return None

    with httpx.Client(timeout=30.0) as client:
        print("=== 0. Initial speakers ===")
        print(client.get(f"{HUB_URL}/api/v1/sonos/speakers").json()["speakers"])

        # Read-only Sonos Favorites discovery
        sp_obj = next((s for s in (soco.discover(timeout=3) or []) if s.player_name == "sonos-客厅"), None)
        if sp_obj:
            try:
                favs = sp_obj.music_library.get_sonos_favorites(max_items=20)
                print("=== Sonos Favorites ===", [f.title for f in favs])
            except Exception as exc:
                print("=== Sonos Favorites err ===", exc)

        print("\n=== 1. Voice -> STT -> MainLLM: 把客厅音箱音量调到4 ===")
        r1 = client.post(
            f"{HUB_URL}/api/v1/simulate/audio",
            files={"file": ("t1.wav", tts(client, "把客厅音箱音量调到四"), "audio/wav")},
            data={"room_id": "living_room", "synthesize_tts": "true"},
        )
        r1.raise_for_status()
        print("meta:", r1.json()["meta"])
        st1 = get_living_room(client)
        print("Hardware state after #1:", st1)
        assert st1 and st1["volume"] <= 4, f"Safety abort! Expected volume <= 4, got {st1}"

        print("\n=== 2. Voice -> STT -> MainLLM: 客厅现在在放什么歌 ===")
        r2 = client.post(
            f"{HUB_URL}/api/v1/simulate/audio",
            files={"file": ("t2.wav", tts(client, "客厅现在在放什么歌"), "audio/wav")},
            data={"room_id": "living_room", "synthesize_tts": "true"},
        )
        r2.raise_for_status()
        print("meta:", r2.json()["meta"])

        print("\n=== 3. Voice -> STT -> FastPath (no LLM): 继续播放 (at vol=4) ===")
        r3 = client.post(
            f"{HUB_URL}/api/v1/simulate/audio",
            files={"file": ("t3.wav", tts(client, "继续播放"), "audio/wav")},
            data={"room_id": "living_room", "synthesize_tts": "true"},
        )
        r3.raise_for_status()
        print("meta:", r3.json()["meta"])
        time.sleep(2.0)
        st3 = get_living_room(client)
        print("Hardware state while playing:", st3)

        print("\n=== 4. Voice -> STT -> FastPath (no LLM): 暂停播放 ===")
        r4 = client.post(
            f"{HUB_URL}/api/v1/simulate/audio",
            files={"file": ("t4.wav", tts(client, "暂停播放"), "audio/wav")},
            data={"room_id": "living_room", "synthesize_tts": "true"},
        )
        r4.raise_for_status()
        print("meta:", r4.json()["meta"])
        time.sleep(0.8)
        st4 = get_living_room(client)
        print("Hardware state after pause:", st4)

    print("\nLIVE SONOS HARDWARE TEST COMPLETE!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
