"""Regression coverage for release identity: numbers, years, decimals and labels."""

from typing import List, Optional
from unittest.mock import AsyncMock
from xml.etree import ElementTree as ET

import pytest

from app.api import torznab
from app.models import EpisodeInfo
from app.services import core, metadata, season_search
from app.services.anime_db import AnimeDatabase, AnimeEntry, SeriesMatch
from app.services.core import CoreSearchService
from app.services.metadata import (
    MetadataResolver,
    MovieSearchContext,
    TvSearchContext,
)
from app.services.newznab_core import NewznabCoreService
from app.services.release_matcher import release_matcher
from app.services.release_parser import release_parser
from app.services.season_search import SeasonSearchService
from app.services.sonarr import SonarrClient
from app.services.strict_matching import conflicts_with_first_season, names_extra
from tests.test_season_search import FakeNyaa
from tests.test_strict_matching import make_result

SHOW = 1
OPM = "One-Punch Man"
OFF_MONSTER = "Monogatari Series: Off & Monster Season"
EVA_1 = "Evangelion: 1.0 You Are (Not) Alone"
RETURNER = "A Returner's Magic Should Be Special"


def episode(season: int, number: int, absolute: object, scene: object = None) -> dict:
    """Create a Sonarr episode; the scene number covers all scene fields."""
    return {
        "seriesId": 10,
        "seasonNumber": season,
        "episodeNumber": number,
        "absoluteEpisodeNumber": absolute,
        "sceneAbsoluteEpisodeNumber": scene,
        "sceneSeasonNumber": season if scene else scene,
        "sceneEpisodeNumber": number if scene else scene,
        "airDate": "2015-10-04",
    }


def use_sonarr(
    monkeypatch: pytest.MonkeyPatch, episodes: List[dict], title: str = OPM
) -> SonarrClient:
    """Serve one cached series without local titles or a TheXEM number."""
    client = SonarrClient()
    client.configure("http://sonarr.test", "key")
    client._series_cache.put(SHOW, {"id": 10, "title": title, "year": 2015})
    client._episodes_cache.put(10, episodes)
    monkeypatch.setattr(metadata, "sonarr_client", client)
    monkeypatch.setattr(torznab, "sonarr_client", client)
    monkeypatch.setattr(metadata, "anime_db", AnimeDatabase())
    use_xem(monkeypatch, None)
    return client


def use_xem(monkeypatch: pytest.MonkeyPatch, number: Optional[int]) -> None:
    """Return one number from TheXEM."""
    monkeypatch.setattr(
        metadata.thexem_client, "tvdb_to_anidb_episode", AsyncMock(return_value=number)
    )


def make_context(titles: List[str], **kwargs: object) -> TvSearchContext:
    """Create a context for S01E05 with equal absolute number."""
    values = {"season": 1, "episode": 5, "absolute_episode": 5, **kwargs}
    return TvSearchContext(
        tvdb_id=SHOW, search_titles=titles, returned_title=titles[0], **values
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("scene", [None, 0])
async def test_unconfirmed_offset_uses_the_season_number(
    monkeypatch: pytest.MonkeyPatch, scene: Optional[int]
) -> None:
    """Without a scene number, absolute 7 cannot relabel episode 7 as S01E05."""
    use_sonarr(
        monkeypatch, [episode(1, n, a, scene) for n, a in [(4, 6), (5, 7), (7, 10)]]
    )
    correct = ["[Grp] One Punch Man - 05 [1080p]", "One.Punch.Man.S01E05.1080p.WEB"]
    seven = ["[Grp] One Punch Man - 07 [1080p]", "[Grp] One Punch Man S01E07 [1080p]"]
    wrong = [
        "[Grp] One Punch Man 3 - 05 [1080p]",
        "[Grp] One Punch Man OVA - 05 [1080p]",
        "[Grp] One Punch Man - 05 (2025) [1080p]",
    ]
    nyaa = FakeNyaa([*correct, *seven, *wrong])
    monkeypatch.setattr(core, "nyaa_client", nyaa)
    monkeypatch.setattr(season_search, "nyaa_client", nyaa)

    results, _ = await CoreSearchService().tv_search(SHOW, 1, 5, 100, [5070])
    assert {r.original_title for r in results} == set(correct)
    assert all("S01E05" in r.title for r in results)

    found = await SeasonSearchService().search(
        1, tvdb_id=SHOW, limit=100, categories=[5070]
    )
    numbers = {r.original_title: r.title.split("S01E")[1][:2] for r in found}
    assert numbers == {**dict.fromkeys(correct, "05"), **dict.fromkeys(seven, "07")}


@pytest.mark.asyncio
async def test_confirmed_offset_and_long_runner_keep_the_absolute_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scene number that agrees with Sonarr proves the offset."""
    use_sonarr(monkeypatch, [episode(1, 5, 7, 7), episode(22, 1156, 1156)])
    context = await MetadataResolver().resolve_tv(SHOW, 1, 5)
    assert context is not None and context.absolute_episode == 7
    assert release_matcher.match_tv(make_result("[Grp] One Punch Man - 07"), context)
    explicit = make_result("[Grp] One Punch Man S01E07 [1080p]")
    assert release_matcher.match_tv(explicit, context) is None
    runner = await MetadataResolver().resolve_tv(SHOW, 22, 1156)
    assert runner is not None and runner.absolute_episode == 1156


@pytest.mark.asyncio
async def test_xem_restart_only_applies_to_the_named_cour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Number 5 is S01E17 under the second cour's name, not the series name."""
    use_sonarr(monkeypatch, [episode(1, 17, None)], "Show Name")
    use_xem(monkeypatch, 5)
    mapping = SeriesMatch(
        "Show Name",
        series_titles=["Show Name"],
        entry_titles=["Show Name Part 2"],
        entry_episode=5,
    )
    monkeypatch.setattr(metadata.anime_db, "get_series", lambda *_: mapping)
    correct = ["[Grp] Show Name - 17 [1080p]", "[Grp] Show Name Part 2 - 05 [1080p]"]
    wrong = ["[Grp] Show Name - 05 [1080p]", "[Grp] Show Name Part 2 - 17 [1080p]"]
    monkeypatch.setattr(core, "nyaa_client", FakeNyaa([*correct, *wrong]))
    results, _ = await CoreSearchService().tv_search(SHOW, 1, 17, 100, [5070])
    assert {r.original_title for r in results} == set(correct)


@pytest.mark.parametrize(
    "titles,release,kept",
    [
        ([OPM], "[Grp] One Punch Man 3 - 05 [1080p]", False),
        ([OPM], "[Grp] One Punch Man III - 05 [1080p]", False),
        ([OPM], "[Grp] One Punch Man 3 (2025) - 05 [1080p]", False),
        ([OPM], "[Grp] One Punch Man OAD - 05", False),
        ([OPM], "[Grp] One Punch Man - 05 [OVA]", False),
        ([OPM], "[Grp] One Punch Man - 05 [Special]", False),
        ([OPM], "[Grp] One Punch Man S01E05 The Special Training [1080p]", True),
        (["One Punch Man 3"], "[Grp] One Punch Man 3 - 05 [1080p]", True),
        (["Mob Psycho 100"], "[Grp] Mob Psycho 100 - 05 [1080p]", True),
        (["Special A"], "[Grp] Special A - 05 [1080p]", True),
        (["Special A"], "[Grp] Special A - 05 [Special]", False),
        ([RETURNER], "[Grp] A Returners Magic Should Be Special - 05 (1080p)", True),
        ([RETURNER], "Returner's.Magic.Should.Be.Special.S01E05.1080p.WEB", True),
        ([RETURNER], f"[Grp] {RETURNER} OVA - 05 [1080p]", False),
    ],
)
def test_sequels_and_extras_are_not_regular_episodes(
    titles: List[str], release: str, kept: bool
) -> None:
    """The checks apply without a numbering override and ignore title words."""
    match = release_matcher.match_tv(make_result(release), make_context(titles))
    assert (match is not None) == kept


@pytest.mark.asyncio
async def test_extras_do_not_leak_through_any_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Entry, generic, season and Newznab searches share the label check."""
    correct = "[Grp] Monogatari Series - Off & Monster Season - 08 [1080p]"
    extras = [correct.replace("1080p", label) for label in ("OVA", "OAD", "Special")]
    context = make_context(
        ["Monogatari", OFF_MONSTER],
        season=6,
        episode=8,
        absolute_episode=76,
        entry_titles=[OFF_MONSTER],
        entry_episode=8,
    )
    nyaa = FakeNyaa([correct, *extras])
    monkeypatch.setattr(core, "nyaa_client", nyaa)
    monkeypatch.setattr(season_search, "nyaa_client", nyaa)
    resolver = AsyncMock()
    resolver.resolve_season.return_value = [context]
    monkeypatch.setattr(season_search, "metadata_resolver", resolver)

    for title in extras:
        assert release_matcher.match_tv_entry(make_result(title), context) is None
    assert release_matcher.match_tv_entry(make_result(correct), context)
    service = CoreSearchService()
    for query, numbers in [("Monogatari", (6, 8)), ("Monogatari 08", (None, None))]:
        results = await service.generic_search(query, 100, *numbers, [5070])
        assert [r.title for r in results] == [correct]
    found = await SeasonSearchService().search(
        6, tvdb_id=SHOW, limit=100, categories=[5070]
    )
    assert [r.original_title for r in found] == [correct]
    kept = NewznabCoreService()._filter_episode_mismatches(
        [make_result(t) for t in nyaa.titles], 6, 8, ["Monogatari"]
    )
    assert [r.title for r in kept] == [correct]


def test_explicit_specials_still_match() -> None:
    """Season 0 requests keep the releases that regular searches drop."""
    special = make_context(
        [OPM], season=0, episode=1, absolute_episode=1, is_special=True
    )
    assert release_matcher.match_tv(make_result("[Grp] One Punch Man OAD - 01"), special)
    assert names_extra(release_parser.parse("[Grp] Show S00E05 [1080p]"), ["Show"])


@pytest.mark.parametrize(
    "titles,year,release,conflict",
    [
        (["Maou 2099"], 2024, "[Grp] Maou 2099 - 05 [1080p]", False),
        (["Maou 2099"], 2024, "Maou.2099.S01E05.1080p.WEB", False),
        (["Demon Lord 2099"], 2024, "[Grp] Demon Lord 2099 - 05 (2024)", False),
        (["Demon Lord 2099"], 2024, "[Grp] Demon Lord 2099 - 05 (2019)", True),
        (["Night Head 2041"], 2021, "[Grp] Night Head 2041 - 05", False),
        (["Bubblegum Crisis Tokyo 2040"], 1998, "Bubblegum Crisis: Tokyo 2040 05", False),
        ([OPM], 2015, "[Grp] One Punch Man (2025) - 05 [1080p]", True),
        ([OPM], 2015, "[Grp] One Punch Man - 05 (2025) [1080p]", True),
        ([OPM], 2015, "[Grp] One Punch Man - 05 [2025][1080p]", True),
        ([OPM], 2015, "[Grp] One Punch Man - 05 (2015) [1080p]", False),
        ([OPM], 2015, "[Grp] One Punch Man - 05 [2048x1152][20192025]", False),
        ([OPM], 2015, "[Grp] One Punch Man - 05 [1920 x 1080][2019DF22]", False),
        (["Urusei Yatsura (2022)"], 2022, "Urusei Yatsura (2022) - 05", False),
        (["Urusei Yatsura (2022)"], 2022, "Urusei Yatsura (1981) - 05", True),
    ],
)
def test_only_years_outside_the_title_conflict(
    titles: List[str], year: int, release: str, conflict: bool
) -> None:
    """A year in the requested title is not a release year."""
    parsed = release_parser.parse(release)
    assert conflicts_with_first_season(parsed, [year], titles) == conflict


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["Maou 2099", "Maou 2099 05"])
async def test_year_like_title_in_every_nyaa_search(
    monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    """The last word of the title is not an episode number."""
    release = "[Grp] Maou 2099 - 05 [1080p]"
    db = AnimeDatabase()
    db._index(
        [AnimeEntry("TV", SHOW, 1, 0, (), (), "", title="Maou 2099", year=2024)]
    )
    nyaa = FakeNyaa([release, "[Grp] Maou 2099 - 05 (2019) [1080p]"])
    for module in (core, season_search):
        monkeypatch.setattr(module, "anime_db", db)
        monkeypatch.setattr(module, "nyaa_client", nyaa)
    results = await CoreSearchService().generic_search(query, 100, 1, 5, [5070])
    assert [r.original_title or r.title for r in results] == [release]
    found = await SeasonSearchService().search(
        1, query="Maou 2099", limit=100, categories=[5070]
    )
    assert [r.title for r in found] == [release]


@pytest.mark.parametrize(
    "titles,year,release,kept",
    [
        (["Evangelion: 3.0+1.0 Thrice Upon a Time"], 2021, "Evangelion - 3.0+1.0", True),
        (["Evangelion: 3.0+1.0 Thrice Upon a Time"], 2021, "Evangelion - 3.33", False),
        (["Evangelion: 3.0 You Can (Not) Redo"], 2012, "Evangelion - 3.0+1.0", False),
        (["Evangelion: 2.0 You Can (Not) Advance"], 2009, "Evangelion - 2.22", True),
        (["Evangelion: 1.0 You Are (Not) Alone"], 2007, "Evangelion - 1.11", True),
        (
            ["Evangelion: 1.0 You Are (Not) Alone"],
            2007,
            "Evangelion - 1.11 You Are (Not) Alone (2007)",
            True,
        ),
        (
            ["Evangelion: You Are (Not) Alone"],
            None,
            "Evangelion - 1.11 You Are (Not) Alone",
            True,
        ),
        (["Show"], 2021, "Show - 05.5", False),
        (["Show"], 2021, "Show - 11.5 (2021)", False),
        (["Show Final Season"], 2021, "Show Final Season - 05.5", False),
        (["Show"], 2021, "Show S02E05.5", False),
        (["Show"], 2021, "Show S02 - 1.11", False),
    ],
)
def test_decimal_movie_is_not_a_recap(
    titles: List[str], year: Optional[int], release: str, kept: bool
) -> None:
    """A decimal after a dash needs evidence that it names the movie."""
    movie = MovieSearchContext(titles, titles[0], year)
    source = f"[Grp] {release} [1080p]"
    match = release_matcher.match_movie(make_result(source), movie)
    assert (match is not None) == kept
    if match:
        assert match.original_title == source
        assert match.title.endswith("[1080p] -Grp")


@pytest.mark.parametrize("separator", [" ", " - "])
@pytest.mark.parametrize(
    "title,year,release,kept",
    [
        (EVA_1, 2007, "1.11 You Are (Not) Alone", True),
        (EVA_1, 2007, "1.11 You Are (Not) Alone (2007)", True),
        (EVA_1, 2007, "1.01 You Are (Not) Alone AAC 2.0", True),
        (EVA_1, 2007, "1.11", True),
        ("Evangelion: You Are (Not) Alone", None, "1.11 You Are (Not) Alone", True),
        ("Evangelion: 3.0+1.0 Thrice Upon a Time", 2021, "3.0+1.01", True),
        ("Evangelion: 3.0 You Can (Not) Redo", 2012, "3.0+1.01", False),
        ("Evangelion: You Are (Not) Alone", None, "3.0+1.0", False),
        (EVA_1, 2007, "2.22 You Can (Not) Advance", False),
        (EVA_1, 2007, "2.22", False),
        (EVA_1, 2007, "1.11 You Are (Not) Alone (2009)", False),
        (EVA_1, 2007, "5.5", False),
        (EVA_1, 2007, "01.5", False),
        ("Evangelion", None, "05.5", False),
        (EVA_1, 2007, "1.11 - 05", False),
        (EVA_1, 2007, "1.11 S01E05", False),
        (EVA_1, 2007, "1.11 You Are (Not) Alone - 05", False),
        (EVA_1, 2007, "1.11 You Are (Not) Alone 05", False),
        (EVA_1, 2007, "1.11 You Are (Not) Alone Batch", False),
        (EVA_1, 2007, "1.11 & 2.22", False),
        (EVA_1, 2007, "1.11-3.33", False),
        (EVA_1, 2007, "1.11 2.22 3.33 Collection", False),
    ],
)
def test_movie_version_matches_with_or_without_a_dash(
    title: str, year: Optional[int], release: str, kept: bool, separator: str
) -> None:
    """The dash does not change which movie a decimal names."""
    movie = MovieSearchContext([title], title, year)
    source = make_result(f"[Grp] Evangelion{separator}{release} [1080p]")
    assert (release_matcher.match_movie(source, movie) is not None) == kept


def test_audio_channels_are_not_a_movie_version() -> None:
    """A decimal that does not follow the title is left alone."""
    movie = MovieSearchContext([EVA_1], EVA_1, 2007)
    source = make_result("[Grp] Evangelion 1.0 You Are (Not) Alone Opus 2.0 [1080p]")
    assert release_matcher.match_movie(source, movie)
    dotted = make_result("Evangelion.1.11.You.Are.Not.Alone.2007.1080p.BluRay-GRP")
    assert release_matcher.match_movie(dotted, movie)


URUSEI = "Urusei Yatsura (2022)"
URUSEI_23 = (
    "Urusei Yatsura 2022 S01E23 1080p AMZN WEB-DL DDP2 0 H 264-VARYG "
    "(Urusei Yatsura (2022), Multi-Subs)"
)
URUSEI_S2 = (
    "Urusei Yatsura 2022 S02E01 1080p AMZN WEB-DL DDP2 0 H 264-VARYG "
    "(Urusei Yatsura (2022) 2nd Season, Multi-Subs)"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "season,number,absolute,expected",
    [
        (1, 23, 23, URUSEI_23),
        (1, 2, 2, None),
        (2, 1, 24, URUSEI_S2),
        (2, 2, 25, None),
    ],
)
async def test_explicit_episode_is_not_relabeled(
    monkeypatch: pytest.MonkeyPatch,
    season: int,
    number: int,
    absolute: int,
    expected: Optional[str],
) -> None:
    """Numbers read from "DDP2 0" and "2nd Season" are not episodes."""
    use_sonarr(monkeypatch, [episode(season, number, absolute, absolute)], URUSEI)
    monkeypatch.setattr(core, "nyaa_client", FakeNyaa([URUSEI_23, URUSEI_S2]))
    results, _ = await CoreSearchService().tv_search(SHOW, season, number, 100, [5070])
    assert [r.original_title for r in results] == ([expected] if expected else [])
    assert all(f"S{season:02d}E{number:02d}" in r.title for r in results)


@pytest.mark.parametrize(
    "release,numbers,version",
    [
        (URUSEI_23, [23], None),
        (URUSEI_S2, [1], None),
        ("[Grp] Show S01E05v2 [1080p]", [5], "v2"),
        ("[Grp] Show S01E05 - 17 [1080p]", [5], None),
        ("[Grp] Show S01E05 100 Ways [1080p]", [5], None),
        ("[Grp] Show S01E05 & 2 Girls [1080p]", [5], None),
        ("[Grp] Show S01E05 (S01E05) [1080p]", [5], None),
        ("Show S01E05-1080p", [5], None),
        ("One Piece S22E1156 [1080p]", [1156], None),
        ("[Grp] One Piece S22E71 - 1156 [1080p]", [71, 1156], None),
        ("[Grp] One Piece - 1156 (S22E71) [1080p]", [71, 1156], None),
    ],
)
def test_explicit_marker_decides_the_episode(
    release: str, numbers: List[int], version: Optional[str]
) -> None:
    """Only a long absolute number can accompany an SxxEyy marker."""
    parsed = release_parser.parse(release)
    assert (parsed.episode_numbers, parsed.release_version) == (numbers, version)
    assert not parsed.is_batch


@pytest.mark.parametrize(
    "marker",
    [
        "S01E05E06",
        "S01E05-E06",
        "S01E05-06",
        "S01E05v2-E06v2",
        "S01E05 E06",
        "S01E05 S01E06",
        "S01E05 & 06",
        "S01E05+E06",
        "S01E05 ~ 06",
        "S01E04-E06",
    ],
)
def test_multi_episode_release_is_rejected(marker: str) -> None:
    """A release with several episodes is not one requested episode."""
    source = make_result(f"[Grp] One Punch Man {marker} [1080p]")
    for number in (4, 5, 6):
        context = make_context([OPM], episode=number, absolute_episode=number)
        assert release_matcher.match_tv(source, context) is None


@pytest.mark.parametrize(
    "release,kept",
    [
        ("[Grp] Evangelion - 3.0+1.0 [1080p]", True),
        ("[Grp] Evangelion - 2.22 (2009) [1080p]", True),
        ("[Grp] Evangelion - 1.11 (2007) [1080p]", True),
        ("[Grp] Show - 11.5 (2021) [1080p]", False),
        ("[Grp] Show Movie - 05.5 [1080p]", False),
        ("[Grp] Show Final Season - 05.5 [1080p]", False),
        ("[Grp] Show S02E05.5 [1080p]", False),
    ],
)
def test_recent_movies_keep_decimal_titles(release: str, kept: bool) -> None:
    """The movie feed has no requested title to compare."""
    assert CoreSearchService()._is_single_movie(make_result(release)) == kept


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "number,expected",
    [
        (5, (1, 5)),  # Scene number wins over the absolute 5 of S01E04.
        (7, None),  # S01E05 has absolute 7, but Sonarr sends 5 for it.
        (3, None),  # Scene numbers restart in season 2.
        (21, (2, 9)),  # No scene number.
        (22, (2, 10)),  # Zero is not a scene number.
        (99, None),
    ],
)
async def test_id_search_number_follows_sonarr(
    monkeypatch: pytest.MonkeyPatch, number: int, expected: Optional[tuple]
) -> None:
    """Sonarr sends the scene absolute number when it has one."""
    client = use_sonarr(
        monkeypatch,
        [
            episode(1, 3, 4, 3),
            episode(1, 4, 5, 4),
            episode(1, 5, 7, 5),
            episode(2, 3, 26, 3),
            episode(2, 9, 21),
            episode(2, 10, 22, 0),
        ],
    )
    info = await client.get_episode_by_absolute_number(SHOW, number)
    assert (info and (info.season_number, info.episode_number)) == expected


@pytest.mark.asyncio
async def test_explicit_episode_ignores_the_query_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Season and episode parameters are used without a number lookup."""
    client = use_sonarr(monkeypatch, [episode(1, 5, 7, 5)])
    lookup = AsyncMock(side_effect=AssertionError("number lookup"))
    monkeypatch.setattr(client, "get_episode_by_absolute_number", lookup)
    release = "[Grp] One Punch Man - 05 [1080p]"
    monkeypatch.setattr(core, "nyaa_client", FakeNyaa([release]))
    response = await torznab.handle_tvsearch(SHOW, 1, 5, "07", 100, 0, [5070])
    title = ET.fromstring(response.body).findtext(".//item/title")
    assert title is not None and "S01E05" in title


def test_zero_numbers_are_unknown() -> None:
    """Sonarr can send zero instead of null."""
    info = EpisodeInfo.from_sonarr_response(episode(1, 5, 0, 0), {"title": OPM})
    assert info.search_number is None and info.scene_season_number is None
