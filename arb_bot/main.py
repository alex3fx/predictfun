"""Entry point: starts engine, API server, and Telegram bot."""
from __future__ import annotations

import asyncio
import logging
import sys

import uvicorn

from arb_bot.api.routes import app, init_app
from arb_bot.bot.telegram_bot import ArbTelegramBot
from arb_bot.config import get_settings
from arb_bot.engine import ArbEngine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


async def run_all() -> None:
    cfg = get_settings()
    engine = ArbEngine(cfg)

    # Wire API
    init_app(engine)

    # Start engine (feeds + scan loop)
    await engine.start()

    # Start Telegram bot in background task
    bot = ArbTelegramBot(engine)
    bot_task = asyncio.create_task(bot.start())

    # Start FastAPI server
    config = uvicorn.Config(
        app,
        host=cfg.api_host,
        port=cfg.api_port,
        log_level="warning",
        loop="none",
    )
    server = uvicorn.Server(config)
    server_task = asyncio.create_task(server.serve())

    log.info(f"API server starting on http://{cfg.api_host}:{cfg.api_port}")
    log.info("Telegram bot starting")
    log.info("Press Ctrl+C to stop")

    try:
        await asyncio.gather(server_task, bot_task)
    except (KeyboardInterrupt, asyncio.CancelledError):
        log.info("Shutting down...")
    finally:
        bot_task.cancel()
        server_task.cancel()
        await engine.stop()


def main() -> None:
    try:
        asyncio.run(run_all())
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
