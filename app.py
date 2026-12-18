from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand
from fastapi import FastAPI, HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
import uvicorn

from bot import register_handlers

LOGGER = logging.getLogger("vouchers_x.aiogram")
POLLING_LOCK_KEY = "vouchers-x-aiogram-polling-v1"
BOT_COMMANDS = [
    BotCommand(command="start", description="Open the voucher shop"),
    BotCommand(command="shop", description="Browse available vouchers"),
    BotCommand(command="search", description="Search the catalogue"),
    BotCommand(command="orders", description="View your orders"),
    BotCommand(command="coupon", description="Attach or clear a coupon"),
    BotCommand(command="redeem", description="Attach or clear a gift card"),
    BotCommand(command="rewards", description="View points and referrals"),
    BotCommand(command="support", description="Contact store support"),
    BotCommand(command="emoji", description="Get Telegram Premium emoji IDs"),
]


def database_config_from_env() -> tuple[str, dict[str, Any]]:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("DATABASE_URL must be configured for the Aiogram bot")
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+asyncpg://", 1)
    elif url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
    elif not url.startswith("postgresql+asyncpg://"):
        raise RuntimeError("DATABASE_URL must use PostgreSQL")

    parts = urlsplit(url)
    params = dict(parse_qsl(parts.query, keep_blank_values=True))
    sslmode = params.pop("sslmode", "").lower()
    params.pop("channel_binding", None)
    clean_url = urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment)
    )
    connect_args: dict[str, Any] = {}
    if sslmode == "disable":
        connect_args["ssl"] = False
    elif sslmode in {"require", "verify-ca", "verify-full"}:
        connect_args["ssl"] = "require"
    return clean_url, connect_args


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN must be configured in Replit Secrets"
        )

    db_url, connect_args = database_config_from_env()
    engine: AsyncEngine = create_async_engine(
        db_url,
        connect_args=connect_args,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
        pool_recycle=1800,
    )
    lock_connection = await engine.connect()
    locked = await lock_connection.scalar(
        text("SELECT pg_try_advisory_lock(hashtext(:lock_key))"),
        {"lock_key": POLLING_LOCK_KEY},
    )
    if not locked:
        await lock_connection.close()
        await engine.dispose()
        raise RuntimeError(
            "Another Aiogram worker already owns this bot token; refusing to poll twice"
        )

    bot = Bot(
        token=token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dispatcher = Dispatcher()
    sessions = async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    service = register_handlers(dispatcher, bot, sessions)

    async def crypto_monitor_loop() -> None:
        while True:
            try:
                await service.monitor_pending_crypto_payments()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Background crypto payment monitor error")
            await asyncio.sleep(30)

    polling_task: asyncio.Task[None] | None = None
    monitor_task: asyncio.Task[None] | None = None
    try:
        bot_info = await bot.get_me()
        # Remove any old webhook without discarding Telegram's queued updates.
        await bot.delete_webhook(drop_pending_updates=False)
        await bot.set_my_commands(BOT_COMMANDS)
        polling_task = asyncio.create_task(
            dispatcher.start_polling(
                bot,
                allowed_updates=dispatcher.resolve_used_update_types(),
                close_bot_session=False,
            ),
            name="aiogram-polling",
        )
        monitor_task = asyncio.create_task(
            crypto_monitor_loop(),
            name="crypto-payment-monitor",
        )
        app.state.bot_username = bot_info.username
        app.state.bot_ready = True
        app.state.engine = engine
        app.state.polling_task = polling_task
        LOGGER.info("Aiogram polling started for @%s", bot_info.username or "bot")
        yield
    finally:
        app.state.bot_ready = False
        if monitor_task:
            monitor_task.cancel()
            await asyncio.gather(monitor_task, return_exceptions=True)
        if polling_task:
            polling_task.cancel()
            await asyncio.gather(polling_task, return_exceptions=True)
        await bot.session.close()
        await lock_connection.execute(
            text("SELECT pg_advisory_unlock(hashtext(:lock_key))"),
            {"lock_key": POLLING_LOCK_KEY},
        )
        await lock_connection.close()
        await engine.dispose()


app = FastAPI(
    title="Vouchers X Aiogram Bot",
    version="1.0.0",
    lifespan=lifespan,
)
app.state.bot_ready = False
app.state.bot_username = None


@app.get("/healthz")
async def healthz() -> dict[str, object]:
    if not app.state.bot_ready:
        raise HTTPException(status_code=503, detail="Aiogram bot is not ready")
    return {
        "status": "ok",
        "runtime": "aiogram",
        "botUsername": app.state.bot_username,
    }


if __name__ == "__main__":
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("AIOGRAM_HEALTH_PORT", "8000")),
        log_level=os.environ.get("LOG_LEVEL", "info").lower(),
    )
