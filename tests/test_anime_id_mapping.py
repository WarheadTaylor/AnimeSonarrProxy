"""Regression coverage for anime ID mappings and the searches that use them."""

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

import httpx
import pytest
import pytest_asyncio

from app.config import NewznabProviderSettings, settings
from app.models import EpisodeInfo, SearchResult
from app.services import anime_db as anime_db_module
from app.services import core as core_module
from app.services import metadata as metadata_module
from app.services import newznab_core as newznab_core_module
from app.services.anime_db import ID_MAPPINGS, TITLES, AnimeDatabase
from app.services.core import CoreSearchService
from app.services.metadata import MetadataResolver, MovieSearchContext, TvSearchContext
from app.services.newznab_core import NewznabCoreService
from app.services.radarr import MovieInfo

pytestmark = pytest.mark.asyncio

SHOW = 100
LONG_RUNNER = 200
OVA_SERIES = 300
SEQUEL_PUNCTUATION = 400


def mapping(anidb_id: int, kind: Optional[str], **fields: Any) -> Dict[str, Any]:
    """Create a Fribb entry. Use "tvdb" as (ID, season, offset)."""
    entry: Dict[str, Any] = {"anidb_id": anidb_id}
    if kind:
        entry["type"] = kind
    if "tvdb" in fields:
        tvdb_id, season, offset = fields.pop("tvdb")
        entry["tvdb_id"] = tvdb_id
        if season is not None:
            entry["season"] = {"tvdb": season}
        if offset:
            entry["episode_offset"] = {"tvdb": offset}
    return {**entry, **fields}


def title(
    anidb_id: int,
    name: str,
    *synonyms: str,
    episodes: int = 12,
    year: int = 2013,
    kind: str = "TV",
) -> Dict[str, Any]:
    """Create an anime-offline-database entry."""
    return {
        "sources": [f"https://anidb.net/anime/{anidb_id}"],
        "title": name,
        "type": kind,
        "episodes": episodes,
        "animeSeason": {"season": "SPRING", "year": year},
        "synonyms": list(synonyms),
        "tags": ["unused"],
    }


# Movies and an OVA come last, so an index that keeps one entry per ID fails.
MAPPINGS: List[Dict[str, Any]] = [
    mapping(
        1,
        "TV",
        tvdb=(SHOW, 1, 0),
        imdb_id=["tt0000100", ""],
        themoviedb_id={"tv": 900},
        **{"anime-planet_id": "attack-on-titan"},
    ),
    mapping(
        2,
        "TV",
        tvdb=(SHOW, 2, 0),
        **{"anime-planet_id": "attack-on-titan-season-2"},
    ),
    mapping(3, "TV", tvdb=(SHOW, 3, 0)),
    mapping(4, "TV", tvdb=(SHOW, 3, 12)),
    mapping(5, "SPECIAL", tvdb=(SHOW, 3, 24)),
    mapping(6, "OVA", tvdb=(SHOW, 0, 0)),
    mapping(7, "OVA", tvdb=(SHOW, 1, 0)),
    mapping(8, "MOVIE", tvdb=(SHOW, 0, 3), themoviedb_id={"movie": [901]}),
    mapping(9, "MOVIE", tvdb=(SHOW, 0, 3), imdb_id=["tt0000100"]),
    mapping(20, "TV", tvdb=(LONG_RUNNER, None, 0)),
    mapping(21, "MOVIE", tvdb=(LONG_RUNNER, 0, 0)),
    mapping(30, "OVA", tvdb=(OVA_SERIES, 1, 0)),
    mapping(40, "TV", tvdb=(SEQUEL_PUNCTUATION, 1, 0)),
    mapping(41, "TV", tvdb=(SEQUEL_PUNCTUATION, 2, 0)),
    mapping(
        50,
        "MOVIE",
        imdb_id=["tt0119698"],
        themoviedb_id={"movie": [128, 129]},
        **{"anime-planet_id": "princess-mononoke"},
    ),
    mapping(51, "OVA", themoviedb_id={"movie": [500]}),
    mapping(52, "OVA", themoviedb_id={"movie": [500]}),
    # No title entry exists for this ID.
    mapping(99, "TV", tvdb=(999, 1, 0)),
    mapping(98, None),
]
TITLE_ENTRIES: List[Dict[str, Any]] = [
    title(
        1,
        "Shingeki no Kyojin",
        "AoT",
        "Ataque a los Titanes",
        "Attack on Titan",
        "進撃の巨人 Season",
        episodes=25,
    ),
    title(2, "Shingeki no Kyojin Season 2", "Attack on Titan Season 2", year=2017),
    title(3, "Shingeki no Kyojin Season 3"),
    title(4, "Shingeki no Kyojin Season 3 Part 2"),
    title(5, "Shingeki no Kyojin: Kanketsu-hen", kind="SPECIAL", episodes=2),
    title(6, "Shingeki no Kyojin OVA", kind="OVA", episodes=3),
    title(7, "Shingeki no Kyojin Picture Drama", kind="OVA", episodes=1),
    title(8, "Shingeki no Kyojin Movie 1", kind="MOVIE", episodes=1),
    title(9, "Shingeki no Kyojin Movie 2", kind="MOVIE", episodes=1),
    title(20, "One Piece", episodes=1168, year=1999),
    title(21, "One Piece Movie", kind="MOVIE", episodes=1),
    title(30, "Hellsing Ultimate", kind="OVA", episodes=10),
    title(40, "Nisekoi"),
    title(41, "Nisekoi:"),
    title(50, "Mononoke Hime", "Princess Mononoke", kind="MOVIE", year=1997),
    title(51, "Conan OVA 6", kind="OVA"),
    title(52, "Conan OVA 11", kind="OVA"),
    title(77, "Unmapped Show"),
]


def titles_document(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Wrap title entries in the anime-offline-database layout."""
    return {"license": {"name": "ODbL"}, "repository": "fixture", "data": entries}


class FakeDownloads:
    """Serve configured download bodies and record requested URLs."""

    def __init__(self) -> None:
        self.bodies: Dict[str, bytes] = {
            settings.ANIME_ID_MAPPING_URL: json.dumps(MAPPINGS).encode(),
            settings.ANIME_DB_URL: json.dumps(titles_document(TITLE_ENTRIES)).encode(),
        }
        self.offline = False
        self.requests: List[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Return a configured body, a 404, or a connection error."""
        url = str(request.url)
        self.requests.append(url)
        if self.offline:
            raise httpx.ConnectError("offline", request=request)
        if url not in self.bodies:
            return httpx.Response(404)
        return httpx.Response(200, content=self.bodies[url])


@pytest.fixture
def downloads(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeDownloads:
    """Use an empty data directory and fake downloads."""
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    fake = FakeDownloads()
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        anime_db_module.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(fake.handle), **kwargs
        ),
    )
    return fake


@pytest_asyncio.fixture
async def database(downloads: FakeDownloads) -> AnimeDatabase:
    """Return a database loaded from the fixture downloads."""
    loaded = AnimeDatabase()
    await loaded.initialize()
    return loaded


class FakeSonarr:
    """Fake Sonarr client that knows at most one episode."""

    def __init__(self, series_title: str = "", absolute: Optional[int] = None) -> None:
        self.series_title = series_title
        self.absolute = absolute

    def is_configured(self) -> bool:
        """Return whether a series title was supplied."""
        return bool(self.series_title)

    async def get_episode_by_season_episode(
        self, tvdb_id: int, season: int, episode: int
    ) -> EpisodeInfo:
        """Return the configured series title and absolute number."""
        return EpisodeInfo(
            series_id=1,
            series_title=self.series_title,
            season_number=season,
            episode_number=episode,
            absolute_episode_number=self.absolute,
        )

    async def get_episode_numbers(self, tvdb_id: int) -> FrozenSet[Tuple[int, int]]:
        """Return no episode list."""
        return frozenset()


class FakeXem:
    """Fake TheXEM client returning one episode number."""

    def __init__(self, number: Optional[int] = None) -> None:
        self.number = number

    async def tvdb_to_anidb_episode(
        self, tvdb_id: int, season: int, episode: int
    ) -> Optional[int]:
        """Return the configured number."""
        return self.number


class FakeRadarr:
    """Fake Radarr client that knows at most one movie."""

    def __init__(self, movie: Optional[MovieInfo] = None) -> None:
        self.movie = movie

    def is_configured(self) -> bool:
        """Return whether a movie was supplied."""
        return self.movie is not None

    async def get_movie_by_tmdb_id(self, tmdb_id: int) -> Optional[MovieInfo]:
        """Return the configured movie."""
        return self.movie


@pytest.fixture
def resolver(
    monkeypatch: pytest.MonkeyPatch, database: AnimeDatabase
) -> MetadataResolver:
    """Return a resolver without Sonarr, Radarr, or TheXEM data."""
    monkeypatch.setattr(metadata_module, "anime_db", database)
    monkeypatch.setattr(metadata_module, "sonarr_client", FakeSonarr())
    monkeypatch.setattr(metadata_module, "radarr_client", FakeRadarr())
    monkeypatch.setattr(metadata_module, "thexem_client", FakeXem())
    return MetadataResolver()


async def test_season_selects_its_own_titles(database: AnimeDatabase) -> None:
    """Each season and cour should use its own entry, not the last one read."""
    first = database.get_series(SHOW, 1, 1)
    second = database.get_series(SHOW, 2, 1)
    third = database.get_series(SHOW, 3, 1)
    second_cour = database.get_series(SHOW, 3, 13)

    assert first.series_titles == ["Shingeki no Kyojin", "Attack on Titan"]
    assert first.entry_titles == []
    assert second.entry_titles == [
        "Shingeki no Kyojin Season 2",
        "Attack on Titan Season 2",
    ]
    assert second.season_aliases == ["Shingeki no Kyojin S2", "Attack on Titan S2"]
    assert third.entry_titles == ["Shingeki no Kyojin Season 3"]
    assert second_cour.entry_titles == ["Shingeki no Kyojin Season 3 Part 2"]
    assert second_cour.entry_episode == 1
    assert {m.series_title for m in (first, second, third, second_cour)} == {
        "Attack on Titan"
    }


async def test_specials_do_not_replace_the_main_series(
    database: AnimeDatabase,
) -> None:
    """Only an episode outside every main entry can use a special's titles."""
    assert database.get_series(SHOW, 1, 1).entry_titles == []
    assert database.get_series(SHOW, 3, 25).entry_titles == [
        "Shingeki no Kyojin: Kanketsu-hen"
    ]
    # Unknown seasons still have the series titles.
    unknown = database.get_series(SHOW, 9, 1)
    assert unknown.series_titles == ["Shingeki no Kyojin", "Attack on Titan"]
    assert unknown.entry_titles == []


async def test_season_zero_needs_one_matching_special(
    database: AnimeDatabase,
) -> None:
    """A season 0 episode claimed by two entries should not pick one of them."""
    assert database.get_series(SHOW, 0, 2).entry_titles == ["Shingeki no Kyojin OVA"]
    assert database.get_series(SHOW, 0, 4).entry_titles == []


async def test_long_runner_and_ova_only_series(database: AnimeDatabase) -> None:
    """Shows without a season number or a TV entry should still resolve."""
    assert database.get_series(LONG_RUNNER, 23, 1).series_titles == ["One Piece"]
    assert database.get_series(OVA_SERIES, 1, 1).series_titles == ["Hellsing Ultimate"]
    assert database.get_series(999, 1, 1) is None


async def test_movie_ids_exclude_tv_namespaces(database: AnimeDatabase) -> None:
    """TV IDs and ambiguous IDs should not resolve to a movie."""
    for movie in (
        database.get_movie(tmdb_id=128),
        database.get_movie(tmdb_id=129),
        database.get_movie(imdb_id="tt0119698"),
        database.get_movie(tmdb_id=12345, imdb_id="tt0119698"),
    ):
        assert movie.titles == ["Mononoke Hime", "Princess Mononoke"]
        assert movie.title == "Princess Mononoke"
        assert movie.year == 1997
    assert database.get_movie(tmdb_id=900) is None
    assert database.get_movie(tmdb_id=500) is None
    assert database.get_movie(imdb_id="tt0000100") is None
    assert database.get_movie(imdb_id="") is None


async def test_startup_offline_without_files(downloads: FakeDownloads) -> None:
    """Startup should succeed with empty indexes when nothing can be fetched."""
    downloads.offline = True
    database = AnimeDatabase()

    await database.initialize()

    assert database.get_series(SHOW, 1, 1) is None
    assert database.get_movie(tmdb_id=128) is None


async def test_recent_files_are_not_downloaded_again(
    database: AnimeDatabase, downloads: FakeDownloads
) -> None:
    """The startup age check should cover both files."""
    downloads.requests.clear()
    await AnimeDatabase().initialize()
    assert downloads.requests == []

    old = time.time() - settings.ANIME_DB_UPDATE_INTERVAL - 60
    os.utime(ID_MAPPINGS.path, (old, old))
    await AnimeDatabase().initialize()
    assert downloads.requests == [settings.ANIME_ID_MAPPING_URL]


@pytest.mark.parametrize(
    "body",
    [
        None,
        b"",
        b"<html>rate limited</html>",
        b"[]",
        b'{"message": "not found"}',
        json.dumps(MAPPINGS).encode()[:-40],
    ],
    ids=["http-error", "empty", "html", "no-entries", "object", "truncated"],
)
async def test_failed_mapping_refresh_keeps_last_good_file(
    database: AnimeDatabase, downloads: FakeDownloads, body: Optional[bytes]
) -> None:
    """A failed or malformed download should not replace the stored file."""
    stored = ID_MAPPINGS.path.read_bytes()
    old = time.time() - settings.ANIME_DB_UPDATE_INTERVAL - 60
    os.utime(ID_MAPPINGS.path, (old, old))
    if body is None:
        del downloads.bodies[settings.ANIME_ID_MAPPING_URL]
    else:
        downloads.bodies[settings.ANIME_ID_MAPPING_URL] = body

    restarted = AnimeDatabase()
    await restarted.initialize()

    assert ID_MAPPINGS.path.read_bytes() == stored
    assert restarted.get_series(SHOW, 1, 1) is not None
    assert sorted(path.name for path in settings.DATA_DIR.iterdir()) == [
        "anime-offline-database.json",
        "fribb-anime-lists.json",
    ]


async def test_truncated_title_refresh_keeps_last_good_file(
    database: AnimeDatabase, downloads: FakeDownloads
) -> None:
    """The title file should have the same protection as the mapping file."""
    stored = TITLES.path.read_bytes()
    os.utime(TITLES.path, (0, 0))
    downloads.bodies[settings.ANIME_DB_URL] = stored[:-30]

    restarted = AnimeDatabase()
    await restarted.initialize()

    assert TITLES.path.read_bytes() == stored
    assert restarted.get_series(SHOW, 1, 1) is not None


async def test_recent_damaged_files_are_replaced(
    database: AnimeDatabase, downloads: FakeDownloads
) -> None:
    """Files damaged by an older version should be downloaded again."""
    ID_MAPPINGS.path.write_text("[{")
    TITLES.path.write_text('{"data": [')

    restarted = AnimeDatabase()
    await restarted.initialize()

    assert restarted.get_series(SHOW, 1, 1) is not None


async def test_entries_split_across_read_chunks(
    monkeypatch: pytest.MonkeyPatch, downloads: FakeDownloads
) -> None:
    """Indented files from older versions should load at any chunk boundary."""
    TITLES.path.write_text(
        json.dumps(titles_document(TITLE_ENTRIES), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    monkeypatch.setattr(anime_db_module, "READ_CHUNK_CHARS", 97)

    database = AnimeDatabase()
    await database.initialize()

    assert downloads.requests == [settings.ANIME_ID_MAPPING_URL]
    assert database.get_movie(tmdb_id=128) is not None
    assert database.get_series(SHOW, 2, 1) is not None


async def test_restarted_numbers_do_not_use_the_series_title(
    monkeypatch: pytest.MonkeyPatch, resolver: MetadataResolver
) -> None:
    """TheXEM restarts at 1 each season, which would match season 1 releases."""
    monkeypatch.setattr(metadata_module, "thexem_client", FakeXem(1))

    context = await resolver.resolve_tv(SHOW, 2, 1)

    assert context.absolute_episode == 1
    assert context.search_titles == [
        "Shingeki no Kyojin Season 2",
        "Attack on Titan Season 2",
        "Shingeki no Kyojin S2",
        "Attack on Titan S2",
    ]
    assert context.returned_title == "Attack on Titan"
    assert context.confirmed_titles == []

    # "Nisekoi:" looks the same as "Nisekoi" after release title cleanup.
    sequel = await resolver.resolve_tv(SEQUEL_PUNCTUATION, 2, 1)
    assert sequel.search_titles == ["Nisekoi S2"]
    # No entry identifies season 9, so a restarted number has no safe title.
    assert await resolver.resolve_tv(SHOW, 9, 1) is None


async def test_stale_entry_still_allows_explicit_season_search(
    monkeypatch: pytest.MonkeyPatch, resolver: MetadataResolver
) -> None:
    """A restarted number beyond the stored episode count is unsafe on its own."""
    monkeypatch.setattr(metadata_module, "thexem_client", FakeXem(13))
    context = await resolver.resolve_tv(SHOW, 2, 13)
    assert context is not None and "Attack on Titan" in context.search_titles
    assert context.absolute_episode is None and context.entry_episode is None
    sequel = await resolver.resolve_tv(SEQUEL_PUNCTUATION, 2, 13)
    assert sequel is not None and sequel.absolute_episode is None
    assert "Nisekoi" in sequel.search_titles


@pytest.mark.parametrize("use_sonarr", [True, False])
async def test_long_runner_preserves_equal_season_and_absolute_numbers(
    monkeypatch: pytest.MonkeyPatch, resolver: MetadataResolver, use_sonarr: bool
) -> None:
    """A high continuous number can be used in both numbering schemes."""
    if use_sonarr:
        monkeypatch.setattr(
            metadata_module, "sonarr_client", FakeSonarr("One Piece", 1156)
        )
    else:
        monkeypatch.setattr(metadata_module, "thexem_client", FakeXem(1156))
    context = await resolver.resolve_tv(LONG_RUNNER, 22, 1156)
    assert context is not None and context.absolute_is_series_wide
    assert context.absolute_episode == 1156 and "One Piece" in context.search_titles


async def test_overlapping_series_entries_do_not_prove_a_restart(
    downloads: FakeDownloads,
) -> None:
    """Two main entries covering the same episode cannot identify one cour."""
    downloads.bodies[settings.ANIME_ID_MAPPING_URL] = json.dumps(
        [*MAPPINGS, mapping(77, "TV", tvdb=(SHOW, 2, 0))]
    ).encode()
    database = AnimeDatabase()
    await database.initialize()
    match = database.get_series(SHOW, 2, 1)
    assert match is not None and match.entry_episode is None


async def test_continuing_numbers_use_the_series_title(
    monkeypatch: pytest.MonkeyPatch, resolver: MetadataResolver
) -> None:
    """A number past the season episode belongs to one long AniDB entry."""
    monkeypatch.setattr(metadata_module, "thexem_client", FakeXem(1156))

    context = await resolver.resolve_tv(LONG_RUNNER, 23, 1)

    assert context.search_titles == ["One Piece"]
    assert context.absolute_episode == 1156


async def test_sonarr_title_stays_first(
    monkeypatch: pytest.MonkeyPatch, resolver: MetadataResolver
) -> None:
    """Local titles should follow Sonarr's title within the four-title limit."""
    monkeypatch.setattr(
        metadata_module, "sonarr_client", FakeSonarr("Attack on Titan (Sonarr)", 26)
    )

    context = await resolver.resolve_tv(SHOW, 2, 1)

    assert context.search_titles == [
        "Attack on Titan (Sonarr)",
        "Shingeki no Kyojin Season 2",
        "Attack on Titan Season 2",
        "Shingeki no Kyojin",
    ]
    assert context.confirmed_titles == ["Attack on Titan (Sonarr)"]
    assert context.returned_title == "Attack on Titan (Sonarr)"
    assert context.absolute_episode == 26


async def test_special_uses_its_own_title_and_number(
    resolver: MetadataResolver,
) -> None:
    """An unmapped special should stay unresolved instead of using the series."""
    context = await resolver.resolve_tv(SHOW, 0, 2)

    assert context.search_titles == ["Shingeki no Kyojin OVA"]
    assert context.absolute_episode == 2
    assert await resolver.resolve_tv(LONG_RUNNER, 0, 5) is None


async def test_movie_resolves_without_radarr(resolver: MetadataResolver) -> None:
    """TMDB and IMDb IDs should be enough to resolve a movie."""
    by_tmdb = await resolver.resolve_movie(128, None, None, None)
    by_imdb = await resolver.resolve_movie(None, "0119698", None, None)

    for context in (by_tmdb, by_imdb):
        assert context.search_titles == ["Mononoke Hime", "Princess Mononoke"]
        assert context.returned_title == "Princess Mononoke"
        assert context.year == 1997
    assert await resolver.resolve_movie(900, None, None, None) is None


async def test_radarr_titles_stay_first(
    monkeypatch: pytest.MonkeyPatch, resolver: MetadataResolver
) -> None:
    """Radarr metadata should keep priority over local titles and years."""
    movie = MovieInfo(
        1, "Princess Mononoke", 128, year=1998, alternative_titles=["Mononoke"]
    )
    monkeypatch.setattr(metadata_module, "radarr_client", FakeRadarr(movie))

    context = await resolver.resolve_movie(128, None, None, None)

    assert context.search_titles == ["Princess Mononoke", "Mononoke", "Mononoke Hime"]
    assert context.confirmed_titles == ["Princess Mononoke", "Mononoke"]
    assert context.returned_title == "Princess Mononoke"
    assert context.year == 1998


async def test_nyaa_searches_confirmed_titles_separately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local titles must not compete for space in a confirmed title search."""
    calls: List[List[str]] = []

    class RecordingNyaa:
        """Record each combined title search."""

        async def search_multi(
            self, titles: List[str], **kwargs: Any
        ) -> List[SearchResult]:
            """Record the titles and return no releases."""
            calls.append(titles)
            return []

    monkeypatch.setattr(core_module, "nyaa_client", RecordingNyaa())
    service = CoreSearchService()

    for local_titles in (["Local"], [], ["Sonarr", "Local"]):
        context = MovieSearchContext(
            search_titles=["Sonarr", "Local"],
            returned_title="Sonarr",
            local_titles=local_titles,
        )
        await service._search_titles(context, limit=100)

    assert calls == [["Sonarr"], ["Local"], ["Sonarr", "Local"], ["Sonarr", "Local"]]


class FakeNewznab:
    """Fake provider client with separate ID and title search results."""

    def __init__(
        self, by_id: List[SearchResult], by_title: Dict[str, SearchResult]
    ) -> None:
        self.by_id = by_id
        self.by_title = by_title
        self.queries: List[Optional[str]] = []

    async def search(
        self, provider: Any, params: Dict[str, Any], **kwargs: Any
    ) -> List[SearchResult]:
        """Return ID results for tvsearch and title results for search."""
        self.queries.append(params.get("q"))
        if params["t"] == "tvsearch":
            return self.by_id
        return [r for q, r in self.by_title.items() if q == params["q"]]


def newznab_release(guid: str, name: str) -> SearchResult:
    """Create an upstream release."""
    return SearchResult(
        title=name,
        original_title=name,
        guid=f"provider:{guid}",
        link=f"https://provider.invalid/{guid}",
        pub_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
        size=2048,
        protocol="usenet",
        provider_id="provider",
        provider_guid=guid,
    )


def use_newznab(
    monkeypatch: pytest.MonkeyPatch, client: FakeNewznab, context: TvSearchContext
) -> None:
    """Run Newznab searches against a fake provider and a fixed context."""

    async def resolve_tv(*args: Any, **kwargs: Any) -> TvSearchContext:
        return context

    provider = NewznabProviderSettings(
        id="provider", name="Provider", url="https://provider.invalid", api_key="key"
    )
    monkeypatch.setattr(newznab_core_module, "newznab_client", client)
    monkeypatch.setattr(
        newznab_core_module, "configured_newznab_providers", lambda: [provider]
    )
    monkeypatch.setattr(newznab_core_module.metadata_resolver, "resolve_tv", resolve_tv)


def local_context(**updates: Any) -> TvSearchContext:
    """Create a context whose only title came from the local database."""
    fields: Dict[str, Any] = {
        "tvdb_id": SHOW,
        "season": 2,
        "episode": 1,
        "absolute_episode": 1,
        "search_titles": ["Shingeki no Kyojin S2"],
        "local_titles": ["Shingeki no Kyojin S2"],
        "returned_title": "Attack on Titan",
    }
    return TvSearchContext(**{**fields, **updates})


async def test_newznab_id_results_survive_local_titles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ID results with titles unknown to the local database must be returned."""
    releases = [
        newznab_release("1", "Attack.on.Titan.S02E01.1080p.WEB-DL-GRP"),
        newznab_release("2", "L.Attaque.des.Titans.S02E01.1080p-GRP"),
    ]
    client = FakeNewznab(releases, {})
    use_newznab(monkeypatch, client, local_context())

    results = await NewznabCoreService().tv_search(SHOW, 2, 1, 100)

    assert {r.title for r in results} == {r.title for r in releases}
    assert client.queries == [None]


async def test_newznab_local_titles_extend_an_empty_id_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local titles should only add searches after the ID search finds nothing."""
    release = newznab_release("1", "[Group] Shingeki no Kyojin S2 - 01 [1080p]")
    client = FakeNewznab([], {"Shingeki no Kyojin S2 01": release})
    use_newznab(monkeypatch, client, local_context())

    results = await NewznabCoreService().tv_search(SHOW, 2, 1, 100)

    assert [r.original_title for r in results] == [release.original_title]
    assert results[0].title.startswith("[Group] Attack on Titan - S02E01")
    assert client.queries.count(None) == 1


async def test_newznab_does_not_guess_specials_from_local_titles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Special matching ignores the episode number, so title guesses are unsafe."""
    client = FakeNewznab([], {})
    use_newznab(monkeypatch, client, local_context(season=0, is_special=True))

    assert await NewznabCoreService().tv_search(SHOW, 0, 1, 100) == []
    assert client.queries == [None]


async def test_newznab_local_match_keeps_sonarr_title_searches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A match on a local title should add to Sonarr title results."""
    by_id = newznab_release("1", "[Group] Shingeki no Kyojin - 26 [1080p]")
    by_title = newznab_release("2", "[Other] Attack on Titan - 26 [1080p]")
    client = FakeNewznab([by_id], {"Attack on Titan 26": by_title})
    context = local_context(
        absolute_episode=26,
        search_titles=["Attack on Titan", "Shingeki no Kyojin"],
        local_titles=["Shingeki no Kyojin"],
    )
    use_newznab(monkeypatch, client, context)

    results = await NewznabCoreService().tv_search(SHOW, 2, 1, 100)

    assert {r.original_title for r in results} == {
        by_id.original_title,
        by_title.original_title,
    }
