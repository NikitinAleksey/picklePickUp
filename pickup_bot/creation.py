import asyncio
import secrets
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, ForceReply, InlineKeyboardMarkup, Message, ReplyKeyboardRemove
from aiogram_calendar import SimpleCalendarCallback
from aiogram_calendar.schemas import SimpleCalAct
from pydantic import BaseModel, Field, ValidationError, model_validator

from .domain import DEFAULT_GAME_TITLE, Game, Player, announcement, normalize_game_comment, normalize_game_title
from .participants import ask_player_selection, selected_players
from .keyboards import ABORT, HOME, kb
from .repository import SQLiteRepository
from .scheduling import CANCEL, GameCalendar, end_times, start_times, time_keyboard
from .venue_names import VenueNameResolver, ensure_venue_name
from .venues import normalize_venue_name

LEVELS = ("2.0–2.2", "2.3–2.6", "2.6–3.0", "3.0–3.5", "3.5–4.0", "4.0+")
PAGE_SIZE = 8


class GameDraft(BaseModel):
    game_id: str = Field(pattern=r"^[a-f0-9]{16}$", description="Случайный идентификатор текущего черновика игры.")
    courts: int = Field(ge=1, le=2**63 - 1, description="Количество кортов, указанное организатором; не определяет состав.")
    capacity: int = Field(ge=2, le=24, description="Максимальный состав игры, включая играющих и отдыхающих, в людях.")
    owner_participates: bool = Field(default=True, description="Участвует ли организатор в игре; по умолчанию занимает одно место.")
    invitees: list[Player] = Field(default_factory=list, max_length=24,
                                  description="Выбранные в Telegram люди, которым после публикации отправятся приглашения; пока не входят в состав.")
    level: str = Field(min_length=1, max_length=80, description="Выбранный диапазон уровня или собственный текст организатора.")
    venue: str = Field(min_length=1, max_length=2200, description="Название площадки из ссылки или от пользователя и проверенная ссылка Google Maps.")
    starts_at: int = Field(description="Начало игры, Unix-время в секундах, выбранное по местному времени Нячанга.")
    ends_at: int = Field(description="Окончание игры, Unix-время в секундах; может приходиться на следующий день.")
    owner_name: str | None = Field(default=None, min_length=1, max_length=120,
                                  description="Имя организатора из Telegram-профиля, до 120 символов; None, если имя ещё не сохранено.")
    estimated_price: str | None = Field(
        default=None, min_length=1, max_length=120,
        description="Текст организатора о примерной цене за одного человека: сумма или диапазон, валюта и период; None у старой игры.",
    )
    title: str = Field(default=DEFAULT_GAME_TITLE, min_length=1, max_length=80,
                       description="Название игры от организатора; по умолчанию «Добор игроков».")
    comment: str | None = Field(default=None, min_length=1, max_length=500,
                               description="Необязательные условия или пояснения организатора к игре; None означает отсутствие комментария.")

    @model_validator(mode="after")
    def check_game(self):
        if len(self.invitees) + int(self.owner_participates) > self.capacity:
            raise ValueError("Число приглашений превышает максимальный состав.")
        if len({p.user_id for p in self.invitees}) != len(self.invitees):
            raise ValueError("В приглашениях есть повторяющиеся участники.")
        if self.starts_at % 1800 or self.ends_at % 1800:
            raise ValueError("Шаг времени — 30 минут.")
        if not self.starts_at < self.ends_at <= self.starts_at + 86400:
            raise ValueError("Окончание должно быть позже начала, не больше чем на сутки.")
        return self

    def preview(self, owner_id: int) -> Game:
        return Game(id=self.game_id, owner_id=owner_id, status="active", revision=1,
                    assembled=0, joined=int(self.owner_participates), named_roster=True,
                    **self.model_dump(exclude={"game_id", "owner_participates", "invitees"}))


class Draft(StatesGroup):
    courts = State()
    custom_courts = State()
    capacity = State()
    owner_participates = State()
    participants = State()
    level = State()
    custom_level = State()
    venue = State()
    venue_url = State()
    venue_name = State()
    day = State()
    start_time = State()
    end_time = State()
    price = State()
    title = State()
    comment = State()
    confirm = State()


def number_keyboard(prefix: str, first: int, last: int) -> InlineKeyboardMarkup:
    buttons = [(str(value), f"{prefix}:{value}") for value in range(first, last + 1)]
    rows = [tuple(buttons[index:index + 6]) for index in range(0, len(buttons), 6)]
    rows.append((("Отменить черновик", "abort"),))
    return kb(*rows)


async def consume_button(query: CallbackQuery) -> None:
    await query.answer()
    await query.message.edit_reply_markup(reply_markup=None)


async def close_draft(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Черновик закрыт.", reply_markup=ReplyKeyboardRemove())
    await message.answer("Меню", reply_markup=HOME)


async def ask_venue(message: Message, state: FSMContext, repo: SQLiteRepository, offset: int = 0) -> None:
    await state.set_state(Draft.venue)
    venues = await asyncio.to_thread(repo.approved_venues, offset)
    rows = [((venue.name, f"venue:{venue.id}"),) for venue in venues[:PAGE_SIZE]]
    navigation = []
    if offset:
        navigation.append(("← Назад", f"venues:{max(0, offset - PAGE_SIZE)}"))
    if len(venues) > PAGE_SIZE:
        navigation.append(("Далее →", f"venues:{offset + PAGE_SIZE}"))
    if navigation:
        rows.append(tuple(navigation))
    rows.extend([(("Новая площадка — ссылка Google Maps", "venue:new"),),
                 (("Отменить черновик", "abort"),)])
    await message.answer("Где играем? Выбери площадку или добавь ссылку Google Maps.", reply_markup=kb(*rows))


async def ask_day(message: Message, state: FSMContext, timezone: ZoneInfo) -> None:
    await state.set_state(Draft.day)
    await state.update_data(starts_at=None, ends_at=None)
    today = datetime.now(timezone).date()
    await message.answer("Выбери дату игры.", reply_markup=ReplyKeyboardRemove())
    sent = await message.answer("Календарь", reply_markup=await GameCalendar(today).start_calendar())
    await state.update_data(calendar_message_id=sent.message_id)


async def show_draft_preview(message: Message, state: FSMContext, timezone: ZoneInfo, owner_id: int) -> None:
    data = await state.update_data(game_id=secrets.token_hex(8))
    if data["starts_at"] <= time.time():
        await message.answer("Начало игры уже прошло. Выбери новую дату.")
        await ask_day(message, state, timezone)
        return
    draft = GameDraft.model_validate(data)
    await state.set_state(Draft.confirm)
    comment_label = "💬 Изменить комментарий" if draft.comment else "💬 Добавить комментарий"
    names = ", ".join(player.name for player in draft.invitees) or "пока никого"
    await message.answer(f"Ты {'участвуешь' if draft.owner_participates else 'не участвуешь'} в игре.\n"
                         f"Пригласим после публикации: {names}.\n"
                         "В состав войдут только принявшие приглашение. Новые заявки подтверждаешь ты.")
    await message.answer(announcement(draft.preview(owner_id), timezone), reply_markup=kb(
        (("Опубликовать", f"pub:{draft.game_id}"),),
        (("✏️ Изменить название", "draft:title"),),
        ((comment_label, "draft:comment"),),
        (("Отменить черновик", "abort"),),
    ))


def make_creation_router() -> Router:
    router = Router()

    async def is_venue_name(m: Message, repo: SQLiteRepository, admin_id: int) -> bool | dict[str, int]:
        if not m.from_user or m.from_user.id != admin_id or not m.reply_to_message:
            return False
        venue_id = await asyncio.to_thread(repo.venue_review, admin_id, m.reply_to_message.message_id)
        return {"review_venue_id": venue_id} if venue_id is not None else False

    @router.message(is_venue_name)
    async def save_venue_name(m: Message, repo: SQLiteRepository, review_venue_id: int):
        name = " ".join((m.text or "").split())
        if not 1 <= len(name) <= 80:
            await m.answer("Ответь на сообщение с площадкой названием от 1 до 80 символов.")
            return
        changed = await asyncio.to_thread(repo.approve_venue, review_venue_id, name)
        await m.answer("Площадка добавлена в быстрый выбор." if changed else "Площадка уже обработана.")

    @router.callback_query(F.data == "new")
    async def new(q: CallbackQuery, state: FSMContext):
        await state.clear()
        await state.set_state(Draft.courts)
        await q.answer()
        await q.message.answer("Создаём игру.", reply_markup=ReplyKeyboardRemove())
        keyboard = number_keyboard("courts", 1, 6)
        keyboard.inline_keyboard.insert(-1, kb((("Другое количество", "courts:custom"),)).inline_keyboard[0])
        await q.message.answer("Выбери количество кортов.", reply_markup=keyboard)

    async def ask_capacity(message: Message, state: FSMContext, courts: int):
        await state.update_data(courts=courts)
        await state.set_state(Draft.capacity)
        await message.answer("Выбери максимальное количество участников, включая отдыхающих.",
                             reply_markup=number_keyboard("capacity", 2, 24))

    @router.callback_query(Draft.courts, F.data == "courts:custom")
    async def custom_courts(q: CallbackQuery, state: FSMContext):
        await consume_button(q)
        await state.set_state(Draft.custom_courts)
        await q.message.answer("Введи количество кортов целым положительным числом.", reply_markup=ABORT)

    @router.message(Draft.custom_courts, F.text)
    async def courts_text(m: Message, state: FSMContext):
        text = m.text.strip()
        if not text.isascii() or not text.isdigit() or len(text) > 19:
            await m.answer("Нужно целое положительное количество кортов.", reply_markup=ABORT)
            return
        courts = int(text)
        if not 1 <= courts <= 2**63 - 1:
            await m.answer("Нужно целое положительное количество кортов.", reply_markup=ABORT)
            return
        await ask_capacity(m, state, courts)

    @router.callback_query(Draft.courts, F.data.regexp(r"^courts:[1-6]$"))
    async def courts_choice(q: CallbackQuery, state: FSMContext):
        await consume_button(q)
        await ask_capacity(q.message, state, int(q.data.split(":")[1]))

    @router.callback_query(Draft.capacity, F.data.regexp(r"^capacity:\d{1,2}$"))
    async def capacity_choice(q: CallbackQuery, state: FSMContext):
        capacity = int(q.data.split(":")[1])
        if not 2 <= capacity <= 24:
            await q.answer("Выбери состав от 2 до 24 человек.", show_alert=True)
            return
        await consume_button(q)
        await state.update_data(capacity=capacity, owner_participates=True, invitees=[])
        await state.set_state(Draft.owner_participates)
        await q.message.answer("Ты тоже играешь? По умолчанию ты в составе.", reply_markup=kb(
            (("Я участвую ✅", "owner_play:yes"),),
            (("Я не участвую", "owner_play:no"),),
            (("Отменить черновик", "abort"),),
        ))

    @router.callback_query(Draft.owner_participates, F.data.in_({"owner_play:yes", "owner_play:no"}))
    async def owner_choice(q: CallbackQuery, state: FSMContext):
        await consume_button(q)
        await state.update_data(owner_participates=q.data == "owner_play:yes")
        await state.set_state(Draft.participants)
        await ask_player_selection(q.message, state)

    @router.message(Draft.participants, F.users_shared)
    async def draft_players(m: Message, state: FSMContext):
        data = await state.get_data()
        if m.users_shared.request_id != data.get("player_request_id"):
            await m.answer("Этот выбор устарел. Нажми текущую кнопку выбора участников.")
            return
        players = {p["user_id"]: Player.model_validate(p) for p in data["invitees"]}
        try:
            selection = selected_players(m.users_shared)
        except ValueError:
            await m.answer("Не удалось прочитать участников. Выбери до 10 людей кнопкой Telegram.")
            return
        for player in selection:
            if player.user_id != m.from_user.id:
                players[player.user_id] = player
        if len(players) + int(data["owner_participates"]) > data["capacity"]:
            await m.answer("Выбрано больше людей, чем мест. Выбери меньше участников.")
            return
        await state.update_data(invitees=[p.model_dump() for p in players.values()])
        await m.answer("Пригласим: " + ", ".join(p.name for p in players.values()))
        await ask_player_selection(m, state)

    @router.message(Draft.participants, F.text == "Очистить список приглашений")
    async def clear_players(m: Message, state: FSMContext):
        await state.update_data(invitees=[])
        await ask_player_selection(m, state)

    @router.message(Draft.participants, F.text == "Продолжить")
    async def players_done(m: Message, state: FSMContext):
        await m.answer("Участники выбраны. Приглашения отправятся после публикации.", reply_markup=ReplyKeyboardRemove())
        await state.set_state(Draft.level)
        choices = [(label, f"level:{index}") for index, label in enumerate(LEVELS)]
        rows = [tuple(choices[index:index + 2]) for index in range(0, len(choices), 2)]
        rows.extend([(("Свой вариант", "level:custom"),), (("Отменить черновик", "abort"),)])
        await m.answer("Какой уровень ищем?", reply_markup=kb(*rows))

    @router.callback_query(Draft.level, F.data == "level:custom")
    async def custom_level(q: CallbackQuery, state: FSMContext):
        await consume_button(q)
        await state.set_state(Draft.custom_level)
        await q.message.answer("Напиши свой вариант уровня или условия для участников (до 80 символов).",
                               reply_markup=ABORT)

    @router.callback_query(Draft.level, F.data.regexp(r"^level:[0-5]$"))
    async def level_choice(q: CallbackQuery, state: FSMContext, repo: SQLiteRepository):
        await consume_button(q)
        await state.update_data(level=LEVELS[int(q.data.split(":")[1])])
        await ask_venue(q.message, state, repo)

    @router.message(Draft.custom_level, F.text)
    async def level_text(m: Message, state: FSMContext, repo: SQLiteRepository):
        value = " ".join(m.text.split())
        if not 1 <= len(value) <= 80:
            await m.answer("Нужен текст длиной от 1 до 80 символов.", reply_markup=ABORT)
            return
        await state.update_data(level=value)
        await ask_venue(m, state, repo)

    @router.callback_query(Draft.venue, F.data.regexp(r"^venues:\d{1,6}$"))
    async def venue_page(q: CallbackQuery, state: FSMContext, repo: SQLiteRepository):
        await consume_button(q)
        await ask_venue(q.message, state, repo, int(q.data.split(":")[1]))

    @router.callback_query(Draft.venue, F.data == "venue:new")
    async def new_venue(q: CallbackQuery, state: FSMContext):
        await consume_button(q)
        await state.set_state(Draft.venue_url)
        await q.message.answer("Пришли ссылку на площадку в Google Maps.", reply_markup=ABORT)

    @router.callback_query(Draft.venue, F.data.regexp(r"^venue:\d{1,18}$"))
    async def venue_choice(q: CallbackQuery, state: FSMContext, repo: SQLiteRepository, timezone: ZoneInfo):
        venue = await asyncio.to_thread(repo.venue, int(q.data.split(":")[1]))
        if venue is None or venue.name is None:
            await q.answer("Этой площадки нет в быстром выборе.", show_alert=True)
            return
        await consume_button(q)
        await state.update_data(venue=venue.display)
        await ask_day(q.message, state, timezone)

    @router.message(Draft.venue_url, F.text)
    async def venue_link(m: Message, state: FSMContext, repo: SQLiteRepository, timezone: ZoneInfo,
                         venue_resolver: VenueNameResolver | None):
        try:
            venue = await asyncio.to_thread(repo.submit_venue, m.text, m.from_user.id)
        except ValueError as exc:
            await m.answer(str(exc), reply_markup=ABORT)
            return
        name = venue.name or await ensure_venue_name(venue.url, repo, venue_resolver)
        if name is None:
            await state.update_data(unresolved_venue_id=venue.id)
            await state.set_state(Draft.venue_name)
            await m.answer("В этой ссылке не удалось определить название площадки. Как она называется?",
                           reply_markup=ABORT)
            return
        await state.update_data(venue=f"{name}\n{venue.url}")
        await ask_day(m, state, timezone)

    @router.message(Draft.venue_name, F.text)
    async def venue_name_text(m: Message, state: FSMContext, repo: SQLiteRepository, timezone: ZoneInfo):
        try:
            name = normalize_venue_name(m.text)
        except ValueError as exc:
            await m.answer(str(exc), reply_markup=ABORT)
            return
        data = await state.get_data()
        venue = await asyncio.to_thread(repo.venue, data["unresolved_venue_id"])
        name = await asyncio.to_thread(repo.save_venue_name, venue.url, name)
        await state.update_data(venue=f"{name}\n{venue.url}")
        await ask_day(m, state, timezone)

    @router.callback_query(Draft.day, SimpleCalendarCallback.filter())
    async def calendar_choice(q: CallbackQuery, callback_data: SimpleCalendarCallback,
                              state: FSMContext, timezone: ZoneInfo):
        data = await state.get_data()
        if q.message.message_id != data.get("calendar_message_id"):
            await q.answer("Используй календарь текущего черновика.", show_alert=True)
            return
        now = int(time.time())
        today = datetime.fromtimestamp(now, timezone).date()
        calendar = GameCalendar(today)
        action = callback_data.act
        if action == SimpleCalAct.cancel:
            await consume_button(q)
            await close_draft(q.message, state)
            return
        if action == SimpleCalAct.ignore:
            await q.answer()
            return
        try:
            selected = date(callback_data.year, callback_data.month, callback_data.day)
        except (TypeError, ValueError, OverflowError):
            await q.answer("Некорректная дата.", show_alert=True)
            return
        if action == SimpleCalAct.day:
            choices = start_times(selected, timezone, now)
            if not choices:
                await q.answer("Выбери будущую дату не дальше года.", show_alert=True)
                return
            await calendar.process_selection(q, callback_data)
            await q.answer()
            await state.update_data(selected_day=selected.isoformat())
            await state.set_state(Draft.start_time)
            await q.message.answer(f"Дата: {selected:%d.%m.%Y}. Во сколько начинаем?",
                                   reply_markup=time_keyboard(choices))
            return
        if action == SimpleCalAct.today:
            await q.answer()
            if (selected.year, selected.month) != (today.year, today.month):
                await q.message.edit_reply_markup(reply_markup=await calendar.start_calendar())
            return
        year, month = selected.year, selected.month
        if action == SimpleCalAct.prev_y:
            year -= 1
        elif action == SimpleCalAct.next_y:
            year += 1
        elif action == SimpleCalAct.prev_m:
            year, month = (year - 1, 12) if month == 1 else (year, month - 1)
        elif action == SimpleCalAct.next_m:
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        last = today + timedelta(days=366)
        if not (today.year, today.month) <= (year, month) <= (last.year, last.month):
            await q.answer("Можно выбрать дату не дальше года.", show_alert=True)
            return
        await calendar.process_selection(q, callback_data)
        await q.answer()

    @router.message(StateFilter(Draft), F.text == CANCEL)
    async def cancel_reply(m: Message, state: FSMContext):
        await close_draft(m, state)

    @router.message(Draft.start_time, F.text)
    async def start_time_choice(m: Message, state: FSMContext, timezone: ZoneInfo):
        data = await state.get_data()
        choices = start_times(date.fromisoformat(data["selected_day"]), timezone, int(time.time()))
        if not choices:
            await ask_day(m, state, timezone)
            return
        if m.text not in choices:
            await m.answer("Выбери доступное время начала с шагом 30 минут.", reply_markup=time_keyboard(choices))
            return
        starts_at = choices[m.text]
        await state.update_data(starts_at=starts_at)
        await state.set_state(Draft.end_time)
        await m.answer("Во сколько заканчиваем? Время следующего дня отмечено отдельно.",
                       reply_markup=time_keyboard(end_times(starts_at, timezone)))

    @router.message(Draft.end_time, F.text)
    async def end_time_choice(m: Message, state: FSMContext, timezone: ZoneInfo):
        data = await state.get_data()
        if data["starts_at"] <= time.time():
            await m.answer("Начало игры уже прошло. Выбери дату заново.")
            await ask_day(m, state, timezone)
            return
        choices = end_times(data["starts_at"], timezone)
        if m.text not in choices:
            await m.answer("Выбери время окончания кнопкой, позже начала игры.", reply_markup=time_keyboard(choices))
            return
        await state.update_data(ends_at=choices[m.text])
        await state.set_state(Draft.price)
        await m.answer("Укажи примерную цену с человека: сумму или диапазон, валюту и за какой период.\n"
                       "Например: «150000 VND за всю игру». Для отмены — /cancel.",
                       reply_markup=ReplyKeyboardRemove())

    @router.message(Draft.price, F.text)
    async def price(m: Message, state: FSMContext, timezone: ZoneInfo):
        value = " ".join(m.text.split())
        if not 1 <= len(value) <= 120:
            await m.answer("Укажи примерную цену текстом от 1 до 120 символов.", reply_markup=ABORT)
            return
        owner_name = " ".join(m.from_user.full_name.split())[:120] or None
        await state.update_data(estimated_price=value, owner_name=owner_name)
        await m.answer("Проверь заявку перед публикацией.", reply_markup=ReplyKeyboardRemove())
        await show_draft_preview(m, state, timezone, m.from_user.id)

    @router.callback_query(Draft.confirm, F.data == "draft:title")
    async def edit_draft_title(q: CallbackQuery, state: FSMContext):
        await consume_button(q)
        await state.set_state(Draft.title)
        await q.message.answer("Напиши название игры (до 80 символов) или оставь вариант по умолчанию.",
                               reply_markup=kb(((DEFAULT_GAME_TITLE, "draft:title:default"),),
                                               (("Вернуться к предпросмотру", "draft:back"),)))

    @router.callback_query(Draft.title, F.data == "draft:title:default")
    async def default_draft_title(q: CallbackQuery, state: FSMContext, timezone: ZoneInfo):
        await consume_button(q)
        await state.update_data(title=DEFAULT_GAME_TITLE)
        await show_draft_preview(q.message, state, timezone, q.from_user.id)

    @router.message(Draft.title, F.text)
    async def draft_title_text(m: Message, state: FSMContext, timezone: ZoneInfo):
        try:
            title = normalize_game_title(m.text)
        except ValueError as exc:
            await m.answer(str(exc))
            return
        await state.update_data(title=title)
        await show_draft_preview(m, state, timezone, m.from_user.id)

    @router.callback_query(Draft.confirm, F.data == "draft:comment")
    async def edit_draft_comment(q: CallbackQuery, state: FSMContext):
        await consume_button(q)
        await state.set_state(Draft.comment)
        await q.message.answer("Добавь условия или пояснения к игре (до 500 символов). Комментарий необязательный.",
                               reply_markup=kb((("Без комментария", "draft:comment:clear"),),
                                               (("Вернуться к предпросмотру", "draft:back"),)))

    @router.callback_query(Draft.comment, F.data == "draft:comment:clear")
    async def clear_draft_comment(q: CallbackQuery, state: FSMContext, timezone: ZoneInfo):
        await consume_button(q)
        await state.update_data(comment=None)
        await show_draft_preview(q.message, state, timezone, q.from_user.id)

    @router.message(Draft.comment, F.text)
    async def draft_comment_text(m: Message, state: FSMContext, timezone: ZoneInfo):
        try:
            comment = normalize_game_comment(m.text)
        except ValueError as exc:
            await m.answer(str(exc))
            return
        await state.update_data(comment=comment)
        await show_draft_preview(m, state, timezone, m.from_user.id)

    @router.callback_query(StateFilter(Draft.title, Draft.comment), F.data == "draft:back")
    async def back_to_preview(q: CallbackQuery, state: FSMContext, timezone: ZoneInfo):
        await consume_button(q)
        await show_draft_preview(q.message, state, timezone, q.from_user.id)

    @router.callback_query(Draft.confirm, F.data.startswith("pub:"))
    async def publish(q: CallbackQuery, state: FSMContext, repo: SQLiteRepository, timezone: ZoneInfo):
        data = await state.get_data()
        if q.data != f"pub:{data.get('game_id')}":
            await q.answer("Это не текущий черновик.", show_alert=True)
            return
        try:
            draft = GameDraft.model_validate(data)
        except ValidationError:
            await q.answer("Черновик неполный. Создай игру заново.", show_alert=True)
            return
        result, count = await asyncio.to_thread(
            repo.create, **draft.model_dump(exclude={"invitees"}), invitees=draft.invitees,
            owner_id=q.from_user.id, now=int(time.time()),
        )
        await q.answer()
        if result == "created":
            await state.clear()
            await q.message.edit_reply_markup(reply_markup=None)
            await q.message.answer(f"Заявка принята. Публикация поставлена в очередь: {count} мест рассылки.",
                                   reply_markup=HOME)
        elif result == "no_targets":
            await q.message.answer("Пока нет подключённых групп. Подключи группу или тему и повтори публикацию.",
                                   reply_markup=kb((("Подключить группу / тему", "connect"),)))
        elif result == "cooldown":
            await q.message.answer("Между публикациями нужна минута. Попробуй чуть позже.")
        elif result == "expired":
            await q.message.answer("Начало игры уже прошло. Выбери новую дату.")
            await ask_day(q.message, state, timezone)
        else:
            await state.clear()
            await q.message.answer("Эта заявка уже создана.", reply_markup=HOME)

    @router.callback_query(F.data.regexp(r"^venueadd:\d{1,18}$"))
    async def request_venue_name(q: CallbackQuery, repo: SQLiteRepository, admin_id: int):
        if q.from_user.id != admin_id:
            await q.answer("Добавлять площадки в быстрый выбор может только разработчик.", show_alert=True)
            return
        venue = await asyncio.to_thread(repo.venue, int(q.data.split(":")[1]))
        if venue is None or venue.name is not None:
            await q.answer("Площадка уже добавлена или не найдена.", show_alert=True)
            return
        await q.answer()
        sent = await q.message.answer(f"Как назвать площадку в быстром выборе?\n{venue.url}\n"
                                      "Ответь на это сообщение названием (до 80 символов).",
                                      reply_markup=ForceReply(selective=True))
        await asyncio.to_thread(repo.remember_venue_review, admin_id, sent.message_id, venue.id)

    @router.message(StateFilter(Draft))
    async def fallback(m: Message):
        await m.answer("Используй кнопки текущего шага. Для выхода — /cancel.")

    return router
