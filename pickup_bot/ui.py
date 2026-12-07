import asyncio
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message, ReplyKeyboardRemove

from .cards import send_game_card
from .connections import make_connections_router
from .creation import close_draft, make_creation_router
from .domain import DEFAULT_GAME_TITLE
from .feedback import FeedbackForm, cancel_feedback, make_feedback_router
from .game_edits import make_game_edit_router
from .participants import make_participants_router, show_invitation
from .keyboards import BACK, HOME, kb
from .repository import SQLiteRepository
from .venue_names import VenueNameResolver, enrich_game_venues

GAME_ID = re.compile(r"[a-f0-9]{16}")


def make_router():
    router = Router()
    router.include_router(make_connections_router())
    private = Router()
    private.message.filter(F.chat.type == ChatType.PRIVATE)
    private.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)

    @private.message(CommandStart())
    async def start(m: Message, command: CommandObject, repo: SQLiteRepository, timezone: ZoneInfo, state: FSMContext,
                    venue_resolver: VenueNameResolver | None):
        await state.clear()
        await m.answer("Меню", reply_markup=ReplyKeyboardRemove())
        arg = command.args or ""
        if arg.startswith("g_") and GAME_ID.fullmatch(arg[2:]):
            await send_game_card(m, arg[2:], m.from_user.id, repo, timezone, venue_resolver)
        elif re.fullmatch(r"i_\d{1,19}", arg) and 0 < int(arg[2:]) < 2**63:
            await show_invitation(m, int(arg[2:]), m.from_user.id, repo, timezone, venue_resolver)
        else:
            await m.answer("Подберём недостающих игроков на пиклбол.", reply_markup=HOME)

    @private.message(Command("cancel"))
    async def cancel_draft_message(m: Message, state: FSMContext):
        if await state.get_state() == FeedbackForm.text.state:
            await cancel_feedback(m, state)
            return
        await close_draft(m, state)

    @private.callback_query(F.data == "home")
    async def home(q: CallbackQuery, state: FSMContext):
        if await state.get_state() == FeedbackForm.text.state:
            await q.answer()
            await cancel_feedback(q.message, state)
            return
        await state.clear()
        await q.answer()
        await q.message.answer("Черновик закрыт.", reply_markup=ReplyKeyboardRemove())
        await q.message.answer("Меню", reply_markup=HOME)

    @private.callback_query(F.data == "abort")
    async def abort(q: CallbackQuery, state: FSMContext):
        await q.answer()
        await close_draft(q.message, state)

    @private.callback_query(F.data.regexp(r"^events:\d{1,6}$"))
    async def events(q: CallbackQuery, repo: SQLiteRepository, timezone: ZoneInfo,
                     venue_resolver: VenueNameResolver | None):
        await q.answer()
        offset = int(q.data.split(":")[1])
        games = await asyncio.to_thread(repo.upcoming, int(time.time()), offset)
        page_games = await enrich_game_venues(games[:8], repo, venue_resolver)
        rows = []
        for game in page_games:
            when = datetime.fromtimestamp(game.starts_at, timezone).strftime("%d.%m %H:%M")
            status = f"мест: {game.available}" if game.available else "состав набран"
            venue = game.venue_title[:24]
            title = f" · {game.title[:24]}" if game.title != DEFAULT_GAME_TITLE else ""
            rows.append(((f"{when} · {venue}{title} · {game.level[:16]} · {status}", f"view:{game.id}"),))
        navigation = []
        if offset:
            navigation.append(("← Назад", f"events:{max(0, offset - 8)}"))
        if len(games) > 8:
            navigation.append(("Далее →", f"events:{offset + 8}"))
        if navigation:
            rows.append(tuple(navigation))
        await q.message.answer("Актуальные игры:" if games else "Предстоящих игр пока нет.",
                               reply_markup=kb(*rows, BACK))

    @private.callback_query(F.data == "mine")
    async def choose_my_role(q: CallbackQuery):
        await q.answer()
        await q.message.answer("Какие игры показать?", reply_markup=kb(
            (("🎯 Я организую", "mine:organizer:0"),),
            (("🏓 Я участвую", "mine:participant:0"),), BACK,
        ))

    @private.callback_query(F.data.regexp(r"^mine:(organizer|participant|pending):\d{1,6}$"))
    async def my_games(q: CallbackQuery, repo: SQLiteRepository, timezone: ZoneInfo,
                       venue_resolver: VenueNameResolver | None):
        await q.answer()
        _, role, page = q.data.split(":")
        offset = int(page)
        games = await asyncio.to_thread(repo.my_games, q.from_user.id, role, offset)
        page_games = await enrich_game_venues(games[:8], repo, venue_resolver)
        rows = []
        for item in page_games:
            when = datetime.fromtimestamp(item.starts_at, timezone).strftime("%d.%m %H:%M")
            title = f" · {item.title[:24]}" if item.title != DEFAULT_GAME_TITLE else ""
            rows.append(((f"{when} · {item.venue_title[:40]}{title}", f"view:{item.id}"),))
        navigation = []
        if offset:
            navigation.append(("← Назад", f"mine:{role}:{max(0, offset - 8)}"))
        if len(games) > 8:
            navigation.append(("Далее →", f"mine:{role}:{offset + 8}"))
        if navigation:
            rows.append(tuple(navigation))
        title = {"organizer": "Игры, которые я организую:", "participant": "Игры, где я участник:",
                 "pending": "Заявки и приглашения, ожидающие ответа:"}[role]
        await q.message.answer(title if games else title + "\nЗдесь пока пусто.",
                               reply_markup=kb(*rows, BACK))

    @private.callback_query(F.data.regexp(r"^(view|join|leave|askcancel|cancelgame):[a-f0-9]{16}$"))
    async def game_action(q: CallbackQuery, repo: SQLiteRepository, timezone: ZoneInfo,
                          venue_resolver: VenueNameResolver | None):
        verb, game_id = q.data.split(":", 1)
        user = q.from_user
        if verb == "view":
            await q.answer()
        elif verb == "askcancel":
            game = await asyncio.to_thread(repo.get, game_id)
            if not game or game.owner_id != user.id or game.status != "active":
                await q.answer("Отмена недоступна.", show_alert=True)
                return
            await q.answer()
            await q.message.answer("Отменить игру во всех группах?", reply_markup=kb(
                (("Да, отменить", f"cancelgame:{game_id}"), ("Назад", f"view:{game_id}")),
            ))
            return
        elif verb == "cancelgame":
            changed = await asyncio.to_thread(repo.cancel, game_id, user.id, int(time.time()))
            await q.answer("Игра отменена." if changed else "Отмена недоступна.", show_alert=not changed)
        else:
            status, _ = await asyncio.to_thread(
                repo.membership, game_id, user.id, user.full_name[:120],
                verb == "join", int(time.time())
            )
            messages = {
                "joined": "Ты записан!", "left": "Запись снята.", "already": "Ты уже записан.",
                "full": "Места закончились.", "closed": "Запись закрыта.",
                "owner": "Организатор уже в составе.", "not_joined": "Ты не был записан.",
                "missing": "Заявка не найдена.",
                "requested": "Заявка отправлена организатору. Дождись подтверждения.",
                "invited": "У тебя уже есть приглашение — прими его в карточке игры.",
                "withdrawn": "Заявка отозвана.",
            }
            await q.answer(messages[status], show_alert=True)
        await send_game_card(q.message, game_id, user.id, repo, timezone, venue_resolver)

    private.include_router(make_creation_router())
    private.include_router(make_participants_router())
    private.include_router(make_game_edit_router())
    private.include_router(make_feedback_router())
    fallback = Router()

    @fallback.callback_query()
    async def stale(q: CallbackQuery):
        await q.answer("Эта кнопка устарела. Открой меню через /start.", show_alert=True)

    private.include_router(fallback)
    router.include_router(private)
    return router
