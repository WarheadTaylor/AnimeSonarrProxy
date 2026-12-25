"""Regression coverage for Sonarr and Radarr cache expiry and refetching."""

import asyncio
from functools import partial
from typing import Any, Callable, Dict, List

import httpx
import pytest

from app.config import settings
from app.services import expiring_cache as cache_module
from app.services import metadata as metadata_module
from app.services import sonarr as sonarr_module
from app.services.expiring_cache import FAILED_REFRESH_DELAY
from app.services.metadata import MetadataResolver
from app.services.radarr import RadarrClient
from app.services.sonarr import MISS_REFETCH_COOLDOWN, SonarrClient

TVDB_ID = 1000


class Clock:
    """Manually advanced replacement for time.monotonic."""

    def __init__(self):
        self.now = 5000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        """Move time forward."""
        self.now += seconds


class FakeManager:
    """Fake Sonarr and Radarr API that records each request it receives."""

    def __init__(self, clock: Clock):
        self.clock = clock
        self.series_id = 1
        self.episodes: Dict[int, List[int]] = {1: [1]}  # series ID -> S01 episodes
        self.series_exists = True
        self.movies: List[Dict[str, Any]] = []
        self.failure: Any = None  # Exception, or a response to send instead
        self.requests: List[str] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer one API request."""
        self.requests.append(request.url.path.rsplit("/", 1)[-1])
        self.clock.advance(0.01)
        # Yield so that concurrent lookups overlap with this request.
        for _ in range(5):
            await asyncio.sleep(0)
        if isinstance(self.failure, Exception):
            raise self.failure
        if self.failure is not None:
            return self.failure

        params = request.url.params
        if request.url.path == "/api/v3/series":
            series = {"id": self.series_id, "title": "Example Show", "tvdbId": TVDB_ID}
            return httpx.Response(200, json=[series] if self.series_exists else [])
        if request.url.path == "/api/v3/episode":
            series_id = int(params["seriesId"])
            return httpx.Response(
                200,
                json=[
                    {
                        "seriesId": series_id,
                        "seasonNumber": 1,
                        "episodeNumber": number,
                        "absoluteEpisodeNumber": number,
                    }
                    for number in self.episodes.get(series_id, [])
                ],
            )
        assert request.url.path == "/api/v3/movie"
        if "tmdbId" in params:
            tmdb_id = int(params["tmdbId"])
            return httpx.Response(
                200, json=[m for m in self.movies if m["tmdbId"] == tmdb_id]
            )
        # Radarr ignores imdbId and returns the whole library.
        return httpx.Response(200, json=self.movies)

    def take_requests(self) -> List[str]:
        """Return the requests since the last call."""
        taken, self.requests = self.requests, []
        return taken


async def wait_until(condition: Callable[[], bool]) -> None:
    """Let other tasks run until the condition holds, or fail."""
    for _ in range(1000):
        if condition():
            return
        await asyncio.sleep(0)
    pytest.fail("condition was never met")


@pytest.fixture
def clock(monkeypatch) -> Clock:
    """Control the time seen by the caches."""
    fake = Clock()
    monkeypatch.setattr(cache_module, "monotonic", fake)
    monkeypatch.setattr(sonarr_module, "monotonic", fake)
    monkeypatch.setattr(settings, "CACHE_TTL", 3600)
    return fake


@pytest.fixture
def manager(monkeypatch, clock) -> FakeManager:
    """Route all httpx clients to a fake Sonarr and Radarr."""
    fake = FakeManager(clock)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(fake)),
    )
    return fake


@pytest.fixture
def sonarr(manager) -> SonarrClient:
    """Return an empty configured Sonarr client."""
    client = SonarrClient()
    client.configure("http://sonarr.test", "key")
    return client


@pytest.fixture
def radarr(manager) -> RadarrClient:
    """Return an empty configured Radarr client."""
    client = RadarrClient()
    client.configure("http://radarr.test", "key")
    return client


FAILURES = [
    httpx.ConnectError("unreachable"),
    httpx.Response(503),
    httpx.Response(200, text="<html>login</html>"),
    httpx.Response(200, json={"message": "error"}),
]


@pytest.mark.asyncio
async def test_hit_uses_the_cache(sonarr, manager, clock):
    """A known episode should cost two requests once and none afterwards."""
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 1)
    assert manager.take_requests() == ["series", "episode"]

    clock.advance(3000)
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 1)
    assert manager.take_requests() == []


@pytest.mark.asyncio
async def test_resolver_finds_an_episode_added_after_the_first_search(
    sonarr, manager, clock, monkeypatch
):
    """An episode added to Sonarr later should resolve without a restart."""

    class EmptyAnimeDb:
        """Anime database without mappings."""

        def get_series(self, tvdb_id, season, episode):
            """Return no mapping."""
            return None

    monkeypatch.setattr(metadata_module, "anime_db", EmptyAnimeDb())
    monkeypatch.setattr(metadata_module, "sonarr_client", sonarr)
    resolver = MetadataResolver()
    assert await resolver.resolve_tv(TVDB_ID, 1, 1)
    manager.take_requests()

    clock.advance(10)
    manager.episodes[1].append(2)
    context = await resolver.resolve_tv(TVDB_ID, 1, 2)

    assert context is not None
    assert context.search_titles == ["Example Show"]
    assert manager.take_requests() == ["series", "episode"]


@pytest.mark.asyncio
async def test_missing_episode_refetches_once_per_cooldown(sonarr, manager, clock):
    """Repeated searches for an unknown episode should not reach Sonarr each time."""
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 1)
    manager.take_requests()
    clock.advance(10)

    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 9) is None
    assert manager.take_requests() == ["series", "episode"]

    clock.advance(MISS_REFETCH_COOLDOWN - 1)
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 9) is None
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 10) is None
    assert manager.take_requests() == []

    clock.advance(1)
    manager.episodes[1].append(9)
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 9)
    assert manager.take_requests() == ["series", "episode"]


@pytest.mark.asyncio
async def test_miss_does_not_refetch_a_list_fetched_by_the_same_lookup(
    sonarr, manager, clock
):
    """A first lookup that misses should fetch once and start the cooldown."""
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 9) is None
    assert manager.take_requests() == ["series", "episode"]

    clock.advance(5)
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 9) is None
    assert manager.take_requests() == []


@pytest.mark.asyncio
async def test_sonarr_entries_expire(sonarr, manager, clock):
    """Both Sonarr caches should be fetched again after CACHE_TTL."""
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 1)
    manager.take_requests()

    clock.advance(settings.CACHE_TTL)
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 1)
    assert manager.take_requests() == ["series", "episode"]


@pytest.mark.asyncio
async def test_readded_series_with_a_new_id_is_found(sonarr, manager, clock):
    """A miss should also replace a series ID that Sonarr no longer uses."""
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 1)
    clock.advance(10)
    manager.series_id = 2
    manager.episodes = {2: [1, 2]}

    episode = await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 2)

    assert episode is not None
    assert episode.series_id == 2


@pytest.mark.asyncio
async def test_removed_series_is_dropped_on_expiry(sonarr, manager, clock):
    """A successful empty answer is not a failure, so old data should go."""
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 1)
    clock.advance(settings.CACHE_TTL)
    manager.series_exists = False

    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 1) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_expired_sonarr_data_is_used_while_sonarr_fails(
    sonarr, manager, clock, failure
):
    """An outage should keep old data, limit retries, and recover afterwards."""
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 1)
    clock.advance(settings.CACHE_TTL)
    manager.take_requests()
    manager.failure = failure

    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 1)
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 1)
    # Neither a failed attempt nor a miss should try again straight away.
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 2) is None
    assert manager.take_requests() == ["series", "episode"]

    manager.failure = None
    manager.episodes[1].append(2)
    clock.advance(FAILED_REFRESH_DELAY)
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 2)


@pytest.mark.asyncio
async def test_failed_refetch_after_a_miss_keeps_the_list(sonarr, manager, clock):
    """A failed refetch should not lose the episodes that are already known."""
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 1)
    clock.advance(10)
    manager.failure = httpx.ConnectError("unreachable")

    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 2) is None
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_first_failure_is_not_cached(sonarr, manager, failure):
    """Without old data, a failure costs one request and the next lookup retries."""
    manager.failure = failure
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 1) is None
    assert manager.take_requests() == ["series"]
    assert await sonarr.get_episodes_by_series_id(1) == []

    manager.failure = None
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 1)


@pytest.mark.asyncio
async def test_concurrent_lookups_share_fetches(sonarr, manager, clock):
    """Cold, expired, and missing-episode lookups should each fetch once."""

    async def lookup_all(*numbers: int) -> List[bool]:
        results = await asyncio.gather(
            *(sonarr.get_episode_by_season_episode(TVDB_ID, 1, n) for n in numbers)
        )
        return [result is not None for result in results]

    assert await lookup_all(1, 1, 1, 1) == [True] * 4
    assert manager.take_requests() == ["series", "episode"]

    clock.advance(settings.CACHE_TTL)
    assert await lookup_all(1, 1, 1, 1) == [True] * 4
    assert manager.take_requests() == ["series", "episode"]

    clock.advance(10)
    manager.episodes[1] += [2, 3]
    assert await lookup_all(2, 3, 9, 2, 9) == [True, True, False, True, False]
    assert manager.take_requests() == ["series", "episode"]


@pytest.mark.asyncio
async def test_lookup_starting_during_a_refetch_sees_its_result(
    sonarr, manager, clock
):
    """A lookup that reads the old list mid-refetch should still find the episode."""
    assert await sonarr.get_episode_by_season_episode(TVDB_ID, 1, 1)
    clock.advance(10)
    manager.episodes[1].append(2)

    first = asyncio.create_task(sonarr.get_episode_by_season_episode(TVDB_ID, 1, 9))
    await wait_until(lambda: len(manager.requests) == 4)
    second = asyncio.create_task(sonarr.get_episode_by_season_episode(TVDB_ID, 1, 2))

    assert await first is None
    assert await second is not None


@pytest.mark.asyncio
async def test_cancelled_lookup_does_not_break_the_others(sonarr, manager):
    """Lookups sharing a fetch should survive one of them being cancelled."""
    lookups = [
        asyncio.create_task(sonarr.get_episode_by_season_episode(TVDB_ID, 1, 1))
        for _ in range(2)
    ]
    await wait_until(lambda: bool(manager.requests))
    lookups[0].cancel()

    assert await lookups[1] is not None
    assert manager.take_requests() == ["series", "episode"]


@pytest.mark.asyncio
async def test_radarr_movie_expires(radarr, manager, clock):
    """Movie data should be fetched again after CACHE_TTL."""
    manager.movies = [{"id": 1, "title": "Old", "tmdbId": 10, "imdbId": "tt10"}]
    assert (await radarr.get_movie_by_tmdb_id(10)).title == "Old"
    manager.movies[0]["title"] = "New"

    assert (await radarr.get_movie_by_tmdb_id(10)).title == "Old"
    assert manager.take_requests() == ["movie"]

    clock.advance(settings.CACHE_TTL)
    assert (await radarr.get_movie_by_tmdb_id(10)).title == "New"
    assert manager.take_requests() == ["movie"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", FAILURES)
async def test_expired_radarr_data_is_used_while_radarr_fails(
    radarr, manager, clock, failure
):
    """An outage should keep old movie data for both kinds of lookup."""
    manager.movies = [{"id": 1, "title": "Movie", "tmdbId": 10, "imdbId": "tt10"}]
    assert await radarr.get_movie_by_tmdb_id(10)
    clock.advance(settings.CACHE_TTL)
    manager.take_requests()
    manager.failure = failure

    assert (await radarr.get_movie_by_tmdb_id(10)).title == "Movie"
    assert (await radarr.get_movie_by_imdb_id("tt10")).title == "Movie"
    assert manager.take_requests() == ["movie"]


@pytest.mark.asyncio
async def test_expired_imdb_lookup_refreshes_by_tmdb_id(radarr, manager, clock):
    """Expiry should not swap a correct movie for the first one in the library."""
    manager.movies = [
        {"id": 1, "title": "Other", "tmdbId": 10, "imdbId": "tt10"},
        {"id": 2, "title": "Wanted", "tmdbId": 20, "imdbId": "tt20"},
    ]
    assert await radarr.get_movie_by_tmdb_id(20)
    clock.advance(settings.CACHE_TTL)

    assert (await radarr.get_movie_by_imdb_id("tt20")).title == "Wanted"


@pytest.mark.asyncio
async def test_imdb_lookup_recovers_when_the_known_movie_is_removed(
    radarr, manager, clock
):
    """An IMDb ID should not stay tied to a movie Radarr no longer has."""
    manager.movies = [{"id": 1, "title": "Movie", "tmdbId": 10, "imdbId": "tt10"}]
    assert await radarr.get_movie_by_imdb_id("tt10")
    manager.movies = [{"id": 2, "title": "Movie", "tmdbId": 11, "imdbId": "tt10"}]
    clock.advance(settings.CACHE_TTL)

    assert (await radarr.get_movie_by_imdb_id("tt10")).tmdb_id == 11
