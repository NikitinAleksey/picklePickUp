import sqlite3
import time
from contextlib import closing

from aiogram.methods import GetChat
from aiogram.types import InlineKeyboardMarkup

from pickup_bot.__main__ import make_dispatcher
from pickup_bot.creation import Draft
from pickup_bot.delivery import TelegramDelivery
from pickup_bot.domain import announcement
from pickup_bot.repository import SQLiteRepository
from test_features import BotFlowCase, OWNER, TZ


class OrganizerAndPriceTests(BotFlowCase):
    def card(self, uid: int):
        for method, _ in reversed(self.sent(uid)):
            if isinstance(method.reply_markup, InlineKeyboardMarkup):
                return method
        self.fail("Card is missing")

    def contact_buttons(self, uid: int):
        return [button for row in self.card(uid).reply_markup.inline_keyboard for button in row
                if button.text == "Написать организатору"]

    async def test_creator_name_and_estimated_price_are_previewed_saved_and_published(self):
        self.repo.enable(-100, 73)
        self.repo.enable(-200, 0)
        price = "120000–150000 VND за всю игру"
        await self.booking(publish=False, estimated_price=price, organizer_name="Алексей")
        preview = self.card(OWNER)
        self.assertIn("Организатор: Алексей", preview.text)
        self.assertIn("Примерная цена с человека: " + price, preview.text)
        await self.click("Опубликовать")
        game, = self.repo.upcoming(int(time.time()))
        self.assertEqual(game.owner_name, "Алексей")
        self.assertEqual(game.estimated_price, price)
        reopened = SQLiteRepository(self.repo.path)
        reopened.initialize()
        self.assertEqual(reopened.get(game.id).estimated_price, price)
        self.assertEqual(reopened.get(game.id).owner_name, "Алексей")
        await TelegramDelivery(self.bot, self.repo, "TestBot", TZ).iteration()
        for chat_id in (-100, -200):
            posted = self.sent(chat_id)[-1][0]
            self.assertIn("Организатор: Алексей", posted.text)
            self.assertIn(price, posted.text)
            self.assertEqual(posted.reply_markup.inline_keyboard[0][0].text, "Подать заявку")

    async def test_registered_player_can_open_correct_organizer_without_username(self):
        self.repo.enable(-100, 0)
        await self.booking()
        game, = self.repo.upcoming(int(time.time()))
        await self.feed(callback=f"view:{game.id}", uid=99)
        self.assertEqual(self.contact_buttons(99), [])
        await self.feed(callback=f"join:{game.id}", uid=99)
        self.approve_request(game.id, 99)
        await self.feed(callback=f"view:{game.id}", uid=99)
        self.assertEqual(len(self.contact_buttons(99)), 1)
        self.assertEqual(self.contact_buttons(99)[0].url, f"tg://user?id={OWNER}")
        self.assertIn("Ты участник", self.card(99).text)
        self.assertIn("Организатор: User", self.card(99).text)
        self.assertFalse(any(isinstance(call, GetChat) for call in self.transport.calls))
        await self.feed(callback=f"view:{game.id}", uid=100)
        self.assertEqual(self.contact_buttons(100), [])
        await self.feed(callback=f"view:{game.id}", uid=OWNER)
        self.assertEqual(self.contact_buttons(OWNER), [])
        await self.feed(callback=f"leave:{game.id}", uid=99)
        self.assertEqual(self.contact_buttons(99), [])

    async def test_organizer_can_still_be_contacted_after_cancellation(self):
        self.repo.enable(-100, 0)
        await self.booking()
        game, = self.repo.upcoming(int(time.time()))
        await self.feed(callback=f"join:{game.id}", uid=99)
        self.approve_request(game.id, 99)
        await self.feed(callback=f"view:{game.id}", uid=99)
        self.repo.cancel(game.id, OWNER, int(time.time()))
        await self.feed(callback=f"view:{game.id}", uid=99)
        self.assertEqual(self.contact_buttons(99)[0].url, f"tg://user?id={OWNER}")
        self.assertIn("Игра отменена", self.card(99).text)

    async def test_legacy_game_resolves_name_once_and_does_not_invent_a_price(self):
        self.repo.enable(-100, 0)
        now = int(time.time())
        self.repo.create(game_id="a" * 16, owner_id=42, assembled=1, capacity=4,
                         level="3.0", venue="Известный корт", starts_at=now + 3600, now=now)
        initial = self.repo.get("a" * 16)
        self.assertIsNone(initial.owner_name)
        self.assertIsNone(initial.estimated_price)
        await self.feed(callback="join:" + "a" * 16, uid=99)
        self.approve_request("a" * 16, 99)
        await self.feed(callback="view:" + "a" * 16, uid=99)
        self.assertIn("Организатор Игры", self.card(99).text)
        self.assertIn("Примерная цена с человека: не указана", self.card(99).text)
        self.assertEqual(self.contact_buttons(99)[0].url, "tg://user?id=42")
        self.assertEqual(self.repo.get("a" * 16).owner_name, "Организатор Игры")
        self.assertGreater(self.repo.get("a" * 16).revision, initial.revision + 1)
        self.dp = make_dispatcher(SQLiteRepository(self.repo.path), TZ)
        await self.feed(callback="view:" + "a" * 16, uid=99)
        self.assertEqual(sum(isinstance(call, GetChat) for call in self.transport.calls), 1)

    async def test_unavailable_legacy_profile_does_not_block_join_or_contact_button(self):
        self.repo.enable(-100, 0)
        now = int(time.time())
        self.repo.create(game_id="a" * 16, owner_id=42, assembled=1, capacity=4,
                         level="3.0", venue="Известный корт", starts_at=now + 3600, now=now)
        self.transport.fail_profiles = True
        await self.feed(callback="join:" + "a" * 16, uid=99)
        self.approve_request("a" * 16, 99)
        await self.feed(callback="view:" + "a" * 16, uid=99)
        self.assertEqual(self.repo.get("a" * 16).joined, 1)
        self.assertIsNone(self.repo.get("a" * 16).owner_name)
        self.assertEqual(self.contact_buttons(99)[0].url, "tg://user?id=42")

    async def test_free_price_and_html_characters_are_shown_without_interpreting_markup(self):
        self.repo.enable(-100, 0)
        await self.booking(estimated_price="0 VND (<оплата не нужна>)", organizer_name="<Host & Co>")
        game, = self.repo.upcoming(int(time.time()))
        self.assertIn("0 VND", announcement(game, TZ))
        await self.feed(callback=f"join:{game.id}", uid=99)
        self.approve_request(game.id, 99)
        await self.feed(callback=f"view:{game.id}", uid=99)
        text = self.card(99).text
        self.assertIn("&lt;Host &amp; Co&gt;", text)
        self.assertIn("&lt;оплата не нужна&gt;", text)
        self.assertNotIn("<Host", text)

    async def test_price_step_rejects_empty_or_oversized_input(self):
        await self.booking(publish=False)
        await self.state().set_state(Draft.price)
        for value in ("   ", "x" * 121):
            await self.feed(value)
            self.assertEqual(await self.state().get_state(), Draft.price.state)
        await self.feed("150000 VND за игру")
        self.assertEqual(await self.state().get_state(), Draft.confirm.state)

    async def test_expired_start_while_entering_price_returns_to_calendar(self):
        await self.booking(publish=False)
        await self.state().set_state(Draft.price)
        await self.state().update_data(starts_at=int(time.time()) - 60)
        await self.feed("150000 VND за игру")
        self.assertEqual(await self.state().get_state(), Draft.day.state)
        self.assertEqual(self.repo.upcoming(int(time.time())), [])

    async def test_invalid_price_rolls_back_game_and_organizer_profile(self):
        self.repo.enable(-100, 0)
        now = int(time.time())
        with self.assertRaises(sqlite3.IntegrityError):
            self.repo.create(game_id="a" * 16, owner_id=42, owner_name="Организатор", assembled=1,
                             capacity=4, level="3.0", venue="Известный корт", starts_at=now + 3600,
                             now=now, estimated_price="")
        self.assertIsNone(self.repo.get("a" * 16))
        self.assertEqual(self.repo.pending(now), [])
        with closing(self.repo._open()) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM organizers").fetchone()[0], 0)
