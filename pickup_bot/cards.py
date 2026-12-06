import asyncio
import html
import time
from dataclasses import replace
from zoneinfo import ZoneInfo

from aiogram.types import InlineKeyboardButton, Message

from .domain import announcement
from .keyboards import BACK, HOME, kb
from .organizers import enrich_organizer
from .repository import SQLiteRepository
from .venue_names import VenueNameResolver, enrich_game_venues


async def send_game_card(message: Message, game_id: str, viewer_id: int, repo: SQLiteRepository,
                         timezone: ZoneInfo, venue_resolver: VenueNameResolver | None) -> None:
    game = await asyncio.to_thread(repo.get, game_id)
    if not game:
        await message.answer("Эта заявка не найдена.", reply_markup=HOME)
        return
    game, = await enrich_game_venues([game], repo, venue_resolver)
    game = await enrich_organizer(game, repo, message.bot)
    mine, people, delivery = await asyncio.to_thread(repo.details, game_id, viewer_id)
    owner = viewer_id == game.owner_id
    open_by_time = game.starts_at > time.time()
    rows = []
    if game.open and open_by_time and not owner and not mine:
        rows.append((("Занять место", f"join:{game.id}"),))
    if mine and game.status == "active" and open_by_time:
        rows.append((("Отказаться от места", f"leave:{game.id}"),))
    if owner and game.status == "active" and open_by_time:
        rows.append((("✏️ Название игры", f"edit_title:{game.id}"),))
        rows.append((("💬 Комментарий к игре", f"edit_comment:{game.id}"),))
        rows.append((("Отменить игру", f"askcancel:{game.id}"),))
    display = replace(game, status="expired") if not open_by_time and game.status == "active" else game
    body = html.escape(announcement(display, timezone))
    participants = None
    if owner:
        body += "\n\nТы организатор этой игры."
        if people:
            participants = "Записались через бота:\n" + "\n".join(
                f'• <a href="tg://user?id={uid}">{html.escape(name)}</a>'
                for uid, name in people
            )
        if delivery:
            body += (
                f"\n\nОбъявления: отправлено {delivery['sent']} из {delivery['total']}."
                f" Ошибок доставки или обновления: {delivery['failed']}."
            )
    elif mine:
        body += "\n\nТы участник этой игры."
    keyboard = kb(*rows, BACK)
    if mine and not owner:
        keyboard.inline_keyboard.insert(-1, [InlineKeyboardButton(
            text="Написать организатору", url=f"tg://user?id={game.owner_id}",
        )])
    await message.answer(body, parse_mode="HTML", reply_markup=keyboard)
    if participants:
        await message.answer(participants, parse_mode="HTML")
