import asyncio
import html
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions

from .domain import announcement
from .repository import SQLiteRepository

log = logging.getLogger(__name__)


class TelegramDelivery:
    def __init__(self, bot: Bot, repository: SQLiteRepository, username: str,
                 timezone: ZoneInfo, admin_id: int | None = None):
        self.bot = bot
        self.repository = repository
        self.username = username
        self.timezone = timezone
        self.pause_until = 0
        self.admin_id = admin_id

    def keyboard(self, game):
        if not game.open:
            return None
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="Записаться",
                url=f"https://t.me/{self.username}?start=g_{game.id}",
            )
        ]])

    async def iteration(self):
        now = int(time.time())
        await asyncio.to_thread(self.repository.expire, now)
        if now < self.pause_until:
            return
        await self.notify_venues(now)
        if now < self.pause_until:
            return
        await self.notify_feedback(now)
        if now < self.pause_until:
            return
        for delivery in await asyncio.to_thread(self.repository.pending, now):
            game = await asyncio.to_thread(self.repository.get, delivery.game_id)
            if game is None or not await asyncio.to_thread(self.repository.still_enabled, delivery):
                continue
            if delivery.message_id is None and game.status != "active":
                await asyncio.to_thread(
                    self.repository.retry, delivery, now, "Запись уже закрыта", True
                )
                continue
            try:
                payload = {
                    "chat_id": delivery.chat_id, "text": announcement(game, self.timezone),
                    "reply_markup": self.keyboard(game),
                    "link_preview_options": LinkPreviewOptions(is_disabled=True),
                }
                if delivery.message_id is None:
                    message = await self.bot.send_message(
                        **payload, message_thread_id=delivery.topic_id or None
                    )
                    message_id = message.message_id
                else:
                    message_id = delivery.message_id
                    await self.bot.edit_message_text(**payload, message_id=message_id)
            except TelegramRetryAfter as exc:
                self.pause_until = int(time.time()) + int(exc.retry_after) + 1
                await asyncio.to_thread(
                    self.repository.retry, delivery, self.pause_until, "Telegram flood wait"
                )
                break
            except TelegramBadRequest as exc:
                if delivery.message_id is not None and "message is not modified" in exc.message.lower():
                    message_id = delivery.message_id
                else:
                    await self.failed(delivery, exc, permanent=True)
                    continue
            except (TelegramForbiddenError, TelegramNotFound) as exc:
                await self.failed(delivery, exc, permanent=True)
                continue
            except (TelegramNetworkError, TelegramServerError, TelegramAPIError) as exc:
                await self.failed(delivery, exc)
                continue
            await asyncio.to_thread(self.repository.delivered, delivery, message_id, game.revision)

    async def notify_venues(self, now: int) -> None:
        if self.admin_id is None:
            return
        for venue in await asyncio.to_thread(self.repository.pending_venues, now):
            try:
                message = await self.bot.send_message(
                    chat_id=self.admin_id,
                    text=(f"Предложена площадка пользователем {venue.submitted_by}:\n{venue.url}\n\n"
                          "Ссылку можно использовать в игре сразу. Добавить площадку в быстрый выбор?"),
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="Добавить", callback_data=f"venueadd:{venue.id}"),
                    ]]),
                )
            except TelegramRetryAfter as exc:
                self.pause_until = now + int(exc.retry_after) + 1
                await asyncio.to_thread(self.repository.retry_venue_notice, venue.id, self.pause_until)
                return
            except TelegramAPIError as exc:
                log.warning("Venue notification failed: %s", type(exc).__name__)
                delay = min(300, 2 ** min(venue.notice_attempts + 1, 9))
                await asyncio.to_thread(self.repository.retry_venue_notice, venue.id, now + delay)
                continue
            await asyncio.to_thread(self.repository.venue_notified, venue.id, message.message_id)

    async def failed(self, delivery, exc, permanent=False):
        # Do not log exception URLs or sensitive payloads.
        reason = type(exc).__name__
        log.warning("Delivery %s chat=%s topic=%s permanent=%s",
                    reason, delivery.chat_id, delivery.topic_id, permanent)
        delay = min(300, 2 ** min(delivery.attempts + 1, 9))
        await asyncio.to_thread(
            self.repository.retry, delivery, int(time.time()) + delay, reason, permanent
        )

    async def notify_feedback(self, now: int) -> None:
        if self.admin_id is None:
            return
        for feedback in await asyncio.to_thread(self.repository.pending_feedback, now):
            received = datetime.fromtimestamp(feedback.created_at, self.timezone).strftime("%d.%m.%Y %H:%M")
            body = ("💬 Обратная связь\n"
                    f'От: <a href="tg://user?id={feedback.user_id}">{html.escape(feedback.user_name)}</a>\n'
                    f"Получено ботом: {received}\n\n{html.escape(feedback.text)}")
            try:
                message = await self.bot.send_message(chat_id=self.admin_id, text=body, parse_mode="HTML")
            except TelegramRetryAfter as exc:
                self.pause_until = int(time.time()) + int(exc.retry_after) + 1
                await asyncio.to_thread(self.repository.retry_feedback, feedback.id, self.pause_until)
                return
            except TelegramAPIError as exc:
                log.warning("Feedback notification failed: %s", type(exc).__name__)
                delay = min(300, 2 ** min(feedback.attempts + 1, 9))
                await asyncio.to_thread(self.repository.retry_feedback, feedback.id, int(time.time()) + delay)
                continue
            await asyncio.to_thread(self.repository.feedback_delivered, feedback.id, message.message_id)

    async def run(self):
        while True:
            try:
                await self.iteration()
            except Exception:
                log.exception("Delivery iteration failed")
            await asyncio.sleep(2)
