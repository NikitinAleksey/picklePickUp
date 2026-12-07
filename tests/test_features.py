import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import GetChat, GetChatAdministrators, GetMe, SendMessage
from aiogram.types import BotFullInfo, ChatFullInfo, ChatMemberOwner, Message, Update, User
from aiogram_calendar import SimpleCalendarCallback
from aiogram_calendar.schemas import SimpleCalAct

from pickup_bot.__main__ import make_dispatcher
from pickup_bot.creation import Draft
from pickup_bot.delivery import TelegramDelivery
from pickup_bot.domain import announcement
from pickup_bot.repository import SQLiteRepository
from pickup_bot.scheduling import end_times, start_times
from pickup_bot.venues import normalize_maps_url

TZ = ZoneInfo("Asia/Ho_Chi_Minh")
ADMIN = 7225387624
OWNER = 10
URL = "https://maps.app.goo.gl/TestCourt"
BOT = User(id=123456, is_bot=True, first_name="Test", username="TestBot")
BOT_INFO = BotFullInfo(
    **BOT.model_dump(exclude_none=True), can_join_groups=True, can_read_all_group_messages=False,
    supports_guest_queries=False, supports_inline_queries=False, needs_inline_query_location=False,
    can_connect_to_business=False, has_main_web_app=False, has_topics_enabled=False,
    allows_users_to_create_topics=False, has_topic_sidebar=False, can_manage_bots=False,
    supports_join_request_queries=False,
)


class FixedVenueNameResolver:
    async def resolve(self, url: str) -> str | None:
        return "Test court"


class TelegramStub(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.messages = []
        self.fail_admin = False
        self.fail_profiles = False

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        if False:
            yield b""

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, GetMe):
            return BOT_INFO
        if isinstance(method, GetChat):
            if self.fail_profiles:
                raise TelegramForbiddenError(method=method, message="Forbidden")
            return ChatFullInfo(
                id=method.chat_id, type="private", first_name="Организатор", last_name="Игры",
                accent_color_id=0, max_reaction_count=0,
                accepted_gift_types={"unlimited_gifts": False, "limited_gifts": False, "unique_gifts": False,
                                     "premium_subscription": False, "gifts_from_channels": False},
            )
        if isinstance(method, GetChatAdministrators):
            return [ChatMemberOwner(user=User(id=OWNER, is_bot=False, first_name="Owner"), is_anonymous=False)]
        if isinstance(method, SendMessage):
            if self.fail_admin and method.chat_id == ADMIN:
                raise TelegramForbiddenError(method=method, message="Forbidden")
            response = Message.model_validate({
                "message_id": 1000 + len(self.calls), "date": int(time.time()), "from": BOT.model_dump(),
                "chat": {"id": method.chat_id, "type": "private" if method.chat_id > 0 else "supergroup"},
                "text": method.text,
            }, context={"bot": bot})
            self.messages.append((method, response))
            return response
        return True


class BotFlowCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = SQLiteRepository(Path(self.tmp.name) / "test.sqlite3")
        self.repo.initialize()
        self.dp = make_dispatcher(self.repo, TZ, venue_resolver=FixedVenueNameResolver())
        self.transport = TelegramStub()
        self.bot = Bot("123456:inert-test-token", session=self.transport)
        self.sequence = 0

    async def asyncTearDown(self):
        await self.dp.storage.close()
        await self.bot.session.close()

    async def feed(self, text=None, callback=None, uid=OWNER, chat_id=None, topic=None,
                   forum=False, message_id=1, forwarded=False, reply_to=None, sender_chat=None, first_name="User",
                   users_shared=None):
        self.sequence += 1
        chat_id = uid if chat_id is None else chat_id
        user = {"id": uid, "is_bot": False, "first_name": first_name}
        chat = {"id": chat_id, "type": "private" if chat_id > 0 else "supergroup"}
        if chat_id < 0:
            chat.update(title="Пиклбол", is_forum=forum)
        message = {"message_id": message_id, "date": int(time.time()), "chat": chat,
                   "from": BOT.model_dump() if callback else user, "text": text or "Меню"}
        if users_shared is not None:
            message.pop("text")
            message["users_shared"] = users_shared
        if topic is not None:
            message.update(is_topic_message=True, message_thread_id=topic)
        if forwarded:
            message["forward_origin"] = {"type": "user", "date": int(time.time()), "sender_user": BOT.model_dump()}
        if reply_to is not None:
            message["reply_to_message"] = reply_to.model_dump(exclude_none=True)
        if sender_chat is not None:
            message["sender_chat"] = {"id": sender_chat, "type": "supergroup", "title": "Группа"}
        event = {"message": message}
        if callback:
            event = {"callback_query": {"id": str(self.sequence), "from": user, "chat_instance": "test",
                                         "message": message, "data": callback}}
        await self.dp.feed_update(self.bot, Update.model_validate({"update_id": self.sequence, **event},
                                                                  context={"bot": self.bot}))

    def state(self, uid=OWNER):
        return self.dp.fsm.get_context(bot=self.bot, chat_id=uid, user_id=uid)

    def sent(self, uid=OWNER):
        return [(method, response) for method, response in self.transport.messages if method.chat_id == uid]

    async def click(self, label, uid=OWNER):
        for method, response in reversed(self.sent(uid)):
            keyboard = getattr(method.reply_markup, "inline_keyboard", [])
            for row in keyboard:
                for button in row:
                    if button.text == label and button.callback_data:
                        await self.feed(callback=button.callback_data, uid=uid, message_id=response.message_id)
                        return
        self.fail(f"Missing button: {label}")

    async def choose_day(self, day):
        today = datetime.now(TZ).date()
        if (day.year, day.month) != (today.year, today.month):
            await self.click(">")
            # Navigation edits an existing keyboard, so obtain it from the outgoing edit.
            markup = self.transport.calls[-2].reply_markup
        else:
            markup = self.sent()[-1][0].reply_markup
        for row in markup.inline_keyboard:
            for button in row:
                data = SimpleCalendarCallback.unpack(button.callback_data)
                if data.act == SimpleCalAct.day and (data.year, data.month, data.day) == (day.year, day.month, day.day):
                    state = await self.state().get_data()
                    await self.feed(callback=button.callback_data, message_id=state["calendar_message_id"])
                    return
        self.fail("Date button missing")

    async def counts(self, courts=3, capacity=14, owner_participates=True, invitees=()):
        await self.feed(callback="new")
        await self.feed(callback=f"courts:{courts}")
        await self.feed(callback=f"capacity:{capacity}")
        await self.feed(callback="owner_play:yes" if owner_participates else "owner_play:no")
        if invitees:
            data = await self.state().get_data()
            await self.feed(users_shared={"request_id": data["player_request_id"], "users": invitees})
        await self.feed("Продолжить")

    def approve_request(self, game_id, user_id):
        game = self.repo.get(game_id)
        item, = self.repo.pending_participants(game_id, user_id)
        self.assertEqual(self.repo.decide_participation(item.id, game.owner_id, True, int(time.time())), "accepted")

    async def booking(self, *, custom=False, publish=True, estimated_price="150000 VND за всю игру", organizer_name="User",
                      owner_participates=True, invitees=(), capacity=14):
        await self.counts(capacity=capacity, owner_participates=owner_participates, invitees=invitees)
        if custom:
            await self.click("Свой вариант")
            await self.feed("Любители <плюс>")
        else:
            await self.click("2.6–3.0")
        await self.click("Новая площадка — ссылка Google Maps")
        await self.feed(URL)
        tomorrow = datetime.now(TZ).date() + timedelta(days=1)
        await self.choose_day(tomorrow)
        await self.feed("19:00")
        await self.feed("20:30")
        await self.feed(estimated_price, first_name=organizer_name)
        if publish:
            await self.click("Опубликовать")
        return tomorrow


class FlowTests(BotFlowCase):
    async def test_full_creation_separates_courts_capacity_and_time_interval(self):
        self.repo.enable(-100, 73)
        self.repo.enable(-200, 0)
        tomorrow = await self.booking()
        game, = self.repo.upcoming(int(time.time()))
        self.assertEqual((game.courts, game.capacity, game.assembled, game.joined, game.available), (3, 14, 0, 1, 13))
        self.assertEqual(game.ends_at - game.starts_at, 90 * 60)
        self.assertEqual(datetime.fromtimestamp(game.starts_at, TZ).date(), tomorrow)
        self.assertEqual(game.level, "2.6–3.0")
        card = announcement(game, TZ)
        self.assertIn("19:00–20:30", card)
        self.assertIn("Кортов: 3", card)
        self.assertNotIn("Asia/", card)
        self.assertEqual({(item.chat_id, item.topic_id) for item in self.repo.pending(int(time.time()))},
                         {(-100, 73), (-200, 0)})
        self.assertIsNone(await self.state().get_state())

    async def test_custom_level_and_pending_venue_do_not_block_publication(self):
        self.repo.enable(-100, 0)
        await self.booking(custom=True)
        game, = self.repo.upcoming(int(time.time()))
        self.assertEqual(game.level, "Любители <плюс>")
        self.assertEqual(game.venue, "Test court\n" + URL)
        self.assertEqual(self.repo.approved_venues(), [])
        await self.feed(text=f"/start g_{game.id}", uid=99)
        self.assertIn("Любители &lt;плюс&gt;", self.sent(99)[-1][0].text)

    async def test_backend_rejects_forged_counts_and_non_google_urls(self):
        await self.feed(callback="new")
        await self.feed(callback="courts:0")
        self.assertEqual(await self.state().get_state(), Draft.courts.state)
        await self.feed(callback="courts:3")
        await self.feed(callback="capacity:25")
        self.assertEqual(await self.state().get_state(), Draft.capacity.state)
        await self.feed(callback="capacity:14")
        await self.feed(callback="assembled:14")
        self.assertEqual(await self.state().get_state(), Draft.owner_participates.state)
        await self.feed(callback="owner_play:yes")
        await self.feed("Продолжить")
        await self.click("2.0–2.2")
        await self.click("Новая площадка — ссылка Google Maps")
        for value in ("Корт у моря", "https://example.com/maps", "https://www.google.com.evil/maps/x"):
            await self.feed(value)
            self.assertEqual(await self.state().get_state(), Draft.venue_url.state)
            self.assertEqual(self.repo.pending_venues(int(time.time())), [])

    async def test_half_hour_steps_and_cancel_remove_reply_keyboard(self):
        await self.booking(publish=False)
        data = await self.state().get_data()
        await self.state().set_state(Draft.start_time)
        await self.feed("19:15")
        self.assertEqual(await self.state().get_state(), Draft.start_time.state)
        await self.feed("19:00")
        await self.feed("18:30")
        self.assertEqual(await self.state().get_state(), Draft.end_time.state)
        await self.feed("Отменить черновик")
        self.assertIsNone(await self.state().get_state())
        self.assertEqual(await self.state().get_data(), {})
        self.assertTrue(self.sent()[-2][0].reply_markup.remove_keyboard)
        await self.feed(callback=f"pub:{data['game_id']}")
        self.assertEqual(self.repo.upcoming(int(time.time())), [])

    async def test_no_routes_keeps_draft_and_publication_can_be_retried(self):
        await self.booking()
        self.assertEqual(await self.state().get_state(), Draft.confirm.state)
        self.assertEqual(self.repo.upcoming(int(time.time())), [])
        self.repo.enable(-100, 0)
        await self.click("Опубликовать")
        self.assertEqual(len(self.repo.upcoming(int(time.time()))), 1)

    async def test_approval_is_admin_only_and_preserves_admin_game_draft(self):
        venue = self.repo.submit_venue(URL, OWNER)
        repeated = self.repo.submit_venue(URL, 99)
        self.assertEqual(venue.id, repeated.id)
        delivery = TelegramDelivery(self.bot, self.repo, "TestBot", TZ, ADMIN)
        await delivery.iteration()
        self.assertEqual(len(self.sent(ADMIN)), 1)
        await delivery.iteration()
        self.assertEqual(len(self.sent(ADMIN)), 1)
        await self.feed(callback=f"venueadd:{venue.id}")
        self.assertIsNone(self.repo.venue(venue.id).name)
        await self.feed(callback="new", uid=ADMIN)
        await self.feed(callback=f"venueadd:{venue.id}", uid=ADMIN)
        prompt = self.sent(ADMIN)[-1][1]
        await self.feed("Корт у моря", uid=ADMIN, reply_to=prompt)
        self.assertEqual(self.repo.venue(venue.id).name, "Корт у моря")
        self.assertEqual(await self.state(ADMIN).get_state(), Draft.courts.state)
        await self.counts()
        await self.click("4.0+")
        await self.click("Корт у моря")
        self.assertEqual(await self.state().get_state(), Draft.day.state)
        self.assertEqual((await self.state().get_data())["venue"], "Корт у моря\n" + URL)

    async def test_notification_failure_is_retried_and_does_not_block_game_delivery(self):
        self.repo.enable(-100, 0)
        await self.booking()
        self.transport.fail_admin = True
        delivery = TelegramDelivery(self.bot, self.repo, "TestBot", TZ, ADMIN)
        await delivery.iteration()
        self.assertEqual(len(self.sent(-100)), 1)
        self.assertEqual(self.repo.pending_venues(int(time.time())), [])
        self.assertEqual(len(self.repo.pending_venues(int(time.time()) + 10)), 1)
        self.transport.fail_admin = False
        with patch("pickup_bot.delivery.time.time", return_value=time.time() + 10):
            await delivery.iteration()
        self.assertEqual(len(self.sent(ADMIN)), 1)

    async def test_multiple_moderation_prompts_survive_wizard_reset_and_restart(self):
        first = self.repo.submit_venue(URL, OWNER)
        second = self.repo.submit_venue("https://maps.app.goo.gl/AnotherCourt", OWNER)
        await self.feed(callback=f"venueadd:{first.id}", uid=ADMIN)
        first_prompt = self.sent(ADMIN)[-1][1]
        await self.feed(callback=f"venueadd:{second.id}", uid=ADMIN)
        second_prompt = self.sent(ADMIN)[-1][1]
        await self.feed(callback="new", uid=ADMIN)
        self.dp = make_dispatcher(SQLiteRepository(self.repo.path), TZ)
        await self.feed("Первый корт", uid=ADMIN, reply_to=first_prompt)
        await self.feed("Второй корт", uid=ADMIN, reply_to=second_prompt)
        self.assertEqual(self.repo.venue(first.id).name, "Первый корт")
        self.assertEqual(self.repo.venue(second.id).name, "Второй корт")

    async def test_calendar_rejects_stale_malformed_and_past_selections(self):
        await self.booking(publish=False)
        await self.state().set_state(Draft.day)
        data = await self.state().get_data()
        today = datetime.now(TZ).date()
        tomorrow = today + timedelta(days=1)
        callback = SimpleCalendarCallback(act=SimpleCalAct.day, year=tomorrow.year,
                                          month=tomorrow.month, day=tomorrow.day).pack()
        await self.feed(callback=callback, message_id=data["calendar_message_id"] + 1)
        self.assertEqual(await self.state().get_state(), Draft.day.state)
        callback = SimpleCalendarCallback(act=SimpleCalAct.day, year=99999999999999, month=1, day=1).pack()
        await self.feed(callback=callback, message_id=data["calendar_message_id"])
        self.assertEqual(await self.state().get_state(), Draft.day.state)
        yesterday = today - timedelta(days=1)
        callback = SimpleCalendarCallback(act=SimpleCalAct.day, year=yesterday.year,
                                          month=yesterday.month, day=yesterday.day).pack()
        await self.feed(callback=callback, message_id=data["calendar_message_id"])
        self.assertEqual(await self.state().get_state(), Draft.day.state)

    async def test_expired_draft_cannot_publish(self):
        self.repo.enable(-100, 0)
        await self.booking(publish=False)
        data = await self.state().get_data()
        with patch("pickup_bot.creation.time.time", return_value=data["starts_at"]):
            await self.click("Опубликовать")
        self.assertEqual(self.repo.upcoming(int(time.time())), [])
        self.assertEqual(await self.state().get_state(), Draft.day.state)

    async def test_events_pagination_does_not_skip_or_repeat_games(self):
        self.repo.enable(-100, 0)
        now = int(time.time())
        for index in range(10):
            self.repo.create(game_id=f"{index:016x}", owner_id=100 + index, assembled=3, capacity=4,
                             level="3.0", venue=URL, starts_at=now + 3600 + index * 60, now=now)
        await self.feed(callback="events:0", uid=99)
        buttons = self.sent(99)[-1][0].reply_markup.inline_keyboard
        first = {row[0].callback_data for row in buttons if row[0].callback_data.startswith("view:")}
        self.assertEqual(len(first), 8)
        await self.click("Далее →", uid=99)
        buttons = self.sent(99)[-1][0].reply_markup.inline_keyboard
        second = {row[0].callback_data for row in buttons if row[0].callback_data.startswith("view:")}
        self.assertEqual(len(second), 2)
        self.assertFalse(first & second)

    async def test_disconnect_checks_destination_admin_and_only_removes_selected_topic(self):
        self.repo.enable(-100, 73)
        self.repo.enable(-100, 74)
        await self.feed(callback="disconnect:-100:73", uid=99)
        self.assertEqual(len(self.repo.destinations()), 2)
        await self.feed(callback="disconnect:-100:73")
        self.assertEqual([row[1] for row in self.repo.destinations()], [74])

    async def test_last_places_and_updates_are_shared_across_groups(self):
        self.repo.enable(-100, 11)
        self.repo.enable(-200, 22)
        await self.booking()
        game, = self.repo.upcoming(int(time.time()))
        delivery = TelegramDelivery(self.bot, self.repo, "TestBot", TZ)
        await delivery.iteration()
        for uid in range(100, 121):
            self.repo.membership(game.id, uid, "Player", True, int(time.time()))
        def join(uid):
            item, = self.repo.pending_participants(game.id, uid)
            return self.repo.decide_participation(item.id, OWNER, True, int(time.time()))
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(join, range(100, 121)))
        self.assertEqual(results.count("accepted"), 13)
        self.assertEqual(results.count("full"), 8)
        await self.feed(callback=f"join:{game.id}", uid=300)
        self.assertEqual(self.repo.get(game.id).available, 0)
        await delivery.iteration()
        edits = [call for call in self.transport.calls if call.__api_method__ == "editMessageText"]
        self.assertEqual({call.chat_id for call in edits}, {-100, -200})
        self.assertTrue(all("Состав набран" in call.text and call.reply_markup is None for call in edits))

    async def test_public_events_include_full_games_and_exclude_closed_or_past(self):
        self.repo.enable(-100, 0)
        await self.booking()
        game, = self.repo.upcoming(int(time.time()))
        for uid in range(100, 113):
            self.repo.membership(game.id, uid, "Player", True, int(time.time()))
            self.approve_request(game.id, uid)
        await self.feed(callback="events:0", uid=99)
        keyboard = self.sent(99)[-1][0].reply_markup
        self.assertIn("состав набран", keyboard.inline_keyboard[0][0].text)
        self.assertEqual(keyboard.inline_keyboard[0][0].callback_data, f"view:{game.id}")
        self.assertEqual(self.repo.upcoming(game.starts_at), [])
        self.repo.cancel(game.id, OWNER, int(time.time()))
        await self.feed(callback="events:0", uid=99)
        self.assertIn("пока нет", self.sent(99)[-1][0].text)

    async def membership_update(self, *, forum):
        self.sequence += 1
        event = {"update_id": self.sequence, "my_chat_member": {
            "chat": {"id": -100, "type": "supergroup", "title": "Группа", "is_forum": forum},
            "from": {"id": OWNER, "is_bot": False, "first_name": "Owner"}, "date": int(time.time()),
            "old_chat_member": {"status": "left", "user": BOT.model_dump()},
            "new_chat_member": {"status": "member", "user": BOT.model_dump()},
        }}
        await self.dp.feed_update(self.bot, Update.model_validate(event, context={"bot": self.bot}))

    async def test_group_without_topics_connects_after_owner_adds_bot(self):
        await self.membership_update(forum=False)
        self.assertEqual(self.repo.destinations(), [(-100, 0, "Группа")])
        await self.membership_update(forum=False)
        self.assertEqual(len(self.repo.destinations()), 1)

    async def test_forwarded_setup_connects_actual_destination_topic_and_checks_admin(self):
        await self.membership_update(forum=True)
        self.assertEqual(self.repo.destinations(), [])
        await self.feed(callback="connect")
        setup = [method for method, _ in self.sent() if method.text == "/pickup_on@TestBot"]
        self.assertEqual(len(setup), 1)
        for uid, sender in ((99, None), (OWNER, -100)):
            await self.feed(setup[0].text, uid=uid, chat_id=-100, topic=73, forum=True,
                            forwarded=True, sender_chat=sender)
            self.assertEqual(self.repo.destinations(), [])
        await self.feed(setup[0].text, chat_id=-100, topic=73, forum=True, forwarded=True)
        self.assertEqual(self.repo.destinations(), [(-100, 73, "Пиклбол")])
        await self.feed("/pickup_off@TestBot", chat_id=-100, topic=73, forum=True)
        self.assertEqual(self.repo.destinations(), [])


class BoundaryTests(unittest.TestCase):
    def test_maps_validation_and_deduplication(self):
        shared_url = URL + "/?utm_source=x&g_st=share"
        self.assertEqual(normalize_maps_url(shared_url), shared_url)
        self.assertEqual(normalize_maps_url("https://google.com/maps/place/Court"),
                         "https://google.com/maps/place/Court")
        for value in ("http://maps.app.goo.gl/x", "https://google.com@evil.test/maps/x",
                      "https://maps.app.goo.gl:444/x", "https://maps.app.goo.gl/", "https://google.com/search?q=court"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_maps_url(value)

    def test_time_choices_use_local_date_and_allow_explicit_next_day_end(self):
        now = int(datetime(2026, 12, 6, 23, 31, tzinfo=TZ).timestamp())
        self.assertEqual(start_times(datetime(2026, 12, 6).date(), TZ, now), {})
        tomorrow = datetime(2026, 12, 7).date()
        self.assertEqual(len(start_times(tomorrow, TZ, now)), 48)
        start = int(datetime(2026, 12, 7, 23, 30, tzinfo=TZ).timestamp())
        ends = end_times(start, TZ)
        self.assertEqual(ends["00:00 (следующий день)"] - start, 1800)
        self.assertNotIn("23:00", ends)

    def test_existing_database_keeps_legacy_game_and_unknown_schedule(self):
        with tempfile.TemporaryDirectory() as directory:
            import sqlite3
            path = Path(directory) / "legacy.sqlite3"
            with closing(sqlite3.connect(path)) as connection:
                connection.executescript("""
                    CREATE TABLE games(id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL,
                        assembled INTEGER NOT NULL, capacity INTEGER NOT NULL, level TEXT NOT NULL,
                        venue TEXT NOT NULL, starts_at INTEGER NOT NULL, created_at INTEGER NOT NULL,
                        status TEXT NOT NULL DEFAULT 'active', revision INTEGER NOT NULL DEFAULT 1,
                        CHECK(capacity BETWEEN 2 AND 24 AND assembled BETWEEN 1 AND capacity-1));
                    INSERT INTO games VALUES('1111111111111111',10,3,4,'2.6','Old court',2000000000,1,'active',1);
                """)
                connection.commit()
            repo = SQLiteRepository(path)
            repo.initialize()
            repo.initialize()
            game = repo.get("1" * 16)
            self.assertEqual((game.venue, game.available), ("Old court", 1))
            self.assertIsNone(game.courts)
            self.assertIsNone(game.ends_at)
            self.assertEqual(repo.membership(game.id, 99, "Player", True, 2)[0], "requested")
            item, = repo.pending_participants(game.id, 99)
            self.assertEqual(repo.decide_participation(item.id, 10, True, 2), "accepted")
