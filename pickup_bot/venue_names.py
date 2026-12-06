import asyncio
from dataclasses import replace
from typing import Protocol
from urllib.parse import urljoin

from aiohttp import ClientError, ClientSession

from .domain import Game
from .repository import SQLiteRepository
from .venues import normalize_maps_url, place_name_from_maps_url


class VenueNameResolver(Protocol):
    async def resolve(self, url: str) -> str | None: ...


class GoogleMapsNameResolver:
    """Read a place name from a Maps URL, expanding short links when necessary."""

    def __init__(self, session: ClientSession):
        self.session = session

    async def resolve(self, url: str) -> str | None:
        try:
            async with asyncio.timeout(6):
                for _ in range(6):
                    # Validate every redirect before requesting it. Do not fetch arbitrary hosts.
                    url = normalize_maps_url(url)
                    name = place_name_from_maps_url(url)
                    if name:
                        return name
                    async with self.session.get(url, allow_redirects=False) as response:
                        if response.status not in {301, 302, 303, 307, 308}:
                            return None
                        location = response.headers.get("Location")
                        if not location:
                            return None
                        url = urljoin(url, location)
        except (ClientError, TimeoutError, ValueError):
            return None
        return None


async def ensure_venue_name(url: str, repo: SQLiteRepository, resolver: VenueNameResolver | None) -> str | None:
    existing = await asyncio.to_thread(repo.venue_name, url)
    if existing:
        return existing
    if resolver is None:
        return None
    name = await resolver.resolve(url)
    if name is None:
        return None
    return await asyncio.to_thread(repo.save_venue_name, url, name)


async def enrich_game_venues(games: list[Game], repo: SQLiteRepository,
                             resolver: VenueNameResolver | None) -> list[Game]:
    urls: dict[str, str] = {}
    for game in games:
        if game.venue_name or not game.venue.lower().startswith("https://"):
            continue
        try:
            url = normalize_maps_url(game.venue)
        except ValueError:
            # Older games may contain a free-text location or a name followed by a URL.
            continue
        urls[game.venue] = url
    unique_urls = list(dict.fromkeys(urls.values()))
    names = await asyncio.gather(*(ensure_venue_name(url, repo, resolver) for url in unique_urls))
    resolved = dict(zip(unique_urls, names))
    enriched: list[Game] = []
    for game in games:
        if game.venue in urls:
            game = replace(game, venue_name=resolved[urls[game.venue]])
        enriched.append(game)
    return enriched
