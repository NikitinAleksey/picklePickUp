from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo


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


def starts_at_from_input(value: str, tz: ZoneInfo, now: int) -> int:
    value = datetime.strptime(value.strip(), "%d.%m.%Y %H:%M").replace(tzinfo=tz)
    timestamp = int(value.timestamp())
    if not now < timestamp <= now + 366 * 86400:
        raise ValueError("Время должно быть в будущем, не дальше года.")
    return timestamp


def announcement(game: Game, tz: ZoneInfo) -> str:
    start = datetime.fromtimestamp(game.starts_at, tz).strftime("%d.%m.%Y в %H:%M")
    if game.status == "cancelled":
        status = "❌ Игра отменена"
    elif game.status == "expired":
        status = "⏱ Запись закрыта: время игры наступило"
    elif game.available == 0:
        status = "✅ Состав набран"
    else:
        status = f"🟢 Свободных мест: {game.available}"
    return (
        f"🏓 Пиклбол: добор игроков\n\n"
        f"📅 {start} ({tz.key})\n📍 {game.venue}\n"
        f"Уровень: {game.level}\n"
        f"Состав: {game.assembled + game.joined}/{game.capacity}\n\n{status}"
    )

