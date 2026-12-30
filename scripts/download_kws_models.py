"""Download offline sherpa-onnx Chinese KWS + Silero VAD models for Debian 13 VM."""

from __future__ import annotations

import tarfile
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WAKE_DIR = PROJECT_ROOT / "models" / "wakeword"

KWS_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/kws-models/"
    "sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01.tar.bz2"
)
SILERO_VAD_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
    "silero_vad.onnx"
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
    print(f"[done] Saved {dest} ({dest.stat().st_size / 1024 / 1024:.2f} MB)")


def main() -> None:
    WAKE_DIR.mkdir(parents=True, exist_ok=True)

    kws_dir = WAKE_DIR / "sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01"
    archive = WAKE_DIR / "sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01.tar.bz2"
    if not (kws_dir / "tokens.txt").exists():
        download_file(KWS_URL, archive)
        print(f"[extract] Extracting {archive} ...")
        with tarfile.open(archive, "r:bz2") as tf:
            tf.extractall(path=WAKE_DIR, filter="data")
        archive.unlink(missing_ok=True)
        print(f"[done] Extracted to {kws_dir}")
    else:
        print(f"[skip] KWS model ready: {kws_dir}")

    vad_file = WAKE_DIR / "silero_vad.onnx"
    download_file(SILERO_VAD_URL, vad_file)

    keywords_file = WAKE_DIR / "keywords.txt"
    if not keywords_file.exists():
        example = WAKE_DIR / "keywords.example.txt"
        if example.exists():
            keywords_file.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
            print(f"[init] Created {keywords_file} from keywords.example.txt")

    print("\nAll KWS & Silero VAD models ready!")


if __name__ == "__main__":
    main()
