import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage

from pickup_bot.delivery import TelegramDelivery
from pickup_bot.domain import Player
from pickup_bot.repository import SQLiteRepository
from test_features import BotFlowCase, OWNER, TZ


class ParticipationRepositoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = SQLiteRepository(Path(directory.name) / "test.sqlite3")
        self.repo.initialize()
        self.repo.enable(-100, 0)
        self.now = int(time.time())
        self.game_id = "a" * 16
        self.repo.create(game_id=self.game_id, owner_id=OWNER, owner_name="Организатор", capacity=2,
                         level="3.0", venue="Корт", starts_at=self.now + 3600, now=self.now,
                         owner_participates=True)

    def request(self, user_id=99):
        status, _ = self.repo.membership(self.game_id, user_id, "Игрок", True, self.now)
        self.assertEqual(status, "requested")
        item, = self.repo.pending_participants(self.game_id, user_id)
        return item

    def test_request_needs_owner_and_repeated_decision_is_idempotent(self):
        item = self.request()
        self.assertEqual(self.repo.get(self.game_id).available, 1)
        self.assertEqual(self.repo.decide_participation(item.id, 99, True, self.now), "forbidden")
        self.assertEqual(self.repo.decide_participation(item.id, OWNER, True, self.now), "accepted")
        revision = self.repo.get(self.game_id).revision
        self.assertEqual(self.repo.decide_participation(item.id, OWNER, True, self.now), "processed")
        self.assertEqual(self.repo.get(self.game_id).revision, revision)
        self.assertEqual(self.repo.get(self.game_id).available, 0)

    def test_concurrent_confirmations_share_last_slot_and_lose_no_requests(self):
        first = self.request(99)
        second = self.request(100)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda item: self.repo.decide_participation(item.id, OWNER, True, self.now),
                                    (first, second)))
        self.assertCountEqual(results, ["accepted", "full"])
        self.assertEqual(self.repo.get(self.game_id).joined, 2)
        self.assertEqual(len(self.repo.pending_participants(self.game_id, OWNER)), 1)

    def test_withdrawal_and_new_request_make_old_buttons_inert(self):
        first = self.request()
        self.assertEqual(self.repo.membership(self.game_id, 99, "Игрок", True, self.now)[0], "requested")
        self.assertEqual(len(self.repo.pending_participants(self.game_id, OWNER)), 1)
        self.repo.membership(self.game_id, 99, "Игрок", False, self.now)
        second = self.request()
        self.assertNotEqual(first.id, second.id)
        self.assertEqual(self.repo.decide_participation(first.id, OWNER, True, self.now), "processed")
        self.assertEqual(self.repo.get(self.game_id).available, 1)

    def test_invitation_requires_invitees_consent_and_does_not_reserve(self):
        self.assertEqual(self.repo.invite(self.game_id, 99, [Player(user_id=99, name="Игрок")], self.now), "forbidden")
        self.assertEqual(self.repo.invite(self.game_id, OWNER, [Player(user_id=99, name="Игрок")], self.now), "invited")
        item, = self.repo.pending_participants(self.game_id, 99)
        self.assertEqual(self.repo.get(self.game_id).available, 1)
        self.assertEqual(self.repo.decide_participation(item.id, OWNER, True, self.now), "forbidden")
        self.assertEqual(self.repo.membership(self.game_id, 99, "Игрок", True, self.now)[0], "invited")
        self.assertEqual(self.repo.decide_participation(item.id, 99, True, self.now), "accepted")
        self.assertEqual(self.repo.get(self.game_id).available, 0)
        self.assertEqual(self.repo.membership(self.game_id, 99, "Игрок", False, self.now)[0], "left")
        self.assertEqual(self.repo.get(self.game_id).available, 1)

    def test_declined_player_can_apply_again_and_cancelled_or_started_games_reject_consent(self):
        item = self.request()
        self.assertEqual(self.repo.decide_participation(item.id, OWNER, False, self.now), "declined")
        item = self.request()
        self.assertEqual(self.repo.decide_participation(item.id, OWNER, True, self.now + 3600), "closed")
        self.repo.cancel(self.game_id, OWNER, self.now)
        self.assertEqual(self.repo.decide_participation(item.id, OWNER, True, self.now), "closed")
        self.assertEqual(self.repo.get(self.game_id).available, 1)

    def test_organizer_may_leave_and_rejoin_without_changing_ownership(self):
        self.assertEqual(self.repo.membership(self.game_id, OWNER, "Организатор", False, self.now)[0], "left")
        self.assertEqual(self.repo.get(self.game_id).available, 2)
        self.assertEqual(self.repo.get(self.game_id).owner_id, OWNER)
        self.assertEqual(self.repo.membership(self.game_id, OWNER, "Организатор", True, self.now)[0], "joined")
        self.assertEqual(self.repo.get(self.game_id).joined, 1)
        self.assertEqual(self.repo.pending_participants(self.game_id, OWNER), [])

    def test_named_roster_and_pending_notices_survive_reinitialization(self):
        item = self.request()
        reopened = SQLiteRepository(self.repo.path)
        reopened.initialize()
        self.assertEqual(reopened.get(self.game_id).assembled, 0)
        self.assertEqual(reopened.get(self.game_id).joined, 1)
        self.assertEqual(reopened.participation(item.id), item)
        self.assertEqual(reopened.pending_player_notices(self.now)[0].recipient_id, OWNER)


class ParticipationFlowTests(BotFlowCase):
    async def make_game(self, *, invitees=(), owner_participates=True):
        self.repo.enable(-100, 0)
        await self.booking(invitees=invitees, owner_participates=owner_participates, capacity=4)
        game, = self.repo.upcoming(int(time.time()))
        return game

    async def test_creation_invites_named_players_and_only_acceptance_counts(self):
        game = await self.make_game(invitees=[{"user_id": 99, "first_name": "Аня"},
                                            {"user_id": 100, "first_name": "Борис"}])
        self.assertEqual((game.assembled, game.joined, game.available), (0, 1, 3))
        self.assertEqual(self.repo.details(game.id, OWNER)[1], [(OWNER, "User")])
        worker = TelegramDelivery(self.bot, self.repo, "TestBot", TZ)
        await worker.iteration()
        self.assertIn("приглашает", self.sent(99)[-1][0].text)
        await self.click("Принять приглашение", uid=99)
        self.assertEqual(self.repo.get(game.id).joined, 2)
        await self.click("Отклонить приглашение", uid=100)
        self.assertEqual(self.repo.get(game.id).joined, 2)
        await worker.iteration()
        self.assertTrue(any("Аня принял" in method.text for method, _ in self.sent()))
        self.assertTrue(any("Борис отклонил" in method.text for method, _ in self.sent()))
        self.assertEqual(self.repo.my_games(99, "participant")[0].id, game.id)
        self.assertEqual(self.repo.my_games(100, "participant"), [])

    async def test_owner_can_create_game_without_being_a_player(self):
        game = await self.make_game(owner_participates=False)
        self.assertEqual(game.available, 4)
        self.assertEqual(self.repo.details(game.id, OWNER)[1], [])
        await self.feed(callback=f"view:{game.id}")
        await self.click("Я участвую")
        self.assertEqual(self.repo.get(game.id).joined, 1)
        await self.click("Отказаться от места")
        self.assertEqual(self.repo.get(game.id).joined, 0)
        self.assertEqual(self.repo.my_games(OWNER, "organizer")[0].id, game.id)

    async def test_request_is_sent_to_owner_and_player_gets_decision_in_private(self):
        game = await self.make_game()
        await self.feed(callback=f"view:{game.id}", uid=99)
        await self.click("Подать заявку", uid=99)
        self.assertEqual(self.repo.get(game.id).joined, 1)
        self.assertIn("ждёт подтверждения", self.sent(99)[-1][0].text)
        worker = TelegramDelivery(self.bot, self.repo, "TestBot", TZ)
        await worker.iteration()
        await self.click("Подтвердить")
        self.assertEqual(self.repo.get(game.id).joined, 2)
        await worker.iteration()
        self.assertIn("подтвердил твоё участие", self.sent(99)[-1][0].text)
        await self.feed(callback="mine:pending:0", uid=99)
        self.assertIn("пусто", self.sent(99)[-1][0].text)

    async def test_personal_link_is_only_usable_by_selected_user(self):
        game = await self.make_game(invitees=[{"user_id": 99, "first_name": "Аня"}])
        item, = self.repo.pending_participants(game.id, 99)
        await self.feed(f"/start i_{item.id}", uid=100)
        self.assertIn("другому участнику", self.sent(100)[-1][0].text)
        await self.feed(callback=f"player:accept:{item.id}", uid=100)
        self.assertEqual(self.repo.get(game.id).joined, 1)
        await self.feed(f"/start i_{item.id}", uid=99)
        await self.click("Принять приглашение", uid=99)
        self.assertEqual(self.repo.get(game.id).joined, 2)

    async def test_unreachable_user_gives_owner_shareable_personal_link(self):
        game = await self.make_game(invitees=[{"user_id": 99, "first_name": "Аня"}])
        original = self.transport.make_request

        async def blocked(bot, method, timeout=None):
            if isinstance(method, SendMessage) and method.chat_id == 99:
                raise TelegramForbiddenError(method=method, message="Forbidden: bot can't initiate conversation with a user")
            return await original(bot, method, timeout)

        self.transport.make_request = blocked
        worker = TelegramDelivery(self.bot, self.repo, "TestBot", TZ)
        await worker.iteration()
        await worker.iteration()
        item, = self.repo.pending_participants(game.id, 99)
        fallback = self.sent()[-1][0]
        self.assertIn(f"https://t.me/TestBot?start=i_{item.id}", fallback.text)
        self.assertIn("t.me/share/url", fallback.reply_markup.inline_keyboard[0][0].url)
        self.assertEqual(self.repo.get(game.id).joined, 1)
        count = len(self.sent())
        await worker.iteration()
        self.assertEqual(len(self.sent()), count)

    async def test_draft_selection_rejects_stale_and_excessive_choices(self):
        await self.feed(callback="new")
        await self.feed(callback="courts:1")
        await self.feed(callback="capacity:2")
        await self.feed(callback="owner_play:yes")
        data = await self.state().get_data()
        player = {"user_id": 99, "first_name": "Аня"}
        await self.feed(users_shared={"request_id": data["player_request_id"] + 1, "users": [player]})
        self.assertEqual((await self.state().get_data())["invitees"], [])
        await self.feed(users_shared={"request_id": data["player_request_id"], "users": [player, {"user_id": 100}]})
        self.assertEqual((await self.state().get_data())["invitees"], [])
        await self.feed(users_shared={"request_id": data["player_request_id"], "users": [player, player, {"user_id": OWNER}]})
        self.assertEqual((await self.state().get_data())["invitees"], [{"user_id": 99, "name": "Аня"}])
        await self.feed("Очистить список приглашений")
        self.assertEqual((await self.state().get_data())["invitees"], [])
        await self.feed("Отменить черновик")
        self.assertIsNone(await self.state().get_state())
        self.assertEqual(self.repo.pending_player_notices(int(time.time())), [])

    async def test_owner_can_add_invites_after_creation_and_pending_list_survives_restart(self):
        game = await self.make_game()
        await self.feed(callback=f"view:{game.id}")
        await self.click("Пригласить участников")
        data = await self.state().get_data()
        await self.feed(users_shared={"request_id": data["player_request_id"], "users": [{"user_id": 99, "first_name": "Аня"}]})
        await self.feed("Готово")
        self.assertIsNone(await self.state().get_state())
        await self.feed(callback="mine:pending:0", uid=99)
        self.assertEqual(self.sent(99)[-1][0].reply_markup.inline_keyboard[0][0].callback_data, f"view:{game.id}")
        self.assertEqual(SQLiteRepository(self.repo.path).my_games(99, "pending")[0].id, game.id)

    async def test_owner_reviews_pending_requests_in_pages_and_others_cannot_access_them(self):
        game = await self.make_game()
        for uid in range(100, 110):
            self.repo.membership(game.id, uid, f"Игрок {uid}", True, int(time.time()))
        await self.feed(callback=f"roster:{game.id}:0")
        rows = self.sent()[-1][0].reply_markup.inline_keyboard
        first = {button.callback_data for row in rows for button in row if button.callback_data.startswith("application:")}
        self.assertEqual(len(first), 8)
        await self.click("Далее →")
        rows = self.sent()[-1][0].reply_markup.inline_keyboard
        second = {button.callback_data for row in rows for button in row if button.callback_data.startswith("application:")}
        self.assertEqual(len(second), 2)
        self.assertFalse(first & second)
        selected = next(iter(second))
        await self.feed(callback=selected, uid=99)
        self.assertEqual(self.sent(99), [])
        await self.feed(callback=selected)
        await self.click("Подтвердить")
        self.assertEqual(self.repo.get(game.id).joined, 2)

    async def test_invalid_callback_ids_and_shared_player_ids_do_not_break_the_flow(self):
        await self.feed(callback="player:accept:9999999999999999999", uid=99)
        await self.feed(callback="application:9999999999999999999", uid=99)
        await self.feed("/start i_9999999999999999999", uid=99)
        await self.feed(callback="new")
        await self.feed(callback="courts:1")
        await self.feed(callback="capacity:4")
        await self.feed(callback="owner_play:yes")
        data = await self.state().get_data()
        for users in ([], [{"user_id": -1}], [{"user_id": 2**53}]):
            await self.feed(users_shared={"request_id": data["player_request_id"], "users": users})
            self.assertEqual((await self.state().get_data())["invitees"], [])

    async def test_withdrawn_request_and_cancelled_invitation_are_not_delivered(self):
        game = await self.make_game()
        self.repo.membership(game.id, 99, "Игрок", True, int(time.time()))
        self.repo.membership(game.id, 99, "Игрок", False, int(time.time()))
        worker = TelegramDelivery(self.bot, self.repo, "TestBot", TZ)
        await worker.iteration()
        self.assertFalse(any("Новая заявка" in method.text for method, _ in self.sent()))
        self.repo.invite(game.id, OWNER, [Player(user_id=100, name="Игрок")], int(time.time()))
        self.repo.cancel(game.id, OWNER, int(time.time()))
        await worker.iteration()
        self.assertEqual(self.sent(100), [])

    async def test_later_acceptance_suppresses_a_queued_rejection_of_previous_request(self):
        game = await self.make_game()
        now = int(time.time())
        self.repo.membership(game.id, 99, "Игрок", True, now)
        first, = self.repo.pending_participants(game.id, 99)
        self.repo.decide_participation(first.id, OWNER, False, now)
        self.repo.membership(game.id, 99, "Игрок", True, now)
        second, = self.repo.pending_participants(game.id, 99)
        self.repo.decide_participation(second.id, OWNER, True, now)
        await TelegramDelivery(self.bot, self.repo, "TestBot", TZ).notify_players(now)
        self.assertEqual(len(self.sent(99)), 1)
        self.assertIn("подтвердил", self.sent(99)[-1][0].text)

    async def test_temporary_error_and_flood_wait_preserve_notice_for_retry(self):
        game = await self.make_game(invitees=[{"user_id": 99, "first_name": "Аня"}])
        original = self.transport.make_request
        error_type = "network"

        async def fails(bot, method, timeout=None):
            if isinstance(method, SendMessage) and method.chat_id == 99:
                if error_type == "network":
                    raise TelegramNetworkError(method=method, message="Temporary")
                raise TelegramRetryAfter(method=method, message="Flood wait", retry_after=30)
            return await original(bot, method, timeout)

        self.transport.make_request = fails
        worker = TelegramDelivery(self.bot, self.repo, "TestBot", TZ)
        now = int(time.time())
        await worker.notify_players(now)
        self.assertEqual(self.repo.pending_player_notices(now), [])
        self.assertEqual(len(self.repo.pending_player_notices(now + 10)), 1)
        error_type = "flood"
        with patch("pickup_bot.delivery.time.time", return_value=now + 10):
            await worker.notify_players(now + 10)
        self.assertEqual(worker.pause_until, now + 41)
        self.assertEqual(self.repo.pending_player_notices(now + 40), [])
        self.transport.make_request = original
        await worker.notify_players(now + 41)
        self.assertEqual(len(self.sent(99)), 1)
        self.assertEqual(self.repo.pending_participants(game.id, 99)[0].status, "pending")
