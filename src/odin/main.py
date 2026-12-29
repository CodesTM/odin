"""Unified asyncio entrypoint for Odin 1.0 (MCPHub + Huginn + Telegram Bot + Web UI)."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI

from odin import __version__
from odin.config import OdinSettings
from odin.huginn import HuginnSentinel
from odin.llm import OdinBrain
from odin.loki import LokiCleaner
from odin.mcp_hub import MCPHub
from odin.memory import MuninnMemory
from odin.telegram_bot import OdinTelegramBot
from odin.web import create_web_app

logger = logging.getLogger("odin")


def build_odin_app(settings: OdinSettings) -> FastAPI:
    """Wire all Odin 1.0 subsystems with clean startup/shutdown lifecycle."""
    memory = MuninnMemory(settings.db_path)
    memory.seed_users(
        admin_ids=settings.admin_ids(),
        requester_ids=settings.initial_requester_ids(),
        default_auto_approve=settings.requester_auto_approve,
    )
    mcp_hub = MCPHub(settings.mcp_servers())
    loki = LokiCleaner(mcp_hub, memory)
    brain = OdinBrain(settings, mcp_hub, memory, loki=loki)
    telegram_bot = OdinTelegramBot(settings, mcp_hub, memory, brain, loki=loki)
    loki.attach_notifier(telegram_bot.notify_admins)
    huginn = HuginnSentinel(
        settings,
        mcp_hub,
        memory,
        brain,
        notify_admins=telegram_bot.notify_admins,
        notify_user=telegram_bot.send_message,
        notify_pack_rescue=telegram_bot.send_pack_rescue_offer,
        notify_blocked_imports=telegram_bot.send_blocked_import_alert,
    )
    telegram_bot.attach_huginn(huginn)

    app = create_web_app(
        settings=settings,
        mcp_hub=mcp_hub,
        memory=memory,
        brain=brain,
        huginn=huginn,
        telegram_bot=telegram_bot,
        loki=loki,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        logger.info(
            "Starting ODIN %s on %s:%s (llm=%s/%s enabled=%s, telegram=%s, huginn=%s)",
            __version__,
            settings.odin_host,
            settings.odin_port,
            settings.llm_provider,
            settings.llm_model,
            settings.llm_enabled,
            settings.telegram_enabled,
            settings.huginn_enabled,
        )
        await mcp_hub.refresh_tools()
        huginn_task = asyncio.create_task(huginn.run_forever(), name="huginn")
        tg_task = asyncio.create_task(telegram_bot.run_forever(), name="telegram")
        try:
            yield
        finally:
            await huginn.aclose()
            await telegram_bot.aclose()
            for task in (huginn_task, tg_task):
                task.cancel()
            await asyncio.gather(huginn_task, tg_task, return_exceptions=True)
            await brain.aclose()
            await mcp_hub.aclose()

    app.router.lifespan_context = lifespan
    return app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    # Prevent httpx from logging full request URLs containing API/bot tokens
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    settings = OdinSettings()
    app = build_odin_app(settings)
    uvicorn.run(
        app,
        host=settings.odin_host,
        port=settings.odin_port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
