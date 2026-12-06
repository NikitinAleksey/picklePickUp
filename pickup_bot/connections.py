import asyncio
import logging

from aiogram import Bot, F, Router
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, ChatMemberUpdated, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .keyboards import BACK, kb
from .repository import SQLiteRepository

GROUPS = (ChatType.GROUP, ChatType.SUPERGROUP)
log = logging.getLogger(__name__)


async def is_admin(bot: Bot, chat_id: int, user_id: int) -> bool:
    try:
        admins = await bot.get_chat_administrators(chat_id)
    except TelegramAPIError:
        return False
    return user_id in {member.user.id for member in admins}


async def setup_instructions(bot: Bot, chat_id: int) -> None:
    profile = await bot.me()
    await bot.send_message(chat_id,
                           "Чтобы выбрать место для объявлений, перешли следующее сообщение в нужную тему. "
                           "Бот сам подключит её. Пересылать должен администратор от своего имени.")
    await bot.send_message(chat_id, f"/pickup_on@{profile.username}")


def make_connections_router() -> Router:
    router = Router()

    @router.my_chat_member(F.chat.type.in_(GROUPS))
    async def membership(update: ChatMemberUpdated, repo: SQLiteRepository, bot: Bot):
        status = update.new_chat_member.status
        if status in {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED}:
            await asyncio.to_thread(repo.disable_chat, update.chat.id)
            return
        if status not in {ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR}:
            return
        if update.old_chat_member.status not in {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED}:
            return
        if not await is_admin(bot, update.chat.id, update.from_user.id):
            return
        await asyncio.to_thread(repo.remember_chat, update.chat.id, update.chat.title or "Группа",
                                bool(update.chat.is_forum))
        try:
            if update.chat.is_forum:
                await setup_instructions(bot, update.chat.id)
            else:
                await bot.send_message(update.chat.id,
                                       "Готово, новые объявления будут публиковаться здесь. Отключение: /pickup_off.")
                await asyncio.to_thread(repo.enable, update.chat.id, 0)
        except TelegramAPIError as exc:
            log.warning("Group setup failed: %s chat=%s", type(exc).__name__, update.chat.id)

    @router.message(Command("pickup_on", "pickup_off"), F.chat.type.in_(GROUPS))
    async def configure(m: Message, command: CommandObject, repo: SQLiteRepository, bot: Bot):
        if not m.from_user or m.from_user.is_bot or m.sender_chat is not None:
            await m.reply("Подключить или отключить рассылку должен администратор от своего имени.")
            return
        if not await is_admin(bot, m.chat.id, m.from_user.id):
            await m.reply("Менять рассылку может только администратор группы.")
            return
        topic_id = (m.message_thread_id or 0) if m.is_topic_message else 0
        await asyncio.to_thread(repo.remember_chat, m.chat.id, m.chat.title or "Группа", bool(m.chat.is_forum))
        method = repo.enable if command.command == "pickup_on" else repo.disable
        await asyncio.to_thread(method, m.chat.id, topic_id)
        await m.reply("Готово, сюда будут приходить новые заявки на пиклбол. Отключение: /pickup_off."
                      if command.command == "pickup_on" else "Новые заявки сюда больше не публикуются.")

    @router.callback_query(F.data == "connect", F.message.chat.type == ChatType.PRIVATE)
    async def connect(q: CallbackQuery, bot: Bot, repo: SQLiteRepository):
        await q.answer()
        profile = await bot.me()
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Добавить бота в группу", url=f"https://t.me/{profile.username}?startgroup=pickup"),
        ]])
        await q.message.answer(
            "Добавь бота в свою группу. Без тем рассылка подключится автоматически.\n\n"
            "Если есть темы — перешли следующее сообщение в нужную тему. "
            "Если бот уже в группе, повторно добавлять его не нужно. "
            "Пересылай от своего имени, чтобы бот мог проверить права администратора.",
            reply_markup=keyboard,
        )
        await q.message.answer(f"/pickup_on@{profile.username}")
        destinations = await asyncio.to_thread(repo.destinations)
        rows = []
        for chat_id, topic_id, title in destinations:
            if await is_admin(bot, chat_id, q.from_user.id):
                suffix = " · подключённая тема" if topic_id else ""
                rows.append(((f"Отключить: {title[:40]}{suffix}", f"disconnect:{chat_id}:{topic_id}"),))
        await q.message.answer("Подключённые места рассылки:" if rows else "Подключённых тобой мест пока нет.",
                               reply_markup=kb(*rows, BACK))

    @router.callback_query(F.data.regexp(r"^disconnect:-\d{1,18}:\d{1,18}$"), F.message.chat.type == ChatType.PRIVATE)
    async def disconnect(q: CallbackQuery, repo: SQLiteRepository, bot: Bot):
        _, chat_id, topic_id = q.data.split(":")
        if not await is_admin(bot, int(chat_id), q.from_user.id):
            await q.answer("Нужны права администратора этой группы.", show_alert=True)
            return
        await asyncio.to_thread(repo.disable, int(chat_id), int(topic_id))
        await q.answer("Рассылка отключена.")
        await q.message.edit_reply_markup(reply_markup=kb(BACK))

    return router
