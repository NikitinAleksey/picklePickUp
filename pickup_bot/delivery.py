import asyncio
import html
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import urlencode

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

from .domain import Game, Participation, PlayerNotice, announcement
from .repository import SQLiteRepository
from .keyboards import kb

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
                text="Подать заявку",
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
        await self.notify_players(now)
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

    async def notify_players(self, now: int) -> None:
        for notice in await asyncio.to_thread(self.repository.pending_player_notices, now):
            item = await asyncio.to_thread(self.repository.participation, notice.participation_id)
            game = await asyncio.to_thread(self.repository.get, item.game_id) if item else None
            expected_status = notice.kind if notice.kind in {"accepted", "declined"} else "pending"
            if (item is None or game is None or item.status != expected_status
                    or game.status != "active" or game.starts_at <= time.time()):
                await asyncio.to_thread(self.repository.finish_player_notice, notice.id)
                continue
            if not await asyncio.to_thread(self.repository.is_latest_participation, item):
                await asyncio.to_thread(self.repository.finish_player_notice, notice.id)
                continue
            if notice.kind == "accepted":
                mine, _, _ = await asyncio.to_thread(self.repository.details, game.id, item.user_id)
                if not mine:
                    await asyncio.to_thread(self.repository.finish_player_notice, notice.id)
                    continue
            text, keyboard = self.player_notice_content(notice, item, game)
            try:
                await self.bot.send_message(notice.recipient_id, text, parse_mode="HTML", reply_markup=keyboard,
                                            link_preview_options=LinkPreviewOptions(is_disabled=True))
            except TelegramRetryAfter as exc:
                self.pause_until = int(time.time()) + int(exc.retry_after) + 1
                await asyncio.to_thread(self.repository.retry_player_notice, notice.id, self.pause_until)
                return
            except (TelegramForbiddenError, TelegramBadRequest, TelegramNotFound):
                if notice.kind == "invitation":
                    await asyncio.to_thread(self.repository.invitation_unreachable, notice)
                else:
                    await asyncio.to_thread(self.repository.finish_player_notice, notice.id)
                continue
            except TelegramAPIError:
                delay = min(300, 2 ** min(notice.attempts + 1, 9))
                await asyncio.to_thread(self.repository.retry_player_notice, notice.id, int(time.time()) + delay)
                continue
            await asyncio.to_thread(self.repository.finish_player_notice, notice.id)

    def player_notice_content(self, notice: PlayerNotice, item: Participation,
                              game: Game) -> tuple[str, InlineKeyboardMarkup]:
        when = datetime.fromtimestamp(game.starts_at, self.timezone).strftime("%d.%m.%Y %H:%M")
        summary = f"{html.escape(game.title)}\n{when} · {html.escape(game.venue_title[:120])}"
        keyboard = kb((("Открыть игру", f"view:{game.id}"),))
        if notice.kind == "request":
            text = f'Новая заявка: <a href="tg://user?id={item.user_id}">{html.escape(item.name)}</a>\n{summary}'
            keyboard = kb((("Подтвердить", f"player:accept:{item.id}"),
                           ("Отклонить", f"player:decline:{item.id}")),
                          (("Открыть игру", f"view:{game.id}"),))
        elif notice.kind == "invitation":
            text = f"{html.escape(game.owner_name or 'Организатор')} приглашает тебя в игру:\n{summary}\nПримешь приглашение?"
            keyboard = kb((("Принять приглашение", f"player:accept:{item.id}"),),
                          (("Отклонить приглашение", f"player:decline:{item.id}"),),
                          (("Открыть игру", f"view:{game.id}"),))
        elif notice.kind == "share_invitation":
            link = f"https://t.me/{self.username}?start=i_{item.id}"
            text = f"Не удалось доставить приглашение участнику {html.escape(item.name)}.\n{summary}\n"
            text += f"Отправь ему персональную ссылку:\n{link}"
            keyboard.inline_keyboard.insert(0, [InlineKeyboardButton(
                text="Отправить приглашение", url="https://t.me/share/url?" + urlencode({"url": link}),
            )])
        elif item.kind == "request":
            text = "Организатор подтвердил твоё участие." if notice.kind == "accepted" else "Организатор отклонил твою заявку."
            text += f"\n{summary}"
        else:
            text = f"{html.escape(item.name)} "
            text += "принял(а) приглашение." if notice.kind == "accepted" else "отклонил(а) приглашение."
            text += f"\n{summary}"
        return text, keyboard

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
