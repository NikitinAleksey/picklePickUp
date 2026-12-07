from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Literal

from pydantic import BaseModel, Field

DEFAULT_GAME_TITLE = "Добор игроков"
ParticipationKind = Literal["request", "invitation"]
ParticipationStatus = Literal["pending", "accepted", "declined", "withdrawn"]
PlayerNoticeKind = Literal["request", "invitation", "accepted", "declined", "share_invitation"]


class Player(BaseModel):
    user_id: int = Field(gt=0, le=2**52, description="Числовой идентификатор выбранного пользователя Telegram.")
    name: str = Field(min_length=1, max_length=120, description="Имя участника из Telegram, до 120 символов.")


@dataclass(frozen=True, slots=True)
class Participation:
    id: int
    game_id: str
    user_id: int
    name: str
    kind: ParticipationKind
    status: ParticipationStatus


@dataclass(frozen=True, slots=True)
class PlayerNotice:
    id: int
    participation_id: int
    kind: PlayerNoticeKind
    recipient_id: int
    attempts: int


def normalize_game_title(value: str) -> str:
    title = " ".join(value.split())
    if not 1 <= len(title) <= 80:
        raise ValueError("Название должно содержать от 1 до 80 символов.")
    return title


def normalize_game_comment(value: str | None) -> str | None:
    comment = value.strip() if value is not None else None
    if comment == "":
        return None
    if comment is not None and len(comment) > 500:
        raise ValueError("Комментарий должен быть не длиннее 500 символов.")
    return comment


@dataclass(frozen=True, slots=True)
class Game:
    id: str
    owner_id: int
    assembled: int
    capacity: int
    level: str
    venue: str
    starts_at: int
    status: str
    revision: int
    joined: int
    courts: int | None = None
    ends_at: int | None = None
    venue_name: str | None = None
    owner_name: str | None = None
    estimated_price: str | None = None
    title: str = DEFAULT_GAME_TITLE
    comment: str | None = None
    named_roster: bool = False

    @property
    def venue_url(self) -> str | None:
        last_line = self.venue.splitlines()[-1]
        return last_line if last_line.lower().startswith(("https://", "http://")) else None

    @property
    def venue_title(self) -> str:
        if self.venue_name:
            return self.venue_name
        first_line = self.venue.splitlines()[0]
        if not first_line.lower().startswith(("https://", "http://")):
            return first_line
        return "Название площадки не определено"

    @property
    def venue_display(self) -> str:
        if self.venue_name and self.venue_url:
            return f"{self.venue_name}\n{self.venue_url}"
        return self.venue

    @property
    def available(self) -> int:
        return self.capacity - self.assembled - self.joined

    @property
    def open(self) -> bool:
        return self.status == "active" and self.available > 0


@dataclass(frozen=True, slots=True)
class Delivery:
    game_id: str
    chat_id: int
    topic_id: int
    message_id: int | None
    attempts: int


@dataclass(frozen=True, slots=True)
class Venue:
    id: int
    url: str
    name: str | None
    submitted_by: int
    notice_attempts: int

    @property
    def display(self) -> str:
        return f"{self.name}\n{self.url}" if self.name else self.url


@dataclass(frozen=True, slots=True)
class FeedbackMessage:
    id: int
    user_id: int
    user_name: str
    text: str
    created_at: int
    attempts: int


def starts_at_from_input(value: str, tz: ZoneInfo, now: int) -> int:
    value = datetime.strptime(value.strip(), "%d.%m.%Y %H:%M").replace(tzinfo=tz)
    timestamp = int(value.timestamp())
    if not now < timestamp <= now + 366 * 86400:
        raise ValueError("Время должно быть в будущем, не дальше года.")
    return timestamp


def announcement(game: Game, tz: ZoneInfo) -> str:
    start = datetime.fromtimestamp(game.starts_at, tz).strftime("%d.%m.%Y в %H:%M")
    if game.ends_at is not None:
        end = datetime.fromtimestamp(game.ends_at, tz)
        same_day = end.date() == datetime.fromtimestamp(game.starts_at, tz).date()
        start += "–" + end.strftime("%H:%M" if same_day else "%d.%m в %H:%M")
    courts = f"Кортов: {game.courts}\n" if game.courts is not None else ""
    organizer = f"Организатор: {game.owner_name}\n" if game.owner_name else ""
    price = game.estimated_price if game.estimated_price is not None else "не указана"
    comment = f"\n\nКомментарий:\n{game.comment}" if game.comment is not None else ""
    if game.status == "cancelled":
        status = "❌ Игра отменена"
    elif game.status == "expired":
        status = "⏱ Запись закрыта: время игры наступило"
    elif game.available == 0:
        status = "✅ Состав набран"
    else:
        status = f"🟢 Свободных мест: {game.available}"
    return (
        f"🏓 {game.title}\n\n"
        f"📅 {start}\n📍 {game.venue_display}\n"
        f"{courts}Уровень: {game.level}\n{organizer}"
        f"Примерная цена с человека: {price}\n"
        f"Состав: {game.assembled + game.joined}/{game.capacity}\n\n{status}\n"
        f"Заявку подтверждает организатор.{comment}"
    )
