"""Download open-source offline Mandarin Matcha-TTS model + Vocos vocoder for mac_server."""

from __future__ import annotations

import tarfile
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TTS_DIR = PROJECT_ROOT / "models" / "tts"

MATCHA_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/"
    "matcha-icefall-zh-baker.tar.bz2"
)
VOCODER_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/vocoder-models/"
    "vocos-22khz-univ.onnx"
)


def download_file(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        print(f"[skip] Already exists: {dest}")
        return
    print(f"[download] {url} -> {dest}")
    tmp = dest.with_suffix(dest.suffix + ".part")
    urllib.request.urlretrieve(url, tmp)
    tmp.replace(dest)
    print(f"[done] Saved {dest} ({dest.stat().st_size / 1024 / 1024:.1f} MB)")


def main() -> None:
    TTS_DIR.mkdir(parents=True, exist_ok=True)

    model_dir = TTS_DIR / "matcha-icefall-zh-baker"
    archive = TTS_DIR / "matcha-icefall-zh-baker.tar.bz2"
    if not (model_dir / "tokens.txt").exists():
        download_file(MATCHA_URL, archive)
        print(f"[extract] Extracting {archive} ...")
        with tarfile.open(archive, "r:bz2") as tf:
            tf.extractall(path=TTS_DIR, filter="data")
        archive.unlink(missing_ok=True)
        print(f"[done] Extracted to {model_dir}")
    else:
        print(f"[skip] Model directory already ready: {model_dir}")

    vocoder = TTS_DIR / "vocos-22khz-univ.onnx"
    download_file(VOCODER_URL, vocoder)
    print("\nAll TTS assets ready!")


if __name__ == "__main__":
    main()
