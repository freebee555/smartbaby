"""Audition downloaded offline Mandarin / bilingual TTS models sequentially on macOS."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import numpy as np
import sherpa_onnx
import soundfile as sf

TTS_DIR = Path(__file__).resolve().parents[1] / "models" / "tts"
OUT_DIR = Path("/tmp/smartbaby_tts_audition")
OUT_DIR.mkdir(parents=True, exist_ok=True)

SAMPLE_TEXT = "你好，我是小叮当。正在用客厅音箱播放 Apple Music 的 Slow Bach，明天多云，气温十三到二十度。"


def build_matcha_zh_en() -> sherpa_onnx.OfflineTts:
    d = TTS_DIR / "matcha-icefall-zh-en"
    fsts = ",".join(str(d / f) for f in ("phone-zh.fst", "date-zh.fst", "number-zh.fst") if (d / f).exists())
    cfg = sherpa_onnx.OfflineTtsConfig(
        model=sherpa_onnx.OfflineTtsModelConfig(
            matcha=sherpa_onnx.OfflineTtsMatchaModelConfig(
                acoustic_model=str(d / "model-steps-3.onnx"),
                vocoder=str(TTS_DIR / "vocos-16khz-univ.onnx"),
                lexicon=str(d / "lexicon.txt"),
                tokens=str(d / "tokens.txt"),
                data_dir=str(d / "espeak-ng-data"),
            ),
            provider="cpu",
            num_threads=4,
            debug=False,
        ),
        rule_fsts=fsts,
        max_num_sentences=1,
    )
    assert cfg.validate(), "Invalid matcha-icefall-zh-en config"
    return sherpa_onnx.OfflineTts(cfg)


def build_kokoro_v1_1() -> sherpa_onnx.OfflineTts:
    d = TTS_DIR / "kokoro-multi-lang-v1_1"
    fsts = ",".join(str(d / f) for f in ("phone-zh.fst", "date-zh.fst", "number-zh.fst") if (d / f).exists())
    lexicons = ",".join(str(d / f) for f in ("lexicon-us-en.txt", "lexicon-zh.txt"))
    cfg = sherpa_onnx.OfflineTtsConfig(
        model=sherpa_onnx.OfflineTtsModelConfig(
            kokoro=sherpa_onnx.OfflineTtsKokoroModelConfig(
                model=str(d / "model.onnx"),
                voices=str(d / "voices.bin"),
                tokens=str(d / "tokens.txt"),
                data_dir=str(d / "espeak-ng-data"),
                lexicon=lexicons,
            ),
            provider="cpu",
            num_threads=4,
            debug=False,
        ),
        rule_fsts=fsts,
        max_num_sentences=1,
    )
    assert cfg.validate(), "Invalid kokoro-multi-lang-v1_1 config"
    return sherpa_onnx.OfflineTts(cfg)


def build_melo_zh_en() -> sherpa_onnx.OfflineTts:
    d = TTS_DIR / "vits-melo-tts-zh_en"
    fsts = ",".join(str(d / f) for f in ("phone.fst", "date.fst", "number.fst", "new_heteronym.fst") if (d / f).exists())
    cfg = sherpa_onnx.OfflineTtsConfig(
        model=sherpa_onnx.OfflineTtsModelConfig(
            vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                model=str(d / "model.onnx"),
                lexicon=str(d / "lexicon.txt"),
                tokens=str(d / "tokens.txt"),
            ),
            provider="cpu",
            num_threads=4,
            debug=False,
        ),
        rule_fsts=fsts,
        max_num_sentences=1,
    )
    assert cfg.validate(), "Invalid vits-melo-tts-zh_en config"
    return sherpa_onnx.OfflineTts(cfg)


def build_vits_fanchen() -> sherpa_onnx.OfflineTts:
    d = TTS_DIR / "vits-zh-hf-fanchen-C"
    fsts = ",".join(str(d / f) for f in ("phone.fst", "date.fst", "number.fst", "new_heteronym.fst") if (d / f).exists())
    cfg = sherpa_onnx.OfflineTtsConfig(
        model=sherpa_onnx.OfflineTtsModelConfig(
            vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                model=str(d / "vits-zh-hf-fanchen-C.onnx"),
                lexicon=str(d / "lexicon.txt"),
                tokens=str(d / "tokens.txt"),
            ),
            provider="cpu",
            num_threads=4,
            debug=False,
        ),
        rule_fsts=fsts,
        max_num_sentences=1,
    )
    assert cfg.validate(), "Invalid vits-zh-hf-fanchen-C config"
    return sherpa_onnx.OfflineTts(cfg)


def synth_and_save(tts: sherpa_onnx.OfflineTts, text: str, sid: int, out_path: Path) -> tuple[int, int, float]:
    # Warmup first for fair synthesis timing
    _ = tts.generate("你好", sid=sid, speed=1.0)
    t0 = time.perf_counter()
    audio = tts.generate(text, sid=sid, speed=1.0)
    ms = int((time.perf_counter() - t0) * 1000)
    samples = np.asarray(audio.samples, dtype=np.float32)
    sf.write(out_path, samples, int(audio.sample_rate), format="WAV", subtype="PCM_16")
    dur = len(samples) / float(audio.sample_rate)
    return ms, int(audio.sample_rate), dur


def main() -> None:
    specs: list[tuple[str, str, str, object, list[tuple[str, str, int]]]] = [
        ("1", "matcha_zh_en", "Matcha 中英双语", build_matcha_zh_en, [("1号：Matcha 中英双语", "01_matcha_zh_en.wav", 0)]),
        (
            "2-4",
            "kokoro_v1_1",
            "Kokoro v1.1 多语言",
            build_kokoro_v1_1,
            [
                ("2号：Kokoro 中文女声 zf_001", "02_kokoro_zf001.wav", 3),
                ("3号：Kokoro 中文女声 zf_086", "03_kokoro_zf086.wav", 50),
                ("4号：Kokoro 中文男声 zm_010", "04_kokoro_zm010.wav", 59),
            ],
        ),
        ("5", "melo_zh_en", "MeloTTS 中英双语", build_melo_zh_en, [("5号：MeloTTS 中英双语女声", "05_melo_zh_en.wav", 0)]),
        (
            "6-7",
            "vits_fanchen",
            "VITS 凡尘多说话人",
            build_vits_fanchen,
            [
                ("6号：VITS 凡尘女声 sid 77", "06_vits_fanchen_77.wav", 77),
                ("7号：VITS 凡尘女声 sid 99", "07_vits_fanchen_99.wav", 99),
            ],
        ),
    ]

    playlist: list[tuple[str, Path, int, int, float]] = []
    for _, key, name, builder, variants in specs:
        t0 = time.perf_counter()
        tts = builder()
        load_ms = int((time.perf_counter() - t0) * 1000)
        print(f"[loaded] {name} in {load_ms}ms (sr={tts.sample_rate}, num_speakers={tts.num_speakers})")
        for label, fname, sid in variants:
            out_wav = OUT_DIR / fname
            ms, sr, dur = synth_and_save(tts, SAMPLE_TEXT, sid, out_wav)
            print(f"  -> {label}: synth={ms}ms sr={sr}Hz audio={dur:.2f}s file={out_wav}")
            playlist.append((label, out_wav, ms, sr, dur))

    print("\n=== Starting sequential playback via afplay ===")
    for label, wav_path, ms, sr, _ in playlist:
        short_num = label.split("：")[0]
        print(f"[playing] {label} ({ms}ms, {sr}Hz)")
        subprocess.run(["say", "-v", "Tingting", "-r", "210", f"下面试听{short_num}"], check=False)
        subprocess.run(["afplay", str(wav_path)], check=True)
        time.sleep(0.6)
    print("All 7 voice demos finished playing!")


if __name__ == "__main__":
    main()
