from __future__ import annotations

from typing import Any

import httpx


class MacStudioClient:
    """HTTP client talking to Mac Studio compute server with strict timeouts & Bearer auth."""

    def __init__(self, config: dict[str, Any]) -> None:
        self.base_url = str(config["base_url"]).rstrip("/")
        self.api_token = str(config.get("api_token", ""))
        self.stt_timeout = float(config.get("stt_timeout_sec", 5.0))
        self.tts_timeout = float(config.get("tts_timeout_sec", 5.0))
        llm_cfg = config.get("llm", {})
        self.llm_base_url = str(llm_cfg.get("base_url", f"{self.base_url}/v1/llm")).rstrip("/")
        self.llm_api_token = str(llm_cfg.get("api_token", self.api_token))
        self.llm_model = str(llm_cfg.get("model", ""))
        self.llm_timeout = float(llm_cfg.get("timeout_sec", 8.0))
        self.llm_temperature = float(llm_cfg.get("temperature", 0.1))

    def _auth_headers(self, token: str | None = None) -> dict[str, str]:
        use_token = self.api_token if token is None else token
        return {"Authorization": f"Bearer {use_token}"} if use_token else {}

    async def health(self) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(f"{self.base_url}/health")
            resp.raise_for_status()
            return resp.json()

    async def transcribe(self, wav_bytes: bytes, language: str = "zh") -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=self.stt_timeout) as client:
            resp = await client.post(
                f"{self.base_url}/v1/stt",
                headers=self._auth_headers(),
                files={"file": ("utterance.wav", wav_bytes, "audio/wav")},
                data={"language": language},
            )
            resp.raise_for_status()
            return resp.json()

    async def synthesize(self, text: str, speed: float = 1.0) -> bytes:
        async with httpx.AsyncClient(timeout=self.tts_timeout) as client:
            resp = await client.post(
                f"{self.base_url}/v1/tts",
                headers=self._auth_headers(),
                json={"text": text, "speed": speed},
            )
            resp.raise_for_status()
            return resp.content

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.llm_model,
            "messages": messages,
            "temperature": self.llm_temperature,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        async with httpx.AsyncClient(timeout=self.llm_timeout) as client:
            resp = await client.post(
                f"{self.llm_base_url}/chat/completions",
                headers=self._auth_headers(self.llm_api_token),
                json=payload,
            )
            resp.raise_for_status()
            return resp.json()
