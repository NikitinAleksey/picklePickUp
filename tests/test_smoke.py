import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from pickup_bot.__main__ import make_dispatcher
from pickup_bot.repository import SQLiteRepository


class BotSmokeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "data" / "pickup.sqlite3"
        self.repo = SQLiteRepository(self.database)
        self.repo.initialize()

    def test_dispatcher_registers_updates_without_token_or_network(self):
        dispatcher = make_dispatcher(self.repo, ZoneInfo("Asia/Ho_Chi_Minh"))

        self.assertEqual(
            set(dispatcher.resolve_used_update_types()),
            {"message", "callback_query", "my_chat_member"},
        )

    def test_last_slot_is_persisted_and_cannot_be_taken_twice(self):
        now = 1_800_000_000
        game_id = "a" * 16
        self.repo.enable(-100, 0)
        result = self.repo.create(
            game_id=game_id,
            owner_id=1,
            assembled=3,
            capacity=4,
            level="DUPR 2.5+",
            venue="Test court",
            starts_at=now + 3600,
            now=now,
        )
        self.assertEqual(result, ("created", 1))

        status, game = self.repo.membership(game_id, 2, "Player", True, now)
        self.assertEqual(status, "requested")
        self.assertEqual(game.available, 1)
        item, = self.repo.pending_participants(game_id, 2)
        self.assertEqual(self.repo.decide_participation(item.id, 1, True, now), "accepted")
        game = self.repo.get(game_id)
        self.assertEqual(game.available, 0)

        reopened = SQLiteRepository(self.database)
        self.assertEqual(reopened.get(game_id).joined, 1)
        status, game = reopened.membership(game_id, 3, "Other player", True, now)
        self.assertEqual(status, "full")
        self.assertEqual(game.joined, 1)
