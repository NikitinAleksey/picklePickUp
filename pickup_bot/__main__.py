import argparse
import asyncio
import logging
import os
from contextlib import suppress
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import BotCommand, BotCommandScopeAllPrivateChats, BotCommandScopeAllGroupChats
from aiohttp import ClientSession, ClientTimeout, DummyCookieJar, TCPConnector
from dotenv import load_dotenv

from .delivery import TelegramDelivery
from .repository import SQLiteRepository
from .ui import make_router
from .venue_names import GoogleMapsNameResolver, VenueNameResolver


def make_dispatcher(repo: SQLiteRepository, timezone: ZoneInfo, admin_id: int = 7225387624,
                    venue_resolver: VenueNameResolver | None = None) -> Dispatcher:
    dp = Dispatcher(events_isolation=SimpleEventIsolation(), repo=repo, timezone=timezone,
                    admin_id=admin_id, venue_resolver=venue_resolver)
    dp.include_router(make_router())
    return dp


async def run(token: str, repo: SQLiteRepository, timezone: ZoneInfo, admin_id: int) -> None:
    async with (
        Bot(token, default=DefaultBotProperties(link_preview_is_disabled=True)) as bot,
        ClientSession(timeout=ClientTimeout(total=6), cookie_jar=DummyCookieJar(),
                      connector=TCPConnector(limit=8, limit_per_host=4)) as maps_session,
    ):
        profile = await bot.me()
        if (await bot.get_webhook_info()).url:
            raise SystemExit("У токена включён webhook. Для polling используй токен нового бота "
                             "или сначала отключи webhook у нужного бота.")
        await bot.set_my_commands(
            [BotCommand(command="start", description="Меню"),
             BotCommand(command="cancel", description="Отменить текущее действие")],
            scope=BotCommandScopeAllPrivateChats(),
        )
        await bot.set_my_commands(
            [BotCommand(command="pickup_on", description="Включить заявки в этой группе/топике"),
             BotCommand(command="pickup_off", description="Выключить новые заявки здесь")],
            scope=BotCommandScopeAllGroupChats(),
        )
        dp = make_dispatcher(repo, timezone, admin_id, GoogleMapsNameResolver(maps_session))
        worker = asyncio.create_task(TelegramDelivery(bot, repo, profile.username, timezone, admin_id).run())
        try:
            await dp.start_polling(bot, close_bot_session=False, allowed_updates=dp.resolve_used_update_types())
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker


def main():
    parser = argparse.ArgumentParser(description="Telegram-бот для добора игроков в пиклбол")
    parser.add_argument("--check", action="store_true", help="Проверить локальный запуск без Telegram")
    args = parser.parse_args()
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    timezone = ZoneInfo(os.getenv("PICKUP_TIMEZONE", "Asia/Ho_Chi_Minh"))
    repo = SQLiteRepository(Path(os.getenv("PICKUP_DB", "data/pickup.sqlite3")))
    try:
        admin_id = int(os.getenv("PICKUP_ADMIN_ID", "7225387624"))
        if admin_id <= 0:
            raise ValueError
    except ValueError:
        parser.error("PICKUP_ADMIN_ID должен содержать положительный Telegram ID разработчика.")
    if args.check:
        repo.initialize()
        assert set(make_dispatcher(repo, timezone).resolve_used_update_types()) == {
            "message", "callback_query", "my_chat_member"
        }
        print("OK: SQLite, часовой пояс и маршруты aiogram.")
        return
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        parser.error("Задай BOT_TOKEN в .env (токен нового бота от @BotFather).")
    repo.initialize()
    asyncio.run(run(token, repo, timezone, admin_id))


if __name__ == "__main__":
    main()
