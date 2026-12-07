import asyncio
import html
import secrets
import time
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery, KeyboardButton, KeyboardButtonRequestUsers, Message,
    ReplyKeyboardMarkup, ReplyKeyboardRemove, UsersShared,
)

from .cards import send_game_card
from .domain import Player
from .keyboards import kb
from .repository import SQLiteRepository
from .venue_names import VenueNameResolver


class InvitePlayers(StatesGroup):
    selection = State()


def selected_players(shared: UsersShared) -> list[Player]:
    if not 1 <= len(shared.users) <= 10:
        raise ValueError("Выбери от 1 до 10 участников за один раз.")
    players = []
    for user in shared.users:
        name = " ".join(part for part in (user.first_name, user.last_name) if part)
        name = " ".join(name.split())[:120] or user.username or f"Игрок {user.user_id}"
        players.append(Player(user_id=user.user_id, name=name[:120]))
    return players


async def ask_player_selection(message: Message, state: FSMContext, *, draft: bool = True) -> None:
    request_id = secrets.randbelow(2**31)
    await state.update_data(player_request_id=request_id)
    rows = [[KeyboardButton(text="Выбрать участников", request_users=KeyboardButtonRequestUsers(
        request_id=request_id, user_is_bot=False, max_quantity=10, request_name=True, request_username=True,
    ))]]
    if draft:
        rows.append([KeyboardButton(text="Очистить список приглашений")])
    rows.append([KeyboardButton(text="Продолжить" if draft else "Готово")])
    rows.append([KeyboardButton(text="Отменить черновик" if draft else "Отменить")])
    await message.answer(
        "Выбери конкретных людей в Telegram (до 10 за раз). Можно добавить ещё одним выбором.\n"
        "Они получат приглашение и сами подтвердят участие. Если бот не сможет написать, "
        "ты получишь персональную ссылку для отправки. Можно продолжить без приглашений.",
        reply_markup=ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True),
    )


async def show_invitation(message: Message, participation_id: int, viewer_id: int,
                          repo: SQLiteRepository, timezone: ZoneInfo,
                          venue_resolver: VenueNameResolver | None) -> None:
    item = await asyncio.to_thread(repo.participation, participation_id)
    if item is None or item.kind != "invitation" or item.user_id != viewer_id:
        await message.answer("Это приглашение предназначено другому участнику или не найдено.")
        return
    await send_game_card(message, item.game_id, viewer_id, repo, timezone, venue_resolver)


def make_participants_router() -> Router:
    router = Router()

    @router.callback_query(F.data.regexp(r"^roster:[a-f0-9]{16}:\d{1,6}$"))
    async def pending_list(q: CallbackQuery, repo: SQLiteRepository):
        _, game_id, raw_offset = q.data.split(":")
        game = await asyncio.to_thread(repo.get, game_id)
        if game is None or game.owner_id != q.from_user.id:
            await q.answer("Список доступен только организатору.", show_alert=True)
            return
        await q.answer()
        pending = await asyncio.to_thread(repo.pending_participants, game_id, q.from_user.id)
        offset = int(raw_offset)
        rows = []
        for item in pending[offset:offset + 8]:
            status = "заявка" if item.kind == "request" else "приглашение"
            rows.append(((f"{item.name} · {status}", f"application:{item.id}"),))
        navigation = []
        if offset:
            navigation.append(("← Назад", f"roster:{game_id}:{max(0, offset - 8)}"))
        if len(pending) > offset + 8:
            navigation.append(("Далее →", f"roster:{game_id}:{offset + 8}"))
        if navigation:
            rows.append(tuple(navigation))
        rows.append((("К игре", f"view:{game_id}"),))
        await q.message.answer("Ожидают ответа:" if pending else "Ожидающих ответа нет.", reply_markup=kb(*rows))

    @router.callback_query(F.data.regexp(r"^application:\d{1,19}$"))
    async def application(q: CallbackQuery, repo: SQLiteRepository):
        participation_id = int(q.data.split(":")[1])
        item = await asyncio.to_thread(repo.participation, participation_id) if 0 < participation_id < 2**63 else None
        game = await asyncio.to_thread(repo.get, item.game_id) if item else None
        if game is None or game.owner_id != q.from_user.id:
            await q.answer("Недоступно.", show_alert=True)
            return
        if item.status != "pending" or game.status != "active" or game.starts_at <= time.time():
            await q.answer("Ответ уже получен или запись закрыта.", show_alert=True)
            return
        await q.answer()
        if item.kind == "request":
            await q.message.answer(f'Заявка: <a href="tg://user?id={item.user_id}">{html.escape(item.name)}</a>',
                                   parse_mode="HTML", reply_markup=kb(
                (("Подтвердить", f"player:accept:{item.id}"), ("Отклонить", f"player:decline:{item.id}")),
                (("К списку", f"roster:{game.id}:0"),),
            ))
        else:
            username = (await q.bot.me()).username
            await q.message.answer(f"Ожидаем ответ: {item.name}\n"
                                   f"Персональное приглашение: https://t.me/{username}?start=i_{item.id}",
                                   reply_markup=kb((("К списку", f"roster:{game.id}:0"),)))

    @router.callback_query(F.data.regexp(r"^invite:[a-f0-9]{16}$"))
    async def begin_invites(q: CallbackQuery, state: FSMContext, repo: SQLiteRepository):
        game_id = q.data.split(":")[1]
        game = await asyncio.to_thread(repo.get, game_id)
        if game is None or game.owner_id != q.from_user.id or not game.open or game.starts_at <= time.time():
            await q.answer("Приглашения недоступны.", show_alert=True)
            return
        await q.answer()
        await state.clear()
        await state.set_state(InvitePlayers.selection)
        await state.update_data(invite_game_id=game_id)
        await ask_player_selection(q.message, state, draft=False)

    @router.message(InvitePlayers.selection, F.users_shared)
    async def invite_selected(m: Message, state: FSMContext, repo: SQLiteRepository):
        data = await state.get_data()
        if m.users_shared.request_id != data.get("player_request_id"):
            await m.answer("Этот выбор устарел. Используй текущую кнопку выбора.")
            return
        try:
            players = selected_players(m.users_shared)
        except ValueError:
            await m.answer("Не удалось прочитать участников. Выбери до 10 людей кнопкой Telegram.")
            return
        result = await asyncio.to_thread(repo.invite, data["invite_game_id"], m.from_user.id,
                                        players, int(time.time()))
        messages = {
            "invited": "Приглашения поставлены в очередь.", "unchanged": "Эти люди уже в составе или ожидают ответа.",
            "forbidden": "Приглашать может только организатор.", "closed": "Запись закрыта.", "full": "Состав уже набран.",
        }
        await m.answer(messages[result])
        await ask_player_selection(m, state, draft=False)

    @router.message(InvitePlayers.selection, F.text.in_({"Готово", "Отменить"}))
    async def finish_invites(m: Message, state: FSMContext, repo: SQLiteRepository,
                             timezone: ZoneInfo, venue_resolver: VenueNameResolver | None):
        data = await state.get_data()
        await state.clear()
        await m.answer("Выбор закрыт. Уже отправленные приглашения остаются действительными.",
                       reply_markup=ReplyKeyboardRemove())
        await send_game_card(m, data["invite_game_id"], m.from_user.id, repo, timezone, venue_resolver)

    @router.callback_query(F.data.regexp(r"^player:(accept|decline):\d{1,19}$"))
    async def decide(q: CallbackQuery, repo: SQLiteRepository, timezone: ZoneInfo,
                     venue_resolver: VenueNameResolver | None):
        _, action, raw_id = q.data.split(":")
        participation_id = int(raw_id)
        if not 0 < participation_id < 2**63:
            await q.answer("Заявка не найдена.", show_alert=True)
            return
        result = await asyncio.to_thread(repo.decide_participation, participation_id, q.from_user.id,
                                        action == "accept", int(time.time()))
        messages = {
            "accepted": "Участие подтверждено!", "declined": "Отклонено.", "processed": "Ответ уже учтён.",
            "forbidden": "Это решение доступно другому пользователю.", "missing": "Заявка не найдена.",
            "closed": "Запись закрыта.", "full": "Свободных мест уже нет.",
        }
        await q.answer(messages[result], show_alert=True)
        if result != "forbidden":
            item = await asyncio.to_thread(repo.participation, participation_id)
            if item:
                await send_game_card(q.message, item.game_id, q.from_user.id, repo, timezone, venue_resolver)

    return router
