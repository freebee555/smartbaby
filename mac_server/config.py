from __future__ import annotations

import ipaddress
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class MacServerSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    host: str = Field(default="0.0.0.0", alias="MAC_SERVER_HOST")
    port: int = Field(default=8900, alias="MAC_SERVER_PORT")
    api_token: str = Field(default="", alias="MAC_SERVER_API_TOKEN")
    allowed_ips: str = Field(
        default="127.0.0.1,::1",
        alias="MAC_SERVER_ALLOWED_IPS",
    )

    # STT (qwen3_asr default | mlx_whisper fallback)
    stt_engine: str = Field(default="qwen3_asr", alias="STT_ENGINE")
    stt_model: str = Field(
        default="mlx-community/Qwen3-ASR-1.7B-8bit",
        alias="STT_MODEL",
    )
    stt_whisper_model: str = Field(
        default="mlx-community/whisper-large-v3-turbo",
        alias="STT_WHISPER_MODEL",
    )
    stt_default_language: str = Field(default="zh", alias="STT_DEFAULT_LANGUAGE")
    stt_initial_prompt: str = Field(
        default="以下是普通话简体中文家庭语音指令。",
        alias="STT_INITIAL_PROMPT",
    )
    stt_warmup_on_start: bool = Field(default=True, alias="STT_WARMUP_ON_START")

    # TTS (qwen3_tts default: Uncle_Fu/Vivian/Serena/Dylan | melo_zh_en backup | macos_say fallback)
    tts_engine: str = Field(default="qwen3_tts", alias="TTS_ENGINE")
    tts_qwen3_model: str = Field(
        default="mlx-community/Qwen3-TTS-12Hz-1.7B-CustomVoice-8bit",
        alias="TTS_QWEN3_MODEL",
    )
    tts_speaker: str = Field(default="Dylan", alias="TTS_SPEAKER")
    tts_instruct: str = Field(
        default="清晰干脆、自然流畅、年轻轻松的家庭智能助手语气",
        alias="TTS_INSTRUCT",
    )
    tts_melo_model_dir: str = Field(
        default=str(PROJECT_ROOT / "models" / "tts" / "vits-melo-tts-zh_en"),
        alias="TTS_MELO_MODEL_DIR",
    )
    tts_num_threads: int = Field(default=4, alias="TTS_NUM_THREADS")
    tts_default_speed: float = Field(default=1.0, alias="TTS_DEFAULT_SPEED")
    tts_keepwarm_enabled: bool = Field(default=True, alias="TTS_KEEPWARM_ENABLED")
    tts_keepwarm_interval_min: int = Field(default=20, alias="TTS_KEEPWARM_INTERVAL_MIN")
    tts_keepwarm_start_hour: int = Field(default=6, alias="TTS_KEEPWARM_START_HOUR")
    tts_keepwarm_end_hour: int = Field(default=24, alias="TTS_KEEPWARM_END_HOUR")

    # Optional local oMLX backend
    omlx_base_url: str = Field(default="http://127.0.0.1:18000/v1", alias="OMLX_BASE_URL")
    omlx_api_key: str = Field(default="", alias="OMLX_API_KEY")
    omlx_default_model: str = Field(default="MainLLM", alias="OMLX_DEFAULT_MODEL")

    def parsed_allowed_networks(
        self,
    ) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
        networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        for raw in self.allowed_ips.split(","):
            item = raw.strip()
            if not item:
                continue
            networks.append(ipaddress.ip_network(item, strict=False))
        return networks
