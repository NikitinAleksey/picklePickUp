import asyncio
import html
import re
import secrets
import time
from dataclasses import replace
from datetime import datetime
from typing import Protocol

from aiogram import Bot, F, Router
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, ChatMemberUpdated, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .domain import Game, announcement, starts_at_from_input

GROUPS = (ChatType.GROUP, ChatType.SUPERGROUP)
GAME_ID = re.compile(r"[a-f0-9]{16}")
COUNTS = re.compile(r"(\d{1,2})\s*/\s*(\d{1,2})")


class Repository(Protocol):
    def get(self, game_id): ...
    def create(self, **fields): ...
    def membership(self, game_id, user_id, name, joining, now): ...
    def my_games(self, user_id): ...
    def details(self, game_id, viewer_id): ...
    def cancel(self, game_id, user_id, now): ...
    def enable(self, chat_id, topic_id): ...
    def disable(self, chat_id, topic_id): ...
    def disable_chat(self, chat_id): ...


class Draft(StatesGroup):
    counts = State()
    level = State()
    venue = State()
    starts_at = State()
    confirm = State()


def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
        for row in rows
    ])


HOME = kb((("➕ Создать игру", "new"),), (("Мои игры", "mine"),))
BACK = (("В меню", "home"),)
ABORT = kb((("Отменить черновик", "abort"),))
PICK_COUNTS = kb(
    (("1 из 4", "count:1"), ("2 из 4", "count:2"), ("3 из 4", "count:3")),
    (("Отменить черновик", "abort"),),
)


def make_router():
    router = Router()
    private = Router()
    private.message.filter(F.chat.type == ChatType.PRIVATE)
    private.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)

    async def card(message, game_id, viewer_id, repo, timezone):
        game = await asyncio.to_thread(repo.get, game_id)
        if not game:
            await message.answer("Эта заявка не найдена.", reply_markup=HOME)
            return
        mine, people, delivery = await asyncio.to_thread(repo.details, game_id, viewer_id)
        owner = viewer_id == game.owner_id
        open_by_time = game.starts_at > time.time()
        rows = []
        if game.open and open_by_time and not owner and not mine:
            rows.append((("Занять место", f"join:{game.id}"),))
        if mine and game.status == "active" and open_by_time:
            rows.append((("Отказаться от места", f"leave:{game.id}"),))
        if owner and game.status == "active" and open_by_time:
            rows.append((("Отменить игру", f"askcancel:{game.id}"),))
        display = replace(game, status="expired") if not open_by_time and game.status == "active" else game
        body = html.escape(announcement(display, timezone))
        if owner:
            if people:
                body += "\n\nЗаписались через бота:\n" + "\n".join(
                    f'• <a href="tg://user?id={uid}">{html.escape(name)}</a>'
                    for uid, name in people
                )
            if delivery:
                body += (
                    f"\n\nОбъявления: отправлено {delivery['sent']} из {delivery['total']}."
                    f" Ошибок доставки или обновления: {delivery['failed']}."
                )
        elif mine:
            body += "\n\nТы в списке записи."
        await message.answer(body, parse_mode="HTML", reply_markup=kb(*rows, BACK))

    @router.my_chat_member(F.chat.type.in_(GROUPS))
    async def bot_membership(update: ChatMemberUpdated, repo: Repository):
        if update.new_chat_member.status in {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED}:
            await asyncio.to_thread(repo.disable_chat, update.chat.id)

    @router.message(Command("pickup_on", "pickup_off"), F.chat.type.in_(GROUPS))
    async def routes(m: Message, command: CommandObject, repo: Repository, bot: Bot):
        if not m.from_user or m.from_user.is_bot or m.sender_chat is not None:
            await m.reply("Настройку должен включить администратор от своего имени.")
            return
        try:
            admins = await bot.get_chat_administrators(m.chat.id)
        except TelegramAPIError:
            await m.reply("Не могу проверить администраторов этой группы.")
            return
        if m.from_user.id not in {admin.user.id for admin in admins}:
            await m.reply("Менять рассылку может только администратор группы.")
            return
        topic_id = (m.message_thread_id or 0) if m.is_topic_message else 0
        method = repo.enable if command.command == "pickup_on" else repo.disable
        await asyncio.to_thread(method, m.chat.id, topic_id)
        enabled = command.command == "pickup_on"
        await m.reply(
            "Сюда будут приходить новые заявки на пиклбол. Отключение: /pickup_off."
            if enabled else "Новые заявки сюда больше не публикуются."
        )

    @private.message(CommandStart())
    async def start(m: Message, command: CommandObject, repo: Repository, timezone):
        arg = command.args or ""
        if arg.startswith("g_") and GAME_ID.fullmatch(arg[2:]):
            await card(m, arg[2:], m.from_user.id, repo, timezone)
        else:
            await m.answer("Подберём недостающих игроков на пиклбол.", reply_markup=HOME)

    @private.message(Command("cancel"))
    async def cancel_draft_message(m: Message, state: FSMContext):
        await state.clear()
        await m.answer("Черновик закрыт.", reply_markup=HOME)

    @private.callback_query(F.data == "home")
    async def home(q: CallbackQuery):
        await q.answer()
        await q.message.answer("Меню", reply_markup=HOME)

    @private.callback_query(F.data == "abort")
    async def abort(q: CallbackQuery, state: FSMContext):
        await state.clear()
        await q.answer()
        await q.message.answer("Черновик закрыт.", reply_markup=HOME)

    @private.callback_query(F.data == "new")
    async def new(q: CallbackQuery, state: FSMContext):
        await state.clear()
        await state.set_state(Draft.counts)
        await q.answer()
        await q.message.answer(
            "Сколько вас уже и сколько всего нужно? Нажми кнопку или введи, например, 3/4.",
            reply_markup=PICK_COUNTS,
        )

    async def enter_counts(message, state, assembled, capacity):
        await state.update_data(assembled=assembled, capacity=capacity)
        await state.set_state(Draft.level)
        await message.answer("Какой уровень ищем? Например: «DUPR 2.5–3.0» или «любительский».",
                             reply_markup=ABORT)

    @private.callback_query(Draft.counts, F.data.in_({"count:1", "count:2", "count:3"}))
    async def count_button(q: CallbackQuery, state: FSMContext):
        await q.answer()
        await enter_counts(q.message, state, int(q.data[-1]), 4)

    @private.message(Draft.counts, F.text)
    async def count_text(m: Message, state: FSMContext):
        match = COUNTS.fullmatch(m.text.strip())
        if match:
            assembled, capacity = map(int, match.groups())
            if 1 <= assembled < capacity <= 24:
                await enter_counts(m, state, assembled, capacity)
                return
        await m.answer("Введи «уже / всего», например 3/4. Всего: от 2 до 24.",
                       reply_markup=PICK_COUNTS)

    @private.message(Draft.level, F.text)
    async def level(m: Message, state: FSMContext):
        value = " ".join(m.text.split())
        if not 1 <= len(value) <= 80:
            await m.answer("Нужен уровень длиной до 80 символов.", reply_markup=ABORT)
            return
        await state.update_data(level=value)
        await state.set_state(Draft.venue)
        await m.answer("Где играем? Напиши название корта, адрес или ссылку на карту.",
                       reply_markup=ABORT)

    @private.message(Draft.venue, F.text)
    async def venue(m: Message, state: FSMContext, timezone):
        value = " ".join(m.text.split())
        if not 1 <= len(value) <= 250:
            await m.answer("Нужна площадка длиной до 250 символов.", reply_markup=ABORT)
            return
        await state.update_data(venue=value)
        await state.set_state(Draft.starts_at)
        example = datetime.now(timezone).strftime("%d.%m.%Y")
        await m.answer(f"Дата и время игры ({timezone.key}). Формат: {example} 19:30.",
                       reply_markup=ABORT)

    @private.message(Draft.starts_at, F.text)
    async def when(m: Message, state: FSMContext, timezone):
        try:
            starts_at = starts_at_from_input(m.text, timezone, int(time.time()))
        except ValueError:
            await m.answer("Введи будущую дату и время в формате ДД.ММ.ГГГГ ЧЧ:ММ (не дальше года).",
                           reply_markup=ABORT)
            return
        game_id = secrets.token_hex(8)
        data = await state.update_data(starts_at=starts_at, game_id=game_id)
        game = Game(id=game_id, owner_id=m.from_user.id, status="active", revision=1, joined=0,
                    **{key: value for key, value in data.items() if key != "game_id"})
        await state.set_state(Draft.confirm)
        await m.answer(
            announcement(game, timezone),
            reply_markup=kb((("Опубликовать", f"pub:{game_id}"),),
                            (("Отменить черновик", "abort"),)),
        )

    @private.callback_query(Draft.confirm, F.data.startswith("pub:"))
    async def publish(q: CallbackQuery, state: FSMContext, repo: Repository):
        data = await state.get_data()
        if q.data != f"pub:{data.get('game_id')}":
            await q.answer("Это не текущий черновик.", show_alert=True)
            return
        result, count = await asyncio.to_thread(
            repo.create, **data, owner_id=q.from_user.id, now=int(time.time())
        )
        await q.answer()
        if result == "created":
            await state.clear()
            await q.message.answer(
                f"Заявка принята. Публикация поставлена в очередь: {count} мест рассылки. "
                "Статус можно посмотреть в «Мои игры».", reply_markup=HOME
            )
        elif result == "no_targets":
            await q.message.answer(
                "Пока ни одна группа не включила рассылку. Пусть администратор отправит "
                "/pickup_on в нужной группе или топике, потом нажми «Опубликовать» ещё раз."
            )
        elif result == "cooldown":
            await q.message.answer("Между публикациями нужна минута. Попробуй ещё раз чуть позже.")
        elif result == "expired":
            await state.set_state(Draft.starts_at)
            await q.message.answer("Это время уже прошло. Введи новую дату и время.", reply_markup=ABORT)
        else:
            await state.clear()
            await q.message.answer("Эта заявка уже создана.", reply_markup=HOME)

    @private.callback_query(F.data == "mine")
    async def my_games(q: CallbackQuery, repo: Repository, timezone):
        games = await asyncio.to_thread(repo.my_games, q.from_user.id)
        rows = []
        for item in games:
            when = datetime.fromtimestamp(item.starts_at, timezone).strftime("%d.%m %H:%M")
            rows.append(((f"{when} · {item.venue[:32]}", f"view:{item.id}"),))
        await q.answer()
        await q.message.answer("Мои последние игры:" if rows else "Здесь пока пусто.",
                               reply_markup=kb(*rows, BACK))

    @private.callback_query(F.data.regexp(r"^(view|join|leave|askcancel|cancelgame):[a-f0-9]{16}$"))
    async def game_action(q: CallbackQuery, repo: Repository, timezone):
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
            }
            await q.answer(messages[status], show_alert=True)
        await card(q.message, game_id, user.id, repo, timezone)

    @private.callback_query()
    async def stale(q: CallbackQuery):
        await q.answer("Эта кнопка устарела. Открой меню через /start.", show_alert=True)

    @private.message(
        Draft.counts,  # non-text uploads cannot advance this state
    )
    @private.message(Draft.level)
    @private.message(Draft.venue)
    @private.message(Draft.starts_at)
    @private.message(Draft.confirm)
    async def draft_fallback(m: Message, state: FSMContext):
        if await state.get_state() == Draft.confirm.state:
            await m.answer("Используй кнопки под предпросмотром или /cancel.")
        else:
            await m.answer("Нужен текст. Чтобы выйти, нажми «Отменить черновик».", reply_markup=ABORT)

    router.include_router(private)
    return router
