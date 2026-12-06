import time
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage
from aiogram.types import Update

from pickup_bot.delivery import TelegramDelivery
from pickup_bot.feedback import FeedbackForm
from pickup_bot.keyboards import HOME
from pickup_bot.repository import SQLiteRepository
from test_features import ADMIN, OWNER, TZ, BotFlowCase


class FeedbackTests(BotFlowCase):
    async def submit_feedback(self, text="Добавьте напоминания об игре", message_id=100):
        await self.feed(callback="feedback")
        await self.feed(text, message_id=message_id)

    async def test_menu_label_and_private_flow_do_not_expose_recipient(self):
        labels = [button.text for row in HOME.inline_keyboard for button in row]
        self.assertIn("💬 Ваше мнение", labels)
        text = "Хочется искать игры по уровню\nИ выбирать несколько площадок"
        await self.submit_feedback(text)
        self.assertIsNone(await self.state().get_state())
        queued, = self.repo.pending_feedback(int(time.time()))
        self.assertEqual((queued.user_id, queued.text), (OWNER, text))
        for method, _ in self.sent():
            self.assertNotIn(str(ADMIN), method.text)
            for row in getattr(method.reply_markup, "inline_keyboard", []):
                self.assertTrue(all(button.url is None for button in row))
        self.assertIn("Спасибо", self.sent()[-1][0].text)
        self.assertEqual(self.sent(ADMIN), [])

    async def test_queued_message_is_sent_to_configured_developer_once(self):
        await self.submit_feedback("Хочется фильтр игр")
        recipient = ADMIN + 1
        worker = TelegramDelivery(self.bot, self.repo, "TestBot", TZ, recipient)
        await worker.iteration()
        sent, = self.sent(recipient)
        self.assertIn("Хочется фильтр игр", sent[0].text)
        self.assertIn(f'tg://user?id={OWNER}', sent[0].text)
        self.assertEqual(sent[0].parse_mode, "HTML")
        self.assertEqual(self.repo.pending_feedback(int(time.time())), [])
        await worker.iteration()
        self.assertEqual(len(self.sent(recipient)), 1)

    async def test_text_and_sender_name_are_escaped_and_paragraphs_preserved(self):
        await self.feed(callback="feedback")
        await self.feed("<b>Хочу & добавить</b>\nВторой абзац", first_name="<Имя & автора>", message_id=100)
        await TelegramDelivery(self.bot, self.repo, "TestBot", TZ, ADMIN).iteration()
        text = self.sent(ADMIN)[-1][0].text
        self.assertIn("&lt;b&gt;Хочу &amp; добавить&lt;/b&gt;\nВторой абзац", text)
        self.assertIn("&lt;Имя &amp; автора&gt;", text)
        self.assertNotIn("<b>Хочу", text)

    async def test_invalid_or_non_text_input_keeps_form_open(self):
        await self.feed(callback="feedback")
        for text in ("   ", "x" * 3001):
            await self.feed(text, message_id=100)
            self.assertEqual(await self.state().get_state(), FeedbackForm.text.state)
            self.assertEqual(self.repo.pending_feedback(int(time.time())), [])
        self.sequence += 1
        voice = Update.model_validate({
            "update_id": self.sequence,
            "message": {"message_id": 101, "date": int(time.time()),
                        "from": {"id": OWNER, "is_bot": False, "first_name": "User"},
                        "chat": {"id": OWNER, "type": "private"},
                        "voice": {"file_id": "inert", "file_unique_id": "inert", "duration": 1}},
        }, context={"bot": self.bot})
        await self.dp.feed_update(self.bot, voice)
        self.assertIn("текстом", self.sent()[-1][0].text)
        self.assertEqual(await self.state().get_state(), FeedbackForm.text.state)
        await self.feed("x" * 3000, message_id=102)
        self.assertEqual(len(self.repo.pending_feedback(int(time.time()))), 1)

    async def test_cancel_button_command_and_menu_do_not_queue_messages(self):
        for action in ("feedback:cancel", "/cancel", "home", "/start"):
            await self.feed(callback="feedback")
            if action.startswith("/"):
                await self.feed(action)
            else:
                await self.feed(callback=action)
            self.assertIsNone(await self.state().get_state())
            self.assertEqual(self.repo.pending_feedback(int(time.time())), [])

    async def test_stale_cancel_does_not_cancel_a_game_draft(self):
        await self.feed(callback="new")
        previous = await self.state().get_state()
        await self.feed(callback="feedback:cancel")
        self.assertEqual(await self.state().get_state(), previous)

    async def test_duplicate_input_and_restart_do_not_lose_or_duplicate_feedback(self):
        await self.submit_feedback()
        original, = self.repo.pending_feedback(int(time.time()))
        duplicate = self.repo.create_feedback(OWNER, 100, "User", original.text, int(time.time()))
        self.assertEqual(duplicate, original.id)
        reopened = SQLiteRepository(self.repo.path)
        reopened.initialize()
        worker = TelegramDelivery(self.bot, reopened, "TestBot", TZ, ADMIN)
        await worker.iteration()
        self.assertEqual(len(self.sent(ADMIN)), 1)
        await TelegramDelivery(self.bot, SQLiteRepository(self.repo.path), "TestBot", TZ, ADMIN).iteration()
        self.assertEqual(len(self.sent(ADMIN)), 1)

    async def test_failed_delivery_retries_without_blocking_game_announcements(self):
        self.repo.enable(-100, 0)
        now = int(time.time())
        self.repo.create(game_id="a" * 16, owner_id=OWNER, assembled=1, capacity=4,
                         level="3.0", venue="Известный корт", starts_at=now + 3600, now=now)
        await self.submit_feedback()
        self.transport.fail_admin = True
        await TelegramDelivery(self.bot, self.repo, "TestBot", TZ, ADMIN).iteration()
        self.assertEqual(len(self.sent(-100)), 1)
        pending, = self.repo.pending_feedback(int(time.time()) + 10)
        self.assertEqual(pending.attempts, 1)
        self.transport.fail_admin = False
        with patch("pickup_bot.delivery.time.time", return_value=time.time() + 10):
            await TelegramDelivery(self.bot, SQLiteRepository(self.repo.path), "TestBot", TZ, ADMIN).iteration()
        self.assertEqual(len(self.sent(ADMIN)), 1)

    async def test_retry_after_uses_time_of_failure_and_pauses_sending(self):
        self.repo.create_feedback(OWNER, 100, "User", "Предложение", 100)
        worker = TelegramDelivery(self.bot, self.repo, "TestBot", TZ, ADMIN)
        error = TelegramRetryAfter(method=SendMessage(chat_id=ADMIN, text="stub"), message="Flood wait", retry_after=7)
        sender = AsyncMock(side_effect=error)
        with patch.object(self.bot, "send_message", sender), patch("pickup_bot.delivery.time.time", return_value=500):
            await worker.notify_feedback(100)
            self.assertEqual(worker.pause_until, 508)
            self.assertEqual(self.repo.pending_feedback(507), [])
            self.assertEqual(len(self.repo.pending_feedback(508)), 1)
            await worker.iteration()
            self.assertEqual(sender.await_count, 1)

    async def test_venue_moderation_does_not_consume_feedback_form(self):
        venue = self.repo.submit_venue("https://maps.app.goo.gl/TestCourt", OWNER)
        await self.feed(callback="feedback", uid=ADMIN)
        await self.feed(callback=f"venueadd:{venue.id}", uid=ADMIN)
        prompt = self.sent(ADMIN)[-1][1]
        await self.feed("Корт у моря", uid=ADMIN, reply_to=prompt)
        self.assertEqual(self.repo.venue(venue.id).name, "Корт у моря")
        self.assertEqual(await self.state(ADMIN).get_state(), FeedbackForm.text.state)
        await self.feed("Хочется поиск по площадке", uid=ADMIN, message_id=100)
        feedback, = self.repo.pending_feedback(int(time.time()))
        self.assertEqual(feedback.text, "Хочется поиск по площадке")
