from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class MetadataLogger:
    """Privacy-preserving JSONL logger for tuning wake words and latencies.

    Never writes raw audio bytes to disk; only structured metadata fields.
    """

    def __init__(self, log_file: str | Path | None = None) -> None:
        self._log_file = Path(log_file) if log_file else None
        self._logger = logging.getLogger("smartbaby.events")

    def log_event(self, event: str, **fields: Any) -> None:
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": event,
            **{k: v for k, v in fields.items() if k != "audio_b64"},
        }
        line = json.dumps(payload, ensure_ascii=False)
        self._logger.info(line)
        if self._log_file is not None:
            self._log_file.parent.mkdir(parents=True, exist_ok=True)
            with self._log_file.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
