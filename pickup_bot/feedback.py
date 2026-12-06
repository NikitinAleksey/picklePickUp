import asyncio
import time

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message, ReplyKeyboardRemove

from .keyboards import HOME, kb
from .repository import SQLiteRepository

MAX_FEEDBACK_LENGTH = 3000
CANCEL_FEEDBACK = kb((("Отменить", "feedback:cancel"),))


class FeedbackForm(StatesGroup):
    text = State()


async def cancel_feedback(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отправка сообщения отменена.", reply_markup=HOME)


def make_feedback_router() -> Router:
    router = Router()

    @router.callback_query(F.data == "feedback")
    async def start(q: CallbackQuery, state: FSMContext):
        await q.answer()
        await state.clear()
        await state.set_state(FeedbackForm.text)
        await q.message.answer("💬 Ваше мнение", reply_markup=ReplyKeyboardRemove())
        await q.message.answer("Что хотелось бы изменить или добавить? Напишите одним сообщением.\n"
                               "Сообщение получит разработчик бота.", reply_markup=CANCEL_FEEDBACK)

    @router.callback_query(FeedbackForm.text, F.data == "feedback:cancel")
    async def cancel(q: CallbackQuery, state: FSMContext):
        await q.answer()
        await cancel_feedback(q.message, state)

    @router.message(FeedbackForm.text, F.text)
    async def submit(m: Message, state: FSMContext, repo: SQLiteRepository):
        text = m.text.strip()
        if not 1 <= len(text) <= MAX_FEEDBACK_LENGTH:
            await m.answer(f"Напишите сообщение длиной от 1 до {MAX_FEEDBACK_LENGTH} символов.",
                           reply_markup=CANCEL_FEEDBACK)
            return
        user_name = " ".join(m.from_user.full_name.split())[:120] or "Автор сообщения"
        await asyncio.to_thread(repo.create_feedback, m.from_user.id, m.message_id, user_name, text, int(time.time()))
        await state.clear()
        await m.answer("Спасибо, что поделились! Передадим ваше сообщение разработчику.", reply_markup=HOME)

    @router.message(FeedbackForm.text)
    async def text_required(m: Message):
        await m.answer("Пришлите ваше мнение текстом одним сообщением.", reply_markup=CANCEL_FEEDBACK)

    return router
