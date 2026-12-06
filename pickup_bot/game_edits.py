import asyncio
import time
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message, ReplyKeyboardRemove

from .cards import send_game_card
from .domain import DEFAULT_GAME_TITLE
from .keyboards import HOME, kb
from .repository import GameTextField, SQLiteRepository
from .venue_names import VenueNameResolver


class GameTextEdit(StatesGroup):
    title = State()
    comment = State()


def make_game_edit_router() -> Router:
    router = Router()

    @router.callback_query(F.data.regexp(r"^edit_(title|comment):[a-f0-9]{16}$"))
    async def start(q: CallbackQuery, state: FSMContext, repo: SQLiteRepository):
        action, game_id = q.data.split(":")
        game = await asyncio.to_thread(repo.get, game_id)
        if game is None or game.owner_id != q.from_user.id:
            await q.answer("Изменять игру может только её организатор.", show_alert=True)
            return
        if game.status != "active" or game.starts_at <= time.time():
            await q.answer("Редактирование доступно до начала активной игры.", show_alert=True)
            return
        await q.answer()
        await state.clear()
        await state.update_data(editing_game_id=game_id)
        await q.message.answer("Редактирование игры", reply_markup=ReplyKeyboardRemove())
        if action == "edit_title":
            await state.set_state(GameTextEdit.title)
            await q.message.answer(f"Текущее название: {game.title}\n\nНапиши новое название (до 80 символов).",
                                   reply_markup=kb(((DEFAULT_GAME_TITLE, "game_edit:default"),),
                                                   (("Вернуться к игре", "game_edit:back"),)))
        else:
            await state.set_state(GameTextEdit.comment)
            await q.message.answer("Напиши комментарий к игре (до 500 символов). Можно оставить несколько абзацев.",
                                   reply_markup=kb((("Без комментария", "game_edit:clear"),),
                                                   (("Вернуться к игре", "game_edit:back"),)))

    async def save(message: Message, user_id: int, state: FSMContext, repo: SQLiteRepository,
                    timezone: ZoneInfo, venue_resolver: VenueNameResolver | None,
                    field: GameTextField, value: str | None) -> None:
        data = await state.get_data()
        game_id = data["editing_game_id"]
        try:
            result = await asyncio.to_thread(repo.update_game_text, game_id, user_id, field, value, int(time.time()))
        except ValueError as exc:
            await message.answer(str(exc))
            return
        await state.clear()
        if result not in {"updated", "unchanged"}:
            await message.answer("Редактирование этой игры уже недоступно.", reply_markup=HOME)
            return
        await send_game_card(message, game_id, user_id, repo, timezone, venue_resolver)

    @router.message(StateFilter(GameTextEdit.title, GameTextEdit.comment), F.text)
    async def text(m: Message, state: FSMContext, repo: SQLiteRepository, timezone: ZoneInfo,
                   venue_resolver: VenueNameResolver | None):
        field: GameTextField = "title" if await state.get_state() == GameTextEdit.title.state else "comment"
        await save(m, m.from_user.id, state, repo, timezone, venue_resolver, field, m.text)

    @router.callback_query(GameTextEdit.title, F.data == "game_edit:default")
    async def default_title(q: CallbackQuery, state: FSMContext, repo: SQLiteRepository, timezone: ZoneInfo,
                            venue_resolver: VenueNameResolver | None):
        await q.answer()
        await save(q.message, q.from_user.id, state, repo, timezone, venue_resolver, "title", DEFAULT_GAME_TITLE)

    @router.callback_query(GameTextEdit.comment, F.data == "game_edit:clear")
    async def clear_comment(q: CallbackQuery, state: FSMContext, repo: SQLiteRepository, timezone: ZoneInfo,
                            venue_resolver: VenueNameResolver | None):
        await q.answer()
        await save(q.message, q.from_user.id, state, repo, timezone, venue_resolver, "comment", None)

    @router.callback_query(StateFilter(GameTextEdit.title, GameTextEdit.comment), F.data == "game_edit:back")
    async def back(q: CallbackQuery, state: FSMContext, repo: SQLiteRepository, timezone: ZoneInfo,
                   venue_resolver: VenueNameResolver | None):
        await q.answer()
        data = await state.get_data()
        await state.clear()
        await send_game_card(q.message, data["editing_game_id"], q.from_user.id, repo, timezone, venue_resolver)

    @router.message(StateFilter(GameTextEdit.title, GameTextEdit.comment))
    async def text_required(m: Message):
        await m.answer("Пришли текст. Для отмены — /cancel.")

    return router
