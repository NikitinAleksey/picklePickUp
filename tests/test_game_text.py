import time
from contextlib import closing

from pickup_bot.creation import Draft
from pickup_bot.delivery import TelegramDelivery
from pickup_bot.domain import DEFAULT_GAME_TITLE, Game, announcement
from pickup_bot.game_edits import GameTextEdit
from pickup_bot.repository import SQLiteRepository
from test_features import ADMIN, OWNER, TZ, BotFlowCase


class GameTextTests(BotFlowCase):
    async def test_default_title_needs_no_extra_steps_and_comment_is_optional(self):
        self.repo.enable(-100, 0)
        await self.booking(publish=False)
        self.assertEqual(await self.state().get_state(), Draft.confirm.state)
        self.assertTrue(self.sent()[-1][0].text.startswith("🏓 Добор игроков\n"))
        await self.click("Опубликовать")
        game, = self.repo.upcoming(int(time.time()))
        self.assertEqual(game.title, DEFAULT_GAME_TITLE)
        self.assertIsNone(game.comment)

    async def test_custom_title_and_comment_are_saved_previewed_and_published_everywhere(self):
        self.repo.enable(-100, 73)
        self.repo.enable(-200, 0)
        await self.booking(publish=False)
        old_id = (await self.state().get_data())["game_id"]
        await self.click("✏️ Изменить название")
        await self.feed("  Вечерний   микст  ")
        await self.feed(callback=f"pub:{old_id}")
        self.assertEqual(self.repo.upcoming(int(time.time())), [])
        await self.click("💬 Добавить комментарий")
        await self.feed("Берите мячи\nОплата на месте")
        self.assertIn("🏓 Вечерний микст", self.sent()[-1][0].text)
        self.assertIn("Берите мячи\nОплата на месте", self.sent()[-1][0].text)
        await self.click("Опубликовать")
        game, = self.repo.upcoming(int(time.time()))
        self.assertEqual(game.title, "Вечерний микст")
        self.assertEqual(game.comment, "Берите мячи\nОплата на месте")
        reopened = SQLiteRepository(self.repo.path)
        reopened.initialize()
        self.assertEqual(reopened.get(game.id).comment, game.comment)
        await TelegramDelivery(self.bot, self.repo, "TestBot", TZ).iteration()
        for chat_id in (-100, -200):
            self.assertIn("Вечерний микст", self.sent(chat_id)[-1][0].text)
            self.assertIn("Берите мячи", self.sent(chat_id)[-1][0].text)
        await self.feed(callback="mine:organizer:0")
        self.assertIn("Вечерний микст", self.sent()[-1][0].reply_markup.inline_keyboard[0][0].text)

    async def test_draft_can_restore_default_and_remove_comment(self):
        await self.booking(publish=False)
        await self.click("✏️ Изменить название")
        await self.feed("Турнир")
        await self.click("💬 Добавить комментарий")
        await self.feed("Принесите воду")
        await self.click("✏️ Изменить название")
        await self.click(DEFAULT_GAME_TITLE)
        await self.click("💬 Изменить комментарий")
        await self.click("Без комментария")
        preview = self.sent()[-1][0].text
        self.assertTrue(preview.startswith("🏓 Добор игроков\n"))
        self.assertNotIn("Комментарий:", preview)

    async def test_invalid_title_and_comment_keep_the_editing_step(self):
        await self.booking(publish=False)
        await self.click("✏️ Изменить название")
        for value in ("   ", "x" * 81):
            await self.feed(value)
            self.assertEqual(await self.state().get_state(), Draft.title.state)
        await self.feed("Игра")
        await self.click("💬 Добавить комментарий")
        await self.feed("x" * 501)
        self.assertEqual(await self.state().get_state(), Draft.comment.state)
        await self.feed(callback="draft:back")
        self.assertEqual(await self.state().get_state(), Draft.confirm.state)

    async def test_owner_edit_updates_all_copies_without_changing_the_roster_or_price(self):
        self.repo.enable(-100, 73)
        self.repo.enable(-200, 0)
        await self.booking()
        game, = self.repo.upcoming(int(time.time()))
        worker = TelegramDelivery(self.bot, self.repo, "TestBot", TZ)
        await worker.iteration()
        self.repo.membership(game.id, 99, "Player", True, int(time.time()))
        self.approve_request(game.id, 99)
        await self.feed(callback=f"edit_title:{game.id}")
        await self.feed("Новая игра")
        await self.feed(callback=f"edit_comment:{game.id}")
        await self.feed("Начинаем без опозданий")
        changed = self.repo.get(game.id)
        self.assertEqual((changed.title, changed.comment), ("Новая игра", "Начинаем без опозданий"))
        self.assertEqual((changed.capacity, changed.assembled, changed.joined), (14, 0, 2))
        self.assertEqual(changed.estimated_price, game.estimated_price)
        await worker.iteration()
        edits = [call for call in self.transport.calls if call.__api_method__ == "editMessageText"]
        self.assertEqual({call.chat_id for call in edits}, {-100, -200})
        self.assertTrue(all("Новая игра" in call.text and "без опозданий" in call.text for call in edits))

    async def test_other_users_and_closed_games_cannot_be_edited(self):
        self.repo.enable(-100, 0)
        await self.booking()
        game, = self.repo.upcoming(int(time.time()))
        await self.feed(callback=f"edit_title:{game.id}", uid=99)
        self.assertIsNone(await self.state(99).get_state())
        self.assertEqual(self.repo.update_game_text(game.id, 99, "title", "Чужое имя", int(time.time())), "forbidden")
        await self.feed(callback=f"edit_comment:{game.id}")
        self.repo.cancel(game.id, OWNER, int(time.time()))
        await self.feed("Комментарий после отмены")
        self.assertIsNone(await self.state().get_state())
        self.assertIsNone(self.repo.get(game.id).comment)
        self.assertEqual(self.repo.get(game.id).title, DEFAULT_GAME_TITLE)

    async def test_unchanged_values_do_not_create_a_new_revision(self):
        self.repo.enable(-100, 0)
        await self.booking()
        game, = self.repo.upcoming(int(time.time()))
        self.assertEqual(self.repo.update_game_text(game.id, OWNER, "title", DEFAULT_GAME_TITLE, int(time.time())), "unchanged")
        self.assertEqual(self.repo.update_game_text(game.id, OWNER, "comment", None, int(time.time())), "unchanged")
        self.assertEqual(self.repo.get(game.id).revision, game.revision)

    async def test_old_games_without_text_metadata_get_default_title(self):
        self.repo.enable(-100, 0)
        await self.booking()
        game, = self.repo.upcoming(int(time.time()))
        with closing(self.repo._open()) as connection:
            connection.execute("DELETE FROM game_descriptions WHERE game_id=?", (game.id,))
        reopened = SQLiteRepository(self.repo.path)
        reopened.initialize()
        legacy = reopened.get(game.id)
        self.assertEqual(legacy.title, DEFAULT_GAME_TITLE)
        self.assertIsNone(legacy.comment)
        self.assertEqual(reopened.update_game_text(game.id, OWNER, "comment", "Для всех уровней", int(time.time())), "updated")
        self.assertEqual(reopened.get(game.id).title, DEFAULT_GAME_TITLE)
        self.assertEqual(reopened.get(game.id).comment, "Для всех уровней")

    async def test_private_card_escapes_title_and_comment(self):
        self.repo.enable(-100, 0)
        await self.booking()
        game, = self.repo.upcoming(int(time.time()))
        self.repo.update_game_text(game.id, OWNER, "title", "<Микст & турнир>", int(time.time()))
        self.repo.update_game_text(game.id, OWNER, "comment", "<b>Берите воду</b>", int(time.time()))
        await self.feed(callback=f"view:{game.id}", uid=99)
        text = self.sent(99)[-1][0].text
        self.assertIn("&lt;Микст &amp; турнир&gt;", text)
        self.assertIn("&lt;b&gt;Берите воду&lt;/b&gt;", text)

    async def test_moderation_reply_does_not_replace_a_game_title(self):
        self.repo.enable(-100, 0)
        now = int(time.time())
        self.repo.create(game_id="a" * 16, owner_id=ADMIN, assembled=1, capacity=4, level="3.0",
                         venue="Известная площадка", starts_at=now + 3600, now=now)
        venue = self.repo.submit_venue("https://maps.app.goo.gl/TestCourt", OWNER)
        await self.feed(callback="edit_title:" + "a" * 16, uid=ADMIN)
        await self.feed(callback=f"venueadd:{venue.id}", uid=ADMIN)
        prompt = self.sent(ADMIN)[-1][1]
        await self.feed("Новый корт", uid=ADMIN, reply_to=prompt)
        self.assertEqual(await self.state(ADMIN).get_state(), GameTextEdit.title.state)
        self.assertEqual(self.repo.get("a" * 16).title, DEFAULT_GAME_TITLE)
        await self.feed("Турнир", uid=ADMIN)
        self.assertEqual(self.repo.get("a" * 16).title, "Турнир")

    async def test_long_supported_fields_fit_the_telegram_announcement(self):
        game = Game(id="a" * 16, owner_id=OWNER, assembled=1, capacity=24, level="x" * 80,
                    venue="https://www.google.com/maps/" + "a" * 2000, starts_at=1800000000,
                    status="active", revision=1, joined=0, courts=99, owner_name="x" * 120,
                    estimated_price="x" * 120, title="x" * 80, comment="x" * 500)
        self.assertLessEqual(len(announcement(game, TZ)), 4096)
