from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import anyio
import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from mac_server.config import MacServerSettings
from mac_server.security import RequestGuard
from mac_server.stt_service import LocalSTTService
from mac_server.tts_service import LocalTTSService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("smartbaby.mac_server")


class TTSRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=1000)
    speed: float | None = Field(default=None, ge=0.5, le=2.0)
    speaker_id: int = Field(default=0, ge=0)
    speaker: str | None = Field(default=None)
    instruct: str | None = Field(default=None)


def create_app(settings: MacServerSettings | None = None) -> FastAPI:
    cfg = settings or MacServerSettings()
    guard = RequestGuard(cfg)
    stt_service = LocalSTTService(
        engine=cfg.stt_engine,
        model_name=cfg.stt_model,
        whisper_model=cfg.stt_whisper_model,
        default_language=cfg.stt_default_language,
        initial_prompt=cfg.stt_initial_prompt,
    )
    tts_service = LocalTTSService(
        engine=cfg.tts_engine,
        qwen3_model=cfg.tts_qwen3_model,
        speaker=cfg.tts_speaker,
        instruct=cfg.tts_instruct,
        melo_model_dir=cfg.tts_melo_model_dir,
        num_threads=cfg.tts_num_threads,
        default_speed=cfg.tts_default_speed,
    )

    def _in_keepwarm_window(hour: int) -> bool:
        start = cfg.tts_keepwarm_start_hour % 24
        end = cfg.tts_keepwarm_end_hour
        if end == 24:
            return hour >= start
        end = end % 24
        if start < end:
            return start <= hour < end
        return hour >= start or hour < end

    async def _models_keepwarm_loop() -> None:
        interval_sec = max(60, cfg.tts_keepwarm_interval_min * 60)
        logger.info(
            "STT+TTS keep-warm scheduler active: window=%02d:00-%02d:00, interval=%d min",
            cfg.tts_keepwarm_start_hour,
            cfg.tts_keepwarm_end_hour,
            cfg.tts_keepwarm_interval_min,
        )
        while True:
            await asyncio.sleep(60)
            now_hour = datetime.now().hour
            if not _in_keepwarm_window(now_hour):
                continue
            now_mono = time.monotonic()
            if (now_mono - stt_service.last_used_at) >= interval_sec:
                await anyio.to_thread.run_sync(stt_service.keepwarm_ping)
            if (
                tts_service.active_engine == "qwen3_tts"
                and (now_mono - tts_service.last_used_at) >= interval_sec
            ):
                await anyio.to_thread.run_sync(tts_service.keepwarm_ping)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        logger.info("Starting SmartBaby Mac Studio compute server on %s:%d", cfg.host, cfg.port)
        await anyio.to_thread.run_sync(tts_service.load)
        if cfg.stt_warmup_on_start:
            await anyio.to_thread.run_sync(stt_service.warmup)
        keepwarm_task: asyncio.Task[None] | None = None
        if cfg.tts_keepwarm_enabled:
            keepwarm_task = asyncio.create_task(_models_keepwarm_loop())
        try:
            yield
        finally:
            if keepwarm_task is not None:
                keepwarm_task.cancel()
                try:
                    await keepwarm_task
                except asyncio.CancelledError:
                    pass
            logger.info("Shutting down SmartBaby Mac Studio compute server.")

    app = FastAPI(
        title="SmartBaby Mac Studio Compute Server",
        version="0.2.0",
        lifespan=lifespan,
    )

    def require_auth(request: Request) -> None:
        guard.verify(request)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        omlx_reachable = False
        omlx_status_code: int | None = None
        if cfg.omlx_base_url:
            headers = (
                {"Authorization": f"Bearer {cfg.omlx_api_key}"} if cfg.omlx_api_key else {}
            )
            try:
                async with httpx.AsyncClient(timeout=2.0) as client:
                    resp = await client.get(
                        f"{cfg.omlx_base_url.rstrip('/')}/models",
                        headers=headers,
                    )
                    omlx_status_code = resp.status_code
                    # 200 (authenticated) or 401 (server alive, key configured on caller) both confirm reachability
                    omlx_reachable = resp.status_code in (200, 401)
            except httpx.HTTPError:
                omlx_reachable = False

        overall_ok = (stt_service.ready or not cfg.stt_warmup_on_start) and tts_service.ready
        return {
            "status": "ok" if overall_ok else "degraded",
            "stt": {
                "ready": stt_service.ready,
                "engine": stt_service.active_engine,
                "model": stt_service.active_model,
                "error": stt_service.error,
                "last_keepwarm_ms": stt_service.last_keepwarm_ms,
            },
            "tts": {
                "ready": tts_service.ready,
                "engine": tts_service.active_engine,
                "speaker": tts_service.default_speaker,
                "sample_rate": tts_service.sample_rate,
                "fallback_reason": tts_service.error,
                "keepwarm": {
                    "enabled": cfg.tts_keepwarm_enabled,
                    "window": f"{cfg.tts_keepwarm_start_hour:02d}:00-{cfg.tts_keepwarm_end_hour:02d}:00",
                    "interval_min": cfg.tts_keepwarm_interval_min,
                    "in_window_now": _in_keepwarm_window(datetime.now().hour),
                    "last_ping_ms": tts_service.last_keepwarm_ms,
                },
            },
            "omlx": {
                "base_url": cfg.omlx_base_url,
                "reachable": omlx_reachable,
                "http_status": omlx_status_code,
                "proxy_configured": bool(cfg.omlx_api_key),
            },
        }

    @app.post("/v1/stt", dependencies=[Depends(require_auth)])
    async def transcribe(
        file: UploadFile = File(...),
        language: str | None = Form(default=None),
        prompt: str | None = Form(default=None),
    ) -> dict[str, Any]:
        audio_bytes = await file.read()
        if not audio_bytes:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Empty audio payload",
            )
        try:
            res = await anyio.to_thread.run_sync(
                stt_service.transcribe_bytes, audio_bytes, language, prompt
            )
        except Exception as exc:
            logger.exception("STT inference failed")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"STT failed: {exc}",
            ) from exc

        return {
            "text": res.text,
            "language": res.language,
            "engine": res.engine,
            "duration_ms": res.duration_ms,
            "audio_duration_sec": res.audio_duration_sec,
        }

    @app.post("/v1/tts", dependencies=[Depends(require_auth)])
    async def synthesize(payload: TTSRequest) -> Response:
        try:
            res = await anyio.to_thread.run_sync(
                tts_service.synthesize,
                payload.text,
                payload.speed,
                payload.speaker_id,
                payload.speaker,
                payload.instruct,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        except Exception as exc:
            logger.exception("TTS synthesis failed")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"TTS failed: {exc}",
            ) from exc

        return Response(
            content=res.wav_bytes,
            media_type="audio/wav",
            headers={
                "X-TTS-Engine": res.engine,
                "X-TTS-Speaker": res.speaker,
                "X-TTS-Duration-Ms": str(res.duration_ms),
                "X-Audio-Sample-Rate": str(res.sample_rate),
            },
        )

    @app.post("/v1/llm/chat/completions", dependencies=[Depends(require_auth)])
    async def llm_chat_proxy(request: Request) -> JSONResponse:
        """Optional authenticated reverse proxy to local oMLX OpenAI-compatible API."""
        if not cfg.omlx_base_url:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="oMLX base URL not configured",
            )
        body = await request.json()
        if "model" not in body or not body["model"]:
            body["model"] = cfg.omlx_default_model

        headers = {"Content-Type": "application/json"}
        if cfg.omlx_api_key:
            headers["Authorization"] = f"Bearer {cfg.omlx_api_key}"

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                upstream = await client.post(
                    f"{cfg.omlx_base_url.rstrip('/')}/chat/completions",
                    headers=headers,
                    json=body,
                )
        except httpx.HTTPError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"oMLX upstream error: {exc}",
            ) from exc

        try:
            content = upstream.json()
        except ValueError:
            content = {"raw": upstream.text}
        return JSONResponse(status_code=upstream.status_code, content=content)

    return app


app = create_app()


def main() -> None:
    import uvicorn

    cfg = MacServerSettings()
    uvicorn.run(
        "mac_server.app:app",
        host=cfg.host,
        port=cfg.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
