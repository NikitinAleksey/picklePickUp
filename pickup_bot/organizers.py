import asyncio
from dataclasses import replace

from aiogram import Bot
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError

from .domain import Game
from .repository import SQLiteRepository


async def enrich_organizer(game: Game, repo: SQLiteRepository, bot: Bot) -> Game:
    """Resolve the organizer name for games created before profile names were saved."""
    if game.owner_name:
        return game
    try:
        profile = await bot.get_chat(chat_id=game.owner_id)
    except TelegramAPIError:
        return game
    if profile.id != game.owner_id or profile.type != ChatType.PRIVATE:
        return game
    name_parts = [part for part in (profile.first_name, profile.last_name) if part]
    profile_name = " ".join(name_parts)
    name = " ".join(profile_name.split())[:120]
    if not name:
        return game
    name = await asyncio.to_thread(repo.save_organizer_name, game.owner_id, name)
    return replace(game, owner_name=name)
