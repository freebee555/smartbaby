from __future__ import annotations

import re

_STRONG_SPLIT_RE = re.compile(r"(?<=[。！？!?；;\n])")
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[，,])")


def split_for_streaming_tts(
    text: str,
    first_chunk_max_chars: int = 34,
    min_chunk_chars: int = 8,
    max_chunk_chars: int = 65,
) -> list[str]:
    """Split Chinese/English reply text into natural spoken chunks for low-TTFA streaming TTS.

    - Short single-sentence replies stay unsplit (1 chunk, zero overhead).
    - Long replies keep chunk #0 crisp (<= ~34 chars, splitting at a comma if sentence #0 is very long)
      so Time-To-First-Audio stays around 1.5-2.0s on Qwen3-TTS, while subsequent chunks group
      naturally on sentence boundaries so playback is completely seamless.
    """
    cleaned = re.sub(r"\s+", " ", text.strip())
    if not cleaned:
        return []
    if len(cleaned) <= first_chunk_max_chars:
        return [cleaned]

    raw_sentences = [s.strip() for s in _STRONG_SPLIT_RE.split(cleaned) if s.strip()]
    if not raw_sentences:
        return [cleaned]

    # Split overly long first sentence at a comma so TTFA stays fast
    expanded: list[str] = []
    for idx, sent in enumerate(raw_sentences):
        limit = first_chunk_max_chars if idx == 0 else max_chunk_chars
        if len(sent) <= limit:
            expanded.append(sent)
            continue
        clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(sent) if c.strip()]
        buf = ""
        for cl in clauses:
            if not buf:
                buf = cl
            elif len(buf) + len(cl) <= limit:
                buf += cl
            else:
                expanded.append(buf)
                buf = cl
                limit = max_chunk_chars
        if buf:
            expanded.append(buf)

    # Merge tiny orphan fragments into their neighbor
    merged: list[str] = []
    for seg in expanded:
        if merged and len(seg) < min_chunk_chars:
            merged[-1] += seg
        elif merged and len(merged[-1]) < min_chunk_chars:
            merged[-1] += seg
        else:
            merged.append(seg)

    return merged or [cleaned]
