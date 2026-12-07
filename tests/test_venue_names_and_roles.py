import time
import unittest
from dataclasses import dataclass, field
from datetime import datetime

from aiohttp import ClientConnectionError

from pickup_bot.__main__ import make_dispatcher
from pickup_bot.creation import Draft
from pickup_bot.repository import SQLiteRepository
from pickup_bot.venue_names import GoogleMapsNameResolver
from pickup_bot.venues import place_name_from_maps_url
from test_features import BotFlowCase, OWNER, TZ, URL

SHORT_URL = "https://maps.app.goo.gl/ExampleCourt"
FULL_URL = "https://www.google.com/maps/place/Pickleball+Signal+132/@12.226,109.179,2241m/"


@dataclass
class HTTPResponse:
    status: int = 302
    headers: dict[str, str] = field(default_factory=dict)
    error: Exception | None = None

    async def __aenter__(self):
        if self.error:
            raise self.error
        return self

    async def __aexit__(self, *args):
        pass


class HTTPSession:
    def __init__(self, responses: list[HTTPResponse]):
        self.responses = iter(responses)
        self.requests = []

    def get(self, url: str, *, allow_redirects: bool):
        self.requests.append((url, allow_redirects))
        return next(self.responses)


class MapsResolverTests(unittest.IsolatedAsyncioTestCase):
    async def test_short_link_expands_once_and_uses_place_path_name(self):
        session = HTTPSession([HTTPResponse(headers={"Location": FULL_URL})])
        name = await GoogleMapsNameResolver(session).resolve(SHORT_URL)
        self.assertEqual(name, "Pickleball Signal 132")
        self.assertEqual(session.requests, [(SHORT_URL, False)])

    async def test_full_place_link_needs_no_network_request(self):
        session = HTTPSession([])
        self.assertEqual(await GoogleMapsNameResolver(session).resolve(FULL_URL), "Pickleball Signal 132")
        self.assertEqual(session.requests, [])

    async def test_foreign_host_and_http_redirects_are_not_requested(self):
        for destination in ("https://evil.test/maps/place/Court/", "http://www.google.com/maps/place/Court/",
                            "https://www.google.com@localhost/maps/place/Court/", "https://127.0.0.1/maps/place/Court/"):
            with self.subTest(destination=destination):
                session = HTTPSession([HTTPResponse(headers={"Location": destination})])
                self.assertIsNone(await GoogleMapsNameResolver(session).resolve(SHORT_URL))
                self.assertEqual(len(session.requests), 1)

    async def test_redirect_loop_is_bounded(self):
        session = HTTPSession([HTTPResponse(headers={"Location": SHORT_URL}) for _ in range(6)])
        self.assertIsNone(await GoogleMapsNameResolver(session).resolve(SHORT_URL))
        self.assertEqual(len(session.requests), 6)

    async def test_http_errors_missing_names_and_network_errors_return_no_name(self):
        for response in (HTTPResponse(status=403), HTTPResponse(status=200), HTTPResponse(headers={}),
                         HTTPResponse(error=ClientConnectionError("unavailable")), HTTPResponse(error=TimeoutError())):
            with self.subTest(response=response):
                session = HTTPSession([response])
                self.assertIsNone(await GoogleMapsNameResolver(session).resolve(SHORT_URL))

    async def test_encoded_names_are_decoded_and_generic_short_paths_are_not_names(self):
        self.assertEqual(place_name_from_maps_url("https://www.google.com/maps/place/Signal%20132/"), "Signal 132")
        self.assertIsNone(place_name_from_maps_url("https://maps.app.goo.gl/maps/place/Unverified/"))
        self.assertIsNone(place_name_from_maps_url("https://www.google.com/maps/place/%00Court/"))
        self.assertIsNone(place_name_from_maps_url("https://www.google.com/maps/place/%FFCourt/"))
        self.assertIsNone(place_name_from_maps_url("https://www.google.com/maps/place/@12.2,109.1/"))


class NamedResolver:
    def __init__(self, names: dict[str, str | None]):
        self.names = names
        self.calls = []

    async def resolve(self, url: str) -> str | None:
        self.calls.append(url)
        return self.names.get(url)


class RoleAndNameTests(BotFlowCase):
    def create_game(self, game_id: str, owner: int, venue: str = SHORT_URL):
        now = int(time.time())
        self.repo.enable(-100, 0)
        self.repo.create(game_id=game_id, owner_id=owner, assembled=1, capacity=4,
                         level="3.0", venue=venue, starts_at=now + 3600, now=now)

    def game_buttons(self, uid=OWNER):
        rows = self.sent(uid)[-1][0].reply_markup.inline_keyboard
        return [button for row in rows for button in row if button.callback_data.startswith("view:")]

    async def test_organized_and_joined_lists_do_not_mix_and_use_court_name(self):
        self.create_game("a" * 16, OWNER)
        self.create_game("b" * 16, 99)
        self.create_game("c" * 16, 77)
        self.repo.membership("b" * 16, OWNER, "User", True, int(time.time()))
        self.approve_request("b" * 16, OWNER)
        resolver = NamedResolver({SHORT_URL: "Pickleball Signal 132"})
        self.dp = make_dispatcher(self.repo, TZ, venue_resolver=resolver)
        await self.feed(callback="mine:organizer:0")
        buttons = self.game_buttons()
        self.assertEqual([button.callback_data for button in buttons], ["view:" + "a" * 16])
        self.assertIn("Pickleball Signal 132", buttons[0].text)
        starts_at = self.repo.get("a" * 16).starts_at
        self.assertIn(datetime.fromtimestamp(starts_at, TZ).strftime("%d.%m %H:%M"), buttons[0].text)
        self.assertNotIn("https://", buttons[0].text)
        await self.feed(callback="mine:participant:0")
        self.assertEqual([button.callback_data for button in self.game_buttons()], ["view:" + "b" * 16])
        self.assertIn("участник", self.sent()[-1][0].text)
        self.assertEqual(resolver.calls, [SHORT_URL])
        await self.feed(callback="view:" + "a" * 16)
        self.assertIn("Ты организатор", self.sent()[-1][0].text)
        await self.feed(callback="view:" + "b" * 16)
        self.assertIn("Ты участник", self.sent()[-1][0].text)

    async def test_legacy_mine_button_offers_explicit_role_choice(self):
        await self.feed(callback="mine")
        rows = self.sent()[-1][0].reply_markup.inline_keyboard
        choices = {button.callback_data for row in rows for button in row}
        self.assertIn("mine:organizer:0", choices)
        self.assertIn("mine:participant:0", choices)

    async def test_name_cache_survives_restart_without_auto_approving_venue(self):
        self.create_game("a" * 16, OWNER)
        self.repo.submit_venue(SHORT_URL, OWNER)
        resolver = NamedResolver({SHORT_URL: "Pickleball Signal 132"})
        self.dp = make_dispatcher(self.repo, TZ, venue_resolver=resolver)
        await self.feed(callback="mine:organizer:0")
        self.assertEqual(self.repo.approved_venues(), [])
        reopened = SQLiteRepository(self.repo.path)
        reopened.initialize()
        self.dp = make_dispatcher(reopened, TZ)
        await self.feed(callback="mine:organizer:0")
        self.assertIn("Pickleball Signal 132", self.game_buttons()[0].text)
        self.assertEqual(reopened.venue_name(SHORT_URL), "Pickleball Signal 132")

    async def test_public_list_resolves_same_court_once_for_several_games(self):
        self.create_game("a" * 16, OWNER)
        self.create_game("b" * 16, 99)
        resolver = NamedResolver({SHORT_URL: "Pickleball Signal 132"})
        self.dp = make_dispatcher(self.repo, TZ, venue_resolver=resolver)
        await self.feed(callback="events:0")
        self.assertEqual(len(self.game_buttons()), 2)
        self.assertTrue(all("Pickleball Signal 132" in button.text for button in self.game_buttons()))
        self.assertEqual(resolver.calls, [SHORT_URL])

    async def test_failed_lookup_asks_for_name_and_preserves_manual_value(self):
        self.dp = make_dispatcher(self.repo, TZ, venue_resolver=NamedResolver({}))
        await self.counts()
        await self.click("2.6–3.0")
        await self.click("Новая площадка — ссылка Google Maps")
        await self.feed(URL)
        self.assertEqual(await self.state().get_state(), Draft.venue_name.state)
        await self.feed(URL)
        self.assertEqual(await self.state().get_state(), Draft.venue_name.state)
        await self.feed("HTTPS://maps.app.goo.gl/ExampleCourt")
        self.assertEqual(await self.state().get_state(), Draft.venue_name.state)
        await self.feed("Корт у моря")
        self.assertEqual(await self.state().get_state(), Draft.day.state)
        self.assertEqual(self.repo.venue_name(URL), "Корт у моря")
        self.assertEqual((await self.state().get_data())["venue"], "Корт у моря\n" + URL)
        self.assertEqual(self.repo.approved_venues(), [])

    async def test_manual_approval_takes_priority_over_automatically_resolved_name(self):
        self.create_game("a" * 16, OWNER)
        venue = self.repo.submit_venue(SHORT_URL, OWNER)
        self.repo.save_venue_name(SHORT_URL, "Название из ссылки")
        self.repo.approve_venue(venue.id, "Проверенное название")
        await self.feed(callback="mine:organizer:0")
        self.assertIn("Проверенное название", self.game_buttons()[0].text)
        self.assertEqual(self.repo.venue_name(SHORT_URL), "Проверенное название")

    async def test_approval_updates_title_for_a_game_with_an_embedded_old_name(self):
        self.create_game("a" * 16, OWNER, "Старое название\n" + SHORT_URL)
        venue = self.repo.submit_venue(SHORT_URL, OWNER)
        self.repo.save_venue_name(SHORT_URL, "Старое название")
        self.repo.approve_venue(venue.id, "Проверенное название")
        await self.feed(callback="mine:organizer:0")
        self.assertIn("Проверенное название", self.game_buttons()[0].text)
        await self.feed(callback="view:" + "a" * 16)
        self.assertIn("Проверенное название", self.sent()[-1][0].text)
        self.assertNotIn("Старое название", self.sent()[-1][0].text)

    async def test_role_pagination_keeps_filter_and_refusal_removes_participation(self):
        now = int(time.time())
        for index in range(10):
            self.create_game(f"{index:016x}", 100 + index, "Известный корт")
            self.repo.membership(f"{index:016x}", OWNER, "User", True, now)
            self.approve_request(f"{index:016x}", OWNER)
        self.create_game("f" * 16, OWNER, "Свой корт")
        await self.feed(callback="mine:participant:0")
        first = {button.callback_data for button in self.game_buttons()}
        self.assertEqual(len(first), 8)
        await self.click("Далее →")
        second = {button.callback_data for button in self.game_buttons()}
        self.assertEqual(len(second), 2)
        self.assertFalse(first & second)
        self.assertNotIn("view:" + "f" * 16, first | second)
        game_id = next(iter(second)).split(":")[1]
        await self.feed(callback=f"leave:{game_id}")
        self.assertNotIn(game_id, {game.id for game in self.repo.my_games(OWNER, "participant", limit=100)})

    async def test_unresolved_existing_link_does_not_become_button_caption(self):
        self.create_game("a" * 16, OWNER)
        self.dp = make_dispatcher(self.repo, TZ)
        await self.feed(callback="mine:organizer:0")
        self.assertNotIn("https://", self.game_buttons()[0].text)
        self.assertIn("не определено", self.game_buttons()[0].text)
