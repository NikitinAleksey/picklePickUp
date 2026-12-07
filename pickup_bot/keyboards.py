from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


def kb(*rows: tuple[tuple[str, str], ...]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
        for row in rows
    ])


HOME = kb(
    (("➕ Создать игру", "new"),),
    (("📅 Актуальные игры", "events:0"),),
    (("🎯 Я организую", "mine:organizer:0"),),
    (("🏓 Я участвую", "mine:participant:0"),),
    (("📨 Заявки и приглашения", "mine:pending:0"),),
    (("Подключить группу / тему", "connect"),),
    (("💬 Ваше мнение", "feedback"),),
)
BACK = (("В меню", "home"),)
ABORT = kb((("Отменить черновик", "abort"),))
