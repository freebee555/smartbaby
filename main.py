"""Debian 13 unified entry point supporting Hub-only (pre-SP92) and full Hub+Satellite modes."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

import uvicorn

from common.config import load_yaml
from hub.server import create_hub_app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("smartbaby.main")


async def run_all(settings_path: str, mode: str) -> None:
    settings = load_yaml(settings_path)
    hub_cfg = settings.get("hub", {})
    host = str(hub_cfg.get("host", "127.0.0.1"))
    port = int(hub_cfg.get("port", 8765))

    tasks: list[asyncio.Task] = []

    if mode in ("hub", "all"):
        app = create_hub_app(settings_path=settings_path)
        uv_config = uvicorn.Config(app, host=host, port=port, log_level="info")
        server = uvicorn.Server(uv_config)
        tasks.append(asyncio.create_task(server.serve(), name="hub_server"))

    if mode in ("satellite", "all"):
        from satellite.audio_listener import AudioListener

        if mode == "all":
            await asyncio.sleep(1.0)
        listener = AudioListener(settings)
        tasks.append(asyncio.create_task(listener.run_forever(), name="satellite_listener"))

    await asyncio.gather(*tasks)


def main() -> int:
    parser = argparse.ArgumentParser(description="SmartBaby N100 Debian 13 Hub & Satellite")
    parser.add_argument("--config", default="config/settings.yaml", help="Path to settings.yaml")
    parser.add_argument(
        "--mode",
        choices=["hub", "satellite", "all"],
        default="hub",
        help="Run 'hub' only (before SP92 arrives), 'satellite' only, or 'all'",
    )
    args = parser.parse_args()
    logger.info("Starting SmartBaby in mode=%s with config=%s", args.mode, args.config)
    asyncio.run(run_all(args.config, args.mode))
    return 0


if __name__ == "__main__":
    sys.exit(main())
