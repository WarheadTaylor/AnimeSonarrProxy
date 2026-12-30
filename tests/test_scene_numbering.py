"""Regression cases for TVDB absolute numbering that counts intervening specials."""

from unittest.mock import AsyncMock

import pytest

from app.models import EpisodeInfo
from app.services import core, metadata
from app.services.anime_db import AnimeDatabase, AnimeEntry
from app.services.core import CoreSearchService
from app.services.metadata import MetadataResolver
from app.services.newznab_core import NewznabCoreService
from app.services.release_matcher import release_matcher
from app.services.sonarr import SonarrClient
from tests.test_season_search import FakeNyaa
from tests.test_strict_matching import make_result

TVDB_ID = 293088
SERIES = {"id": 10, "title": "One-Punch Man", "year": 2015}
EPISODE = {
    "seriesId": 10,
    "seasonNumber": 1,
    "episodeNumber": 5,
    "absoluteEpisodeNumber": 7,
    "sceneAbsoluteEpisodeNumber": 5,
    "sceneSeasonNumber": 1,
    "sceneEpisodeNumber": 5,
    "airDate": "2015-11-01",
}
BAD_GRAB = "[Erai-raws] One Punch Man (2025) - 07 [1080p CR WEB-DL AVC AAC][MultiSub][3B791678].mkv"
CORRECT = "[HorribleSubs] One-Punch Man - 05 [1080p].mkv"
WRONG = [
    BAD_GRAB,
    "[Grp] One Punch Man - 07 [1080p]",
    "[Grp] One Punch Man S01E07 [1080p]",
    "[Grp] One Punch Man (2025) - 05 [1080p]",
    "[Grp] One Punch Man (2019) - 05 [1080p]",
    "One.Punch.Man.2025.S01E05.1080p.WEB-DL",
    "[Grp] One Punch Man S03E05 [1080p]",
    "[Grp] One Punch Man OVA05 (BD 1080p)",
    "[Grp] One Punch Man BD5 - OVA [720p]",
]


@pytest.fixture
def sonarr(monkeypatch: pytest.MonkeyPatch) -> SonarrClient:
    """Serve one cached series with an offset and a second season."""
    client = SonarrClient()
    client.configure("http://sonarr.test", "key")
    client._series_cache.put(TVDB_ID, SERIES)
    client._episodes_cache.put(
        SERIES["id"],
        [
            EPISODE,
            {
                **EPISODE,
                "seasonNumber": 2,
                "absoluteEpisodeNumber": 17,
                "sceneSeasonNumber": 2,
                "airDate": "2019-05-07",
            },
            {
                **EPISODE,
                "episodeNumber": 3,
                "absoluteEpisodeNumber": 4,
                "sceneAbsoluteEpisodeNumber": 3,
                "sceneEpisodeNumber": 3,
            },
        ],
    )
    monkeypatch.setattr(metadata, "sonarr_client", client)
    return client


@pytest.mark.asyncio
async def test_scene_number_drives_search_and_matching(
    sonarr: SonarrClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 2025 grab and other episode sevens cannot be relabeled S01E05."""
    nyaa = FakeNyaa([*WRONG, CORRECT, "[Grp] One Punch Man (2015) - 05 [1080p]"])
    monkeypatch.setattr(core, "nyaa_client", nyaa)
    results, attrs = await CoreSearchService().tv_search(TVDB_ID, 1, 5, 100, [5070])
    assert attrs["episode"] == 5
    assert '"- 05"' in nyaa.queries[0]
    assert not any("07" in query or query.endswith(" 7") for query in nyaa.queries)
    assert {r.original_title for r in results} == set(nyaa.titles[-2:])
    assert all("S01E05" in r.title and " - 7" not in r.title for r in results)
    context = await MetadataResolver().resolve_tv(TVDB_ID, 1, 5)
    assert context is not None and context.absolute_episode == 5
    assert "One-Punch Man 05" in NewznabCoreService()._tv_queries(context)
    assert release_matcher.match_tv(make_result(BAD_GRAB), context) is None
    assert release_matcher.match_tv(make_result(CORRECT + " [2019DF22]"), context)


@pytest.mark.asyncio
async def test_season_uses_the_same_mapping_without_individual_lookups(
    sonarr: SonarrClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One snapshot covers the season and excludes unrelated seasons."""
    lookup = AsyncMock(side_effect=AssertionError("per-episode lookup"))
    monkeypatch.setattr(sonarr, "get_episode_by_season_episode", lookup)
    monkeypatch.setattr(metadata.thexem_client, "tvdb_to_anidb_episode", lookup)
    resolver = MetadataResolver()
    first = await resolver.resolve_season(TVDB_ID, 1)
    assert [(c.episode, c.absolute_episode) for c in first] == [(3, 3), (5, 5)]
    assert all(c.scene_number_override for c in first)
    assert release_matcher.match_tv(make_result(BAD_GRAB), first[1]) is None
    second = await resolver.resolve_season(TVDB_ID, 2)
    assert len(second) == 1 and second[0].absolute_episode == 17
    assert not second[0].scene_number_override
    assert not second[0].first_season_years
    assert await resolver.resolve_season(TVDB_ID, 0) == []
    lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_cour_reset_is_not_a_series_absolute(
    sonarr: SonarrClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Do not apply a scene season 2 restart under a season 1 name."""
    info = EpisodeInfo.from_sonarr_response(
        {
            **EPISODE,
            "episodeNumber": 17,
            "absoluteEpisodeNumber": 17,
            "sceneSeasonNumber": 2,
            "airDate": "2016-01-01",
        },
        SERIES,
    )
    monkeypatch.setattr(
        sonarr, "get_episode_by_season_episode", AsyncMock(return_value=info)
    )
    context = await MetadataResolver().resolve_tv(TVDB_ID, 1, 17)
    assert context is not None and context.absolute_episode == 17
    assert not context.scene_number_override
    assert release_matcher.match_tv(make_result(CORRECT), context) is None
    assert release_matcher.match_tv(
        make_result("One Punch Man (2016) - 17 [1080p]"), context
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["One-Punch Man", "One Punch Man 07"])
async def test_season_one_title_fallback_never_relabels_episode_seven(
    monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    """The fallback after an unsuccessful ID search sees the same bad titles."""
    db = AnimeDatabase()
    db._index(
        [AnimeEntry("TV", TVDB_ID, 1, 0, (), (), "", title="One Punch Man", year=2015)]
    )
    monkeypatch.setattr(core, "anime_db", db)
    monkeypatch.setattr(core, "nyaa_client", FakeNyaa([*WRONG, CORRECT]))
    results = await CoreSearchService().generic_search(query, 100, 1, 5, [5070])
    assert [r.title for r in results] == [CORRECT]
