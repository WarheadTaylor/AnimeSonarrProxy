"""Replay long seasons and scoped Sonarr aliases through regular anime searches."""

import re
from typing import List, Optional
from unittest.mock import AsyncMock

import pytest

from app.models import SearchResult
from app.services import core, metadata, newznab_core, season_search
from app.services.anime_db import AnimeDatabase
from app.services.metadata import MetadataResolver
from app.services.release_matcher import release_matcher
from app.services.sonarr import SonarrClient
from tests.test_newznab_flow import make_provider
from tests.test_season_only_search import by_source, make_season, release, request


def install_series(
    monkeypatch: pytest.MonkeyPatch,
    title: str,
    season: int,
    count: int,
    aliases: list,
    missing: Optional[List[int]] = None,
) -> SonarrClient:
    """Serve one cached series with a mixture of wanted and present episodes."""
    client = SonarrClient()
    client.configure("http://sonarr.test", "key")
    client._series_cache.put(
        1, {"id": 2, "title": title, "year": 2017, "alternateTitles": aliases}
    )
    client._episodes_cache.put(
        2,
        [
            {
                "seriesId": 2,
                "seasonNumber": season,
                "episodeNumber": n,
                "sceneSeasonNumber": season,
                "absoluteEpisodeNumber": n + 13 * (season - 1),
                "monitored": True,
                "hasFile": missing is not None and n not in missing,
            }
            for n in range(1, count + 1)
        ],
    )
    monkeypatch.setattr(metadata, "sonarr_client", client)
    monkeypatch.setattr(metadata, "anime_db", AnimeDatabase())
    return client


@pytest.mark.asyncio
async def test_long_season_reaches_every_gap_before_alternatives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Simulate the eight RSS windows, including later seasons and TV aliases."""
    gaps = [n for n in range(1, 171) if n not in range(93, 100)]
    install_series(
        monkeypatch,
        "Black Clover",
        1,
        170,
        [
            {"title": "Black Clover (TV)", "seasonNumber": -1},
            {"title": "Black Clover 2nd Season", "sceneSeasonNumber": 2},
        ],
        gaps,
    )
    calls: List[str] = []

    async def search(query: str, **kwargs: object) -> List[SearchResult]:
        calls.append(query)
        assert "1080p" in query
        numbers = re.findall(r'"- (\d+)(?: \[)?"', query)
        return [
            release("[Wrong] Black Clover 2nd Season - 12 [1080p]", seeders=500),
            release("[Wrong] Black Clover OVA - 01 [1080p]", seeders=500),
            *[
                release(f"[{group}] Black Clover{alias} - {n} [1080p]", seeders=5)
                for n in numbers
                for group, alias in [("A", ""), ("B", " (TV)")]
            ],
        ]

    monkeypatch.setattr(season_search.nyaa_client, "search", search)
    first = by_source(await request())
    assert len(calls) == len(set(calls)) == 8
    assert '"- 10 ["' in calls[0] and '"- 170"' in calls[-1]
    second = by_source(await request(offset=100))
    assert calls[:8] == calls[8:]
    assert not set(first) & set(second)
    returned = list(first.values()) + list(second.values())
    assert [int(re.search(r"S01E(\d+)", t)[1]) for t in returned[:163]] == gaps
    assert not any("[Wrong]" in t for t in returned)
    assert any(" (TV)" in t for t in first)
    assert any("S01E100 [1080p]" in t for t in returned)


@pytest.mark.asyncio
async def test_sparse_long_season_retries_without_a_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A season with only 720p SxxEyy results must still cover both ends."""
    install_series(monkeypatch, "Old Show", 1, 170, [])
    calls = []

    async def search(query: str, **kwargs: object) -> List[SearchResult]:
        calls.append(query)
        if "1080p" in query:
            return [release("[Old] Old Show - 01 [1080p]", seeders=0)]
        return [
            release(f"[Old] Old Show S01E{n} [720p]", seeders=1)
            for n in re.findall(r'"S01E(\d+)"', query)
        ]

    monkeypatch.setattr(season_search.nyaa_client, "search", search)
    found = await season_search.SeasonSearchService().search(
        1, tvdb_id=1, limit=170, categories=[5070]
    )
    assert len(calls) <= 8
    assert len(found) == 170
    assert all("720p" in r.title for r in found)


@pytest.mark.asyncio
@pytest.mark.parametrize("format_change", [False, True])
async def test_dense_season_distinguishes_a_dead_release_from_a_format_change(
    monkeypatch: pytest.MonkeyPatch, format_change: bool
) -> None:
    """Keep healthy windows narrow, but recover a switch to 720p at episode 130."""
    install_series(monkeypatch, "Title", 1, 170, [])
    calls = []

    async def search(query: str, **kwargs: object) -> List[SearchResult]:
        calls.append(query)
        results = []
        for n in range(170, 0, -1):
            resolution = "720p" if format_change and n >= 130 else "1080p"
            if "1080p" in query and resolution != "1080p":
                continue
            title = f"[Grp] Title - {n:02d} [{resolution}]"
            if any(p in title for p in re.findall(r'"(- [^"]+)"', query)):
                results.append(release(title, seeders=0 if n == 5 else 1))
        return results[:75]

    monkeypatch.setattr(season_search.nyaa_client, "search", search)
    results = await season_search.SeasonSearchService().search(
        1, tvdb_id=1, limit=200, categories=[5070]
    )
    assert len(calls) == 8
    assert all("1080p" in q for q in calls[:6])
    assert ("1080p" not in calls[-1]) == format_change
    assert len(results) == 170 and sum(r.seeders > 0 for r in results) == 169


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "season,count,gaps",
    [
        (1, 170, list(range(100, 108))),
        (1, 170, [120, 150, 165]),
        (1, 90, [20, 45, 78]),
        (2, 120, [8, 75]),
    ],
)
async def test_long_seasons_target_sparse_gaps_without_a_quality_filter(
    monkeypatch: pytest.MonkeyPatch, season: int, count: int, gaps: List[int]
) -> None:
    """Owned episodes must not hide the few remaining 720p releases."""
    install_series(monkeypatch, "Show", season, count, [], gaps)
    calls = []

    async def search(query: str, **kwargs: object) -> List[SearchResult]:
        calls.append(query)
        numbers = [int(n) for n in re.findall(rf'"S{season:02d}E(\d+)"', query)]
        return [
            release(f"[G{group}] Show S{season:02d}E{n:02d} [720p]", seeders=2)
            for n in sorted(set(numbers), reverse=True)
            for group in range(8)
            if "1080p" not in query
        ][:75]

    monkeypatch.setattr(season_search.nyaa_client, "search", search)
    titles = by_source(await request(season=season))
    assert {int(re.search(r"S\d+E(\d+)", t)[1]) for t in titles} == set(gaps)
    assert len(calls) <= 8 and "1080p" not in calls[0]


@pytest.mark.asyncio
async def test_wanted_retries_run_before_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full pages trigger narrow retries even with several alternate titles."""
    install_series(
        monkeypatch, "Show", 2, 26, ["Alias A", "Alias B", "Alias C"], [3, 16]
    )
    calls = []

    async def search(query: str, **kwargs: object) -> List[SearchResult]:
        calls.append(query)
        if "Alias" in query:
            return []
        numbers = set(re.findall(r'"S02E(\d+)"', query))
        if len(numbers) == 1:
            return [release(f"Show S02E{numbers.pop()} [720p]", seeders=1)]
        return [release(f"[G{n}] Show S02E26 [1080p]") for n in range(75)]

    monkeypatch.setattr(season_search.nyaa_client, "search", search)
    matched = by_source(await request(season=2))
    assert {"Show S02E03 [720p]", "Show S02E16 [720p]"} <= set(matched)
    assert all("Alias" not in query for query in calls[:4])
    assert len(calls) <= 8


@pytest.mark.asyncio
async def test_large_season_includes_sparse_wanted_episodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When not all episodes fit, preserve gaps from anywhere in the season."""
    install_series(monkeypatch, "Show", 1, 1000, [], [2, 429, 999])
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(season_search.nyaa_client, "search", search)
    await request()
    queries = " ".join(call.args[0] for call in search.await_args_list)
    assert search.await_count <= 8
    for number in (2, 429, 999):
        assert f'"S01E{number:02d}"' in queries


@pytest.mark.parametrize(
    "season,episode,absolute,expected",
    [
        (1, 99, 99, "S01E99 - 99"),
        (1, 100, 100, "S01E100"),
        (2, 100, 256, "S02E100 - 256"),
        (22, 1156, 1156, "S22E1156"),
        (23, 1, 1156, "S23E01 - 1156"),
    ],
)
def test_only_redundant_long_numbers_are_omitted(
    season: int, episode: int, absolute: int, expected: str
) -> None:
    """Keep the release group, version, tags and any distinct absolute number."""
    context = make_season("Show", season, 1)[0]
    context.episode, context.absolute_episode = episode, absolute
    source = f"[Grp] Show S{season:02d}E{episode:02d}v2 [1080p]"
    result = release_matcher.match_tv(release(source), context)
    assert result and result.original_title == source
    versioned = expected.replace(f"E{episode:02d}", f"E{episode:02d}v2")
    assert result.title == f"[Grp] Show - {versioned} [1080p]"


def test_three_digit_episode_must_not_override_another_season() -> None:
    """A season-two marker cannot establish a first-season absolute."""
    context = make_season("Show", 1, 100)[-1]
    assert release_matcher.match_tv(release("Show S02E100 [1080p]"), context) is None
    assert (
        release_matcher.match_tv(release("Show S01E10 - 100 [1080p]"), context) is None
    )
    repeated = release_matcher.match_tv(release("Show S01E100 - 100 [1080p]"), context)
    assert repeated and repeated.title == "Show - S01E100 [1080p]"


@pytest.mark.parametrize(
    "alias",
    [
        "Show III",
        "Show 3",
        "Show: Familia Myth V",
        "Show Second Season",
        "Show Final Season",
        "Show The Final Season",
        "Show: The Final Season",
        "Show Season Two",
        "Show Second Season Part 2",
        "Show - The Final Season Cour II",
    ],
)
def test_unscoped_alias_cannot_confirm_a_sequel(alias: str) -> None:
    """A numerically conflicting Sonarr alias must not bypass sequel checks."""
    context = make_season("Show", 1, 5)[-1]
    context.alternate_titles = [alias]
    result = release(f"[Group] {alias} - 05 [1080p]")
    service = season_search.SeasonSearchService()
    assert service.match_alias(result, context) is None
    assert service._match(result, [context]) is None
    assert release_matcher.match_tv(result, context) is None
    restarted = release(f"[Group] {alias} S01E05 [1080p]")
    assert release_matcher.match_tv(restarted, context) is None


@pytest.mark.parametrize(
    "source",
    [
        "Show - Part 2 - 14",
        "Show - Cour 2 - 14",
        "Show - Arc 2 - 14",
        "Show - Part 2 S01E14",
    ],
)
def test_parts_are_not_sequel_seasons(source: str) -> None:
    """Preserve within-season labels when checking sequels."""
    context = make_season("Show", 1, 14)[-1]
    assert release_matcher.match_tv(release(source), context)


def test_separate_absolute_number_can_confirm_a_different_season_layout() -> None:
    """S03E10 plus absolute 113 is distinct from S03E113 alone."""
    context = make_season("Show", 1, 113)[-1]
    result = release_matcher.match_tv(release("Show S03E10 - 113 [1080p]"), context)
    assert result and result.title == "Show - S01E113 [1080p]"
    assert release_matcher.match_tv(release("Show S03E113 [1080p]"), context) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("season,alias", [(1, "Short Name"), (2, "Short Name S2")])
async def test_alternate_title_is_exact_and_season_scoped(
    monkeypatch: pytest.MonkeyPatch, season: int, alias: str
) -> None:
    """Use a confirmed name for both episode and season requests without siblings."""
    install_series(
        monkeypatch,
        "The Very Long Series Name",
        season,
        3,
        [
            {"title": alias, "sceneSeasonNumber": season},
            {"title": "Other Season", "sceneSeasonNumber": 3},
            {"title": "Wrong Season", "seasonNumber": 3},
            {"title": "Season Zero", "seasonNumber": 0},
            {"title": "Short Name S3", "seasonNumber": -1},
            {"title": "Short Name OVA"},
            {"title": "Short Name Movie"},
            {"title": "123"},
        ],
    )
    valid = f"[Grp] {alias} - 02 [1080p]"
    noise = [
        "[Grp] Other Season - 02 [1080p]",
        "[Grp] Short Name S3 - 02 [1080p]",
        "[Grp] Short Name Extra Arc - 02 [1080p]",
        "[Grp] Short Name OVA - 02 [1080p]",
        "[Grp] Short Name - 02 ~ 05 [1080p]",
        "[Grp] Short Name - 02.5 [1080p]",
        "[Grp] Short Name - 02 [1981]",
        "[Grp] Short Name - 15 [1080p]",
    ]
    calls = []

    async def search(query: str, **kwargs: object) -> List[SearchResult]:
        calls.append(query)
        return [release(t) for t in [valid, *noise]] if "Short Name" in query else []

    monkeypatch.setattr(season_search.nyaa_client, "search", search)
    matches = by_source(await request(season=season))
    assert list(matches) == [valid]
    assert any(f'"{alias} - 02"' in query for query in calls)
    assert f"S{season:02d}E02" in matches[valid]
    results, _ = await core.core_search_service.tv_search(1, season, 2, 100, [5070])
    assert [r.original_title for r in results] == [valid]
    assert not any(
        "Other Season" in query or "Wrong Season" in query for query in calls
    )


@pytest.mark.asyncio
async def test_alias_can_find_the_second_half_of_a_season(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Split long alias queries without losing the later episode numbers."""
    install_series(monkeypatch, "Full Title", 1, 26, ["Short Alias"])
    calls = []

    async def search(query: str, **kwargs: object) -> List[SearchResult]:
        calls.append(query)
        if '"Short Alias - 26"' in query:
            return [release("[Grp] Short Alias - 26 [720p]")]
        return []

    monkeypatch.setattr(season_search.nyaa_client, "search", search)
    matches = by_source(await request())
    assert list(matches.values()) == ["[Grp] Full Title - S01E26 - 26 [720p]"]
    assert len(calls) <= 8


@pytest.mark.asyncio
async def test_targeted_retry_updates_stale_zero_seeders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep one copy and the live seeder count when queries overlap."""
    install_series(monkeypatch, "Show", 1, 12, [], [2, 5])
    source = "[Grp] Show - 05 (1080p)"

    async def search(query: str, **kwargs: object) -> List[SearchResult]:
        if '"Show - 05"' in query:
            assert '"Show - 02"' in query and '"Show - 03"' not in query
            return [release(source, seeders=1)]
        return [release(source, seeders=0)]

    monkeypatch.setattr(season_search.nyaa_client, "search", search)
    results = await season_search.SeasonSearchService().search(
        1, tvdb_id=1, limit=100, categories=[5070]
    )
    assert len(results) == 1 and results[0].seeders == 1


@pytest.mark.asyncio
async def test_first_season_rejects_subtitled_and_dotted_sequels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduce the DanMachi V and Dungeon.II.E04 wrong-season grabs."""
    show = "Is It Wrong to Try to Pick Up Girls in a Dungeon?"
    client = install_series(monkeypatch, show, 1, 13, [])
    context = await MetadataResolver().resolve_tv(1, 1, 8)
    assert context
    bad = release(f"[Grp] {show}: Familia Myth V - 08 [1080p]")
    assert release_matcher.match_tv(bad, context) is None
    good = release("Is.It.Wrong.to.Try.to.Pick.Up.Girls.in.a.Dungeon.S01E04.1080p")
    wrong = release("Is.It.Wrong.to.Try.to.Pick.Up.Girls.in.a.Dungeon.II.E04.1080p")
    monkeypatch.setattr(newznab_core, "sonarr_client", client)
    monkeypatch.setattr(
        newznab_core, "configured_newznab_providers", lambda: [make_provider()]
    )
    monkeypatch.setattr(
        newznab_core.newznab_client, "search", AsyncMock(return_value=[wrong, good])
    )
    for params in [{"tvdbid": 1}, {"q": show}]:
        results = await newznab_core.newznab_core_service.structured_search(
            {"t": "tvsearch", "season": 1, **params}, 100, [5070]
        )
        assert results == [good]
        assert results.total == 1
