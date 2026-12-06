from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from aiogram.types import InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup
from aiogram_calendar import SimpleCalendar, SimpleCalendarCallback
from aiogram_calendar.schemas import SimpleCalAct

MONTHS = ("Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
          "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь")
WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
CANCEL = "Отменить черновик"


class GameCalendar(SimpleCalendar):
    """Localize the packaged calendar without requiring OS locale installation."""

    def __init__(self, today: date):
        super().__init__(cancel_btn="Отмена", today_btn="Сегодня")
        self.today = today
        self.set_dates_range(
            datetime.combine(today, time.min),
            datetime.combine(today + timedelta(days=366), time.max),
        )

    async def start_calendar(self, year: int | None = None, month: int | None = None) -> InlineKeyboardMarkup:
        year = self.today.year if year is None else year
        month = self.today.month if month is None else month
        markup = await super().start_calendar(year, month)
        markup.inline_keyboard[0][1].text = str(year)
        markup.inline_keyboard[1][1].text = MONTHS[month - 1]
        for button, label in zip(markup.inline_keyboard[2], WEEKDAYS):
            button.text = label
        for row in markup.inline_keyboard[3:-1]:
            for button in row:
                data = SimpleCalendarCallback.unpack(button.callback_data)
                if data.act == SimpleCalAct.day:
                    selected = date(year, month, data.day)
                    button.text = f"[{data.day}]" if selected == self.today else str(data.day)
        return markup


def start_times(day: date, timezone: ZoneInfo, now: int) -> dict[str, int]:
    today = datetime.fromtimestamp(now, timezone).date()
    if not today <= day <= today + timedelta(days=366):
        return {}
    midnight = datetime.combine(day, time.min, timezone)
    choices = {}
    for slot in range(48):
        moment = midnight + timedelta(minutes=30 * slot)
        timestamp = int(moment.timestamp())
        if now < timestamp <= now + 366 * 86400:
            choices[moment.strftime("%H:%M")] = timestamp
    return choices


def end_times(starts_at: int, timezone: ZoneInfo) -> dict[str, int]:
    start = datetime.fromtimestamp(starts_at, timezone)
    choices = {}
    for slot in range(1, 49):
        moment = start + timedelta(minutes=30 * slot)
        label = moment.strftime("%H:%M")
        if moment.date() != start.date():
            label += " (следующий день)"
        choices[label] = int(moment.timestamp())
    return choices


def time_keyboard(choices: dict[str, int]) -> ReplyKeyboardMarkup:
    buttons = [KeyboardButton(text=label) for label in choices]
    rows = [buttons[index:index + 4] for index in range(0, len(buttons), 4)]
    rows.append([KeyboardButton(text=CANCEL)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, one_time_keyboard=True)
