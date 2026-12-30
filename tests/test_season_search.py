"""Coverage for season-numbered Nyaa searches and the parsing fixes behind them."""

from typing import List, Optional
from unittest.mock import AsyncMock
from xml.etree import ElementTree as ET

import pytest

import app.services.core as core_module
import app.services.metadata as metadata_module
import app.services.newznab_core as newznab_core_module
from app.api import torznab
from app.models import EpisodeInfo, SearchResult
from app.services.anime_db import SeriesMatch
from app.services.core import CoreSearchService
from app.services.metadata import (
    MetadataResolver,
    MovieSearchContext,
    TvSearchContext,
)
from app.services.newznab_core import NewznabCoreService
from app.services.nyaa import NyaaClient
from app.services.release_matcher import release_matcher
from app.services.release_parser import release_parser
from app.services.strict_matching import names_exact_entry, names_exact_series
from tests.test_strict_matching import make_result

OFF_MONSTER = "Monogatari Series: Off & Monster Season"
OFF_MONSTER_RELEASE = (
    "[SubsPlease] Monogatari Series - Off & Monster Season - 08 (1080p) [1A56F9E4].mkv"
)
UNRELATED = [
    "[Erai-raws] Kekkon Yubiwa Monogatari II - 13 [1080p CR WEB-DL AVC AAC]",
    "[Grp] Kekkon Yubiwa Monogatari II - 08 [1080p]",
    "[ToonsHub] Puella Magi Madoka Magica the Movie Part III Rebellion (2013) "
    "1080p CR WEB-DL (Mahou Shoujo Madoka Magica: Hangyaku no Monogatari, Multi-Subs)",
]


def make_context(
    season: int, episode: int, absolute: Optional[int], **kwargs: object
) -> TvSearchContext:
    """Create a TV context for one show."""
    return TvSearchContext(
        tvdb_id=1,
        season=season,
        episode=episode,
        absolute_episode=absolute,
        search_titles=["Show Name"],
        returned_title="Show Name",
        **kwargs,
    )


class FakeNyaa(NyaaClient):
    """Build real queries but return canned results."""

    def __init__(self, titles: List[str]) -> None:
        super().__init__()
        self.titles = titles
        self.queries: List[str] = []

    async def search(self, query, limit=None, categories=None) -> List[SearchResult]:
        """Record the query."""
        self.queries.append(query)
        return [
            make_result(title).model_copy(update={"guid": title})
            for title in self.titles
        ]


async def run_search(
    monkeypatch: pytest.MonkeyPatch, context: TvSearchContext, titles: List[str]
) -> "tuple[List[str], List[str]]":
    """Run a TV search and return the queries and the matched source titles."""

    class Resolver:
        """Return the given context."""

        async def resolve_tv(self, *args, **kwargs) -> TvSearchContext:
            """Return the context."""
            return context

    nyaa = FakeNyaa(titles)
    monkeypatch.setattr(core_module, "metadata_resolver", Resolver())
    monkeypatch.setattr(core_module, "nyaa_client", nyaa)
    results, _ = await CoreSearchService().tv_search(
        1, context.season, context.episode, limit=100, categories=[5070]
    )
    return nyaa.queries, [result.original_title for result in results]


def test_episode_query_covers_season_and_absolute_names() -> None:
    """One query lists every numbering style, with one unquoted number group."""
    assert NyaaClient().build_episode_query(["Show Name"], 2, 1, 13) == (
        '("Show Name"|"Show Name") ("S02E01"|"S2 - 01"|"S02 - 01"'
        '|"2nd Season - 01"|"Season 2 - 01"|"- 13"|"S01E13") (1|13)'
    )
    assert NyaaClient().build_episode_query(["A", "B C"], 1, 5, 5) == (
        '("A"|"B C") ("S01E05"|"S1 - 05"|"S01 - 05"'
        '|"1st Season - 05"|"Season 1 - 05"|"- 05") 5'
    )
    assert NyaaClient().build_episode_query([" "], 1, 5) == ""


def test_entry_query_covers_subtitles_without_punctuation() -> None:
    """A raw scene name can omit the colon in the local title."""
    query = NyaaClient().build_entry_query(["Monogatari Series: Second Season"], 8)
    assert '"Monogatari Series Second Season"' in query


def test_dated_titles_identify_the_entry() -> None:
    """A year can separate identically named seasons or distinguish a remake."""
    title = "Kindaichi Shounen no Jikenbo Returns"
    dated = f"{title} (2015)"
    release = release_parser.parse(f"[Grp] {dated} - 08 [1080p]")
    assert names_exact_entry(release, [dated], 8)
    assert not names_exact_entry(release, [title], 8)
    assert not names_exact_entry(release, [f"{title} (2014)"], 8)
    remake = release_parser.parse("[Grp] Urusei Yatsura (2022) - 02 (1080p)")
    assert names_exact_series(remake, ["Urusei Yatsura (2022)"], [2])


@pytest.mark.parametrize("number", ["05.5", "06.5"])
def test_recap_is_not_an_integer_episode(number: str) -> None:
    """A fractional episode cannot be normalized as either integer."""
    result = make_result(f"[Grp] {OFF_MONSTER} - {number} (1080p)")
    assert release_parser.parse(result.title).is_fractional_episode
    context = make_context(6, 5, 73, entry_titles=[OFF_MONSTER], entry_episode=5)
    assert release_matcher.match_tv_entry(result, context) is None
    assert not release_parser.parse("Show.S01E05.1080p").is_fractional_episode


def test_fractional_episode_does_not_become_a_movie_or_newznab_hit() -> None:
    """Keep episode evidence even when no integer describes this release."""
    result = make_result("[Grp] Show Name S02E05.5 [1080p]")
    movie = MovieSearchContext(["Show Name"], "Show Name")
    assert release_matcher.match_movie(result, movie) is None
    assert not CoreSearchService()._is_single_movie(result)
    assert not NewznabCoreService()._filter_episode_mismatches([result], 2, 6)


@pytest.mark.asyncio
async def test_absolute_fallback_accepts_aliases_and_unmarked_numbers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Absolute releases keep their source names even without a dash."""
    valid = [
        "One Piece 1156 [1080p]",
        "Wan Piisu | One Piece - 1156 [1080p]",
        "One Piece (Dub) - 1156 [1080p]",
    ]
    nyaa = FakeNyaa([*valid, "One Piece Different Arc - 1156 [1080p]"])
    monkeypatch.setattr(core_module, "nyaa_client", nyaa)
    results = await CoreSearchService().generic_search("One Piece", 100, 22, 68)
    assert [result.title for result in results] == valid


@pytest.mark.asyncio
@pytest.mark.parametrize("absolute", [76, 8, None])
async def test_named_entry_uses_its_own_number(
    monkeypatch: pytest.MonkeyPatch, absolute: Optional[int]
) -> None:
    """Only the mapped name can use 08 when Sonarr counts the whole series."""
    context = TvSearchContext(
        tvdb_id=102261,
        season=6,
        episode=8,
        absolute_episode=absolute,
        search_titles=["Monogatari", OFF_MONSTER],
        returned_title="Monogatari",
        entry_titles=[OFF_MONSTER],
        entry_episode=8,
    )
    alternate = "[Erai-raws] Monogatari Series - Off and Monster Season - 08 [1080p]"
    queries, matched = await run_search(
        monkeypatch,
        context,
        [
            *UNRELATED,
            "[Grp] Monogatari - 08 [1080p]",
            "[Grp] Monogatari Series Second Season - 08 [1080p]",
            "[Grp] Monogatari Series - Off & Monster Season - 07 [1080p]",
            "[Grp] Monogatari Series - Off & Monster Season - 08 ~ 14 [1080p]",
            "[Grp] Monogatari Series - Off & Monster Season S02E08 [1080p]",
            OFF_MONSTER_RELEASE,
            alternate,
        ],
    )
    assert '"Monogatari Series - Off & Monster Season"' in queries[-1]
    assert '"- 08"' in queries[-1] and '"Monogatari"' not in queries[-1]
    assert sorted(matched) == sorted([OFF_MONSTER_RELEASE, alternate])


@pytest.mark.parametrize(
    "series,season,episode,absolute,entry,release,other",
    [
        (
            "Blue Exorcist",
            5,
            12,
            75,
            "Ao no Exorcist: Yosuga-hen",
            "Ao no Exorcist - Yosuga-hen",
            "Ao no Exorcist - Yuki no Hate-hen",
        ),
        (
            "Tales of Wedding Rings",
            2,
            13,
            25,
            "Kekkon Yubiwa Monogatari II",
            "Kekkon Yubiwa Monogatari II",
            "Kekkon Yubiwa Monogatari",
        ),
        (
            "Date A Live",
            5,
            12,
            60,
            "Date A Live V",
            "Date a Live V",
            "Date a Live IV",
        ),
        (
            "Bottom-tier Character Tomozaki",
            2,
            13,
            27,
            "Jaku-Chara Tomozaki-kun 2nd Stage",
            "Jaku-Chara Tomozaki-kun 2nd Stage",
            "Jaku-Chara Tomozaki-kun",
        ),
    ],
)
def test_named_season_releases_keep_sonarr_numbering(
    series: str,
    season: int,
    episode: int,
    absolute: int,
    entry: str,
    release: str,
    other: str,
) -> None:
    """Only the intended season can supply its own locally numbered episode."""
    context = TvSearchContext(
        tvdb_id=1,
        season=season,
        episode=episode,
        absolute_episode=absolute,
        search_titles=[series, entry],
        returned_title=series,
        entry_titles=[entry],
        entry_episode=episode,
    )
    source = f"[Grp] {release} - {episode:02d} [1080p]"
    matched = release_matcher.match_tv_entry(make_result(source), context)
    assert matched is not None and matched.original_title == source
    assert matched.title == (
        f"[Grp] {series} - S{season:02d}E{episode:02d} - {absolute} [1080p]"
    )
    wrong = make_result(f"[Grp] {other} - {episode:02d} [1080p]")
    assert release_matcher.match_tv_entry(wrong, context) is None


@pytest.mark.asyncio
async def test_cour_restart_does_not_replace_the_season_episode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An offset entry's episode 1 is season episode 13 under its full title."""
    context = make_context(
        2, 13, 1, entry_titles=["Show Name Season 2 Part 2"], entry_episode=1
    )
    correct = [
        "[Grp] Show Name S02E13 (1080p)",
        "[Grp] Show Name Season 2 Part 2 - 01 (1080p)",
    ]
    queries, matched = await run_search(
        monkeypatch,
        context,
        [*correct, "[Grp] Show Name S02E01 (1080p)", "[Grp] Show Name - 01 (1080p)"],
    )
    assert '"- 01"' in queries[-1]
    assert sorted(matched) == sorted(correct)


@pytest.mark.asyncio
async def test_anime_id_search_resolves_absolute_before_entry_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An anime ID query should return the original Sonarr numbers in RSS."""
    episode = EpisodeInfo(
        series_id=1,
        series_title="Monogatari",
        season_number=6,
        episode_number=8,
        absolute_episode_number=76,
    )
    sonarr = torznab.sonarr_client
    monkeypatch.setattr(sonarr, "is_configured", lambda: True)
    lookup = AsyncMock(return_value=episode)
    monkeypatch.setattr(sonarr, "get_episode_by_absolute_number", lookup)
    monkeypatch.setattr(
        sonarr, "get_episode_by_season_episode", AsyncMock(return_value=episode)
    )
    mapping = SeriesMatch(
        "Bakemonogatari",
        series_titles=["Bakemonogatari"],
        entry_titles=[OFF_MONSTER],
        entry_episode=8,
    )
    monkeypatch.setattr(metadata_module.anime_db, "get_series", lambda *_: mapping)
    monkeypatch.setattr(core_module, "nyaa_client", FakeNyaa([OFF_MONSTER_RELEASE]))
    response = await torznab.handle_tvsearch(102261, None, None, "76", 100, 0, [5070])
    lookup.assert_awaited_once_with(102261, 76)
    root = ET.fromstring(response.body)
    assert root.findtext(".//item/title") == (
        "[SubsPlease] Monogatari - S06E08 - 76 (1080p) [1A56F9E4].mkv"
    )


@pytest.mark.asyncio
async def test_generic_anime_episode_filters_other_series_and_seasons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A title fallback keeps the matching release raw for Sonarr to interpret."""
    entry = release_parser.parse(OFF_MONSTER_RELEASE)
    assert entry.episode_numbers == [8] and not entry.season_numbers
    nyaa = FakeNyaa(
        [
            *UNRELATED,
            "[Commie] Monogatari Series Second Season - 08 [3D6669E1].mkv",
            "[Grp] Monogatari Series - Off & Monster Season - 07 [1080p]",
            OFF_MONSTER_RELEASE,
        ]
    )
    monkeypatch.setattr(core_module, "nyaa_client", nyaa)
    results = await CoreSearchService().generic_search("Monogatari", 100, 6, 8, [5070])
    assert "Monogatari 08" in nyaa.queries
    assert [r.title for r in results] == [OFF_MONSTER_RELEASE]


@pytest.mark.asyncio
async def test_anime_text_search_checks_title_only_for_numbered_queries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sonarr's title-plus-number query must not match a shared word alone."""
    nyaa = FakeNyaa([*UNRELATED, OFF_MONSTER_RELEASE])
    monkeypatch.setattr(core_module, "nyaa_client", nyaa)
    service = CoreSearchService()
    results = await service.generic_search("Monogatari 08", 100, categories=[5070])
    assert [r.title for r in results] == [OFF_MONSTER_RELEASE]
    manual = await service.generic_search("Monogatari", 100, categories=[5070])
    assert len(manual) == len(nyaa.titles)


@pytest.mark.parametrize(
    "number,expected",
    [(1, "1st"), (2, "2nd"), (3, "3rd"), (4, "4th"), (11, "11th"), (23, "23rd")],
)
def test_season_ordinals(number: int, expected: str) -> None:
    """Season ordinals follow English rules."""
    assert NyaaClient()._ordinal(number) == expected


def test_title_groups_quote_all_or_no_terms() -> None:
    """Nyaa returns nothing for a group that is only partly quoted."""
    client = NyaaClient()
    assert client.build_combined_query(["Bleach", "Naruto Shippuuden"], [5]) == (
        '("Bleach"|"Naruto Shippuuden") 5'
    )
    assert client.build_combined_query(["Bleach", "Naruto"], [5]) == "(Bleach|Naruto) 5"


@pytest.mark.asyncio
async def test_season_releases_are_searched_and_matched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later season is searched by season number and by absolute number."""
    correct = ["[Grp] Show Name S2 - 01 (1080p)", "[Grp] Show Name - 13 (1080p)"]
    queries, matched = await run_search(
        monkeypatch,
        make_context(2, 1, 13, series_titles=["Series Name"]),
        [*correct, "[Grp] Show Name S2 - 02 (1080p)"],
    )
    assert '"S02E01"' in queries[0] and '"- 13"' in queries[0]
    assert '"Series Name"' in queries[0]
    assert queries[1:] == ['"Show Name" 13']
    assert sorted(matched) == sorted(correct)


@pytest.mark.asyncio
async def test_series_wide_absolute_can_equal_the_requested_episode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Some seasons keep the episode number of the entire series."""
    context = make_context(22, 1156, 1156, absolute_is_series_wide=True)
    release = "[Grp] Show Name - 1156 (1080p)"
    queries, matched = await run_search(monkeypatch, context, [release])
    assert '"- 1156"' in queries[0]
    assert matched == [release]


@pytest.mark.asyncio
async def test_restarted_number_is_not_searched_with_the_series_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A number that restarts each season would find episodes of season 1."""
    queries, _ = await run_search(
        monkeypatch, make_context(2, 1, 1, series_titles=["Series Name"]), []
    )
    assert '"S02E01"' in queries[0]
    assert '"- 01"' not in queries[0]


@pytest.mark.asyncio
async def test_unknown_absolute_number_searches_by_season_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without an absolute number, only releases that name the season match."""
    queries, matched = await run_search(
        monkeypatch,
        make_context(2, 1, None),
        ["[Grp] Show Name S02E01 (1080p)", "[Grp] Show Name - 01 (1080p)"],
    )
    assert len(queries) == 1
    assert matched == ["[Grp] Show Name S02E01 (1080p)"]


@pytest.mark.asyncio
async def test_live_action_search_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Live-action searches still use titles only."""
    queries, _ = await run_search(
        monkeypatch, make_context(1, 1, None, is_live_action=True), []
    )
    assert queries == ['"Show Name"']


@pytest.mark.asyncio
async def test_resolver_keeps_a_season_without_an_absolute_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later season that TheXEM does not map can still be searched."""

    class Db:
        """Return one local series."""

        def get_series(self, tvdb_id, season, episode) -> SeriesMatch:
            """Return the series."""
            return SeriesMatch("Show Name", series_titles=["Show Name"])

    async def no_absolute(*args) -> None:
        return None

    resolver = MetadataResolver()
    monkeypatch.setattr(metadata_module, "anime_db", Db())
    monkeypatch.setattr(resolver, "_absolute_episode", no_absolute)
    context = await resolver.resolve_tv(1, 2, 1)
    assert context is not None
    assert context.absolute_episode is None
    assert context.search_titles == context.series_titles == ["Show Name"]


@pytest.mark.asyncio
async def test_newznab_still_trusts_ids_without_an_absolute_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ID match with an unknown absolute number must not be filtered out."""
    release = make_result("Show.Name.E13.1080p.WEB.H264-GRP")

    class Resolver:
        """Return a context without an absolute number."""

        async def resolve_tv(self, *args) -> TvSearchContext:
            """Return the context."""
            return make_context(2, 1, None)

    async def structured_search(params, limit, categories) -> List[SearchResult]:
        return [release]

    service = NewznabCoreService()
    monkeypatch.setattr(newznab_core_module, "metadata_resolver", Resolver())
    monkeypatch.setattr(service, "structured_search", structured_search)
    assert await service.tv_search(1, 2, 1, 100) == [release]


@pytest.mark.parametrize(
    "title,year",
    [
        ("[Grp] Suzume (BD 1920x1080 HEVC)", None),
        ("[Grp] Suzume [1920×1080]", None),
        ("[Grp] Suzume (2022) (BD 1920x1080)", 2022),
        ("Blade 2049 (1920x1080)", 2049),
    ],
)
def test_picture_size_is_not_a_year(title: str, year: Optional[int]) -> None:
    """A picture size must not be read as a release year."""
    assert release_parser.parse(title).year == year


def test_movie_with_only_a_picture_size_is_kept() -> None:
    """A correct movie was rejected because 1920 is not its year."""
    context = MovieSearchContext(["Suzume"], "Suzume", 2022)
    result = make_result("[Grp] Suzume (BD 1920x1080 HEVC)")
    assert release_matcher.match_movie(result, context) is not None


def test_tilde_range_is_a_batch() -> None:
    """A whole season must not be returned as its first episode."""
    result = make_result("[Grp] Show Name Season 2 - 01 ~ 12 [1080p]")
    assert release_matcher.match_tv(result, make_context(2, 1, 13)) is None


@pytest.mark.parametrize(
    "release,exact",
    [
        ("[HorribleSubs] Kimetsu no Yaiba - 07 [1080p].mkv", True),
        ("[KaiDubs] Demon Slayer (Kimetsu no Yaiba) - 07 [1080p]", True),
        ("Demon.Slayer.Kimetsu.no.Yaiba.S01E07.1080p.WEB.H264-GRP", True),
        ("[Grp] Kimetsu no Yaiba (2019) - 07 [1080p]", True),
        ("[Grp] Kimetsu no Yaiba S2 - 07 (1080p)", True),
        ("[SubsPlease] Kimetsu no Yaiba - Yuukaku-hen - 07 (1080p)", False),
        ("[NC-Raws] 鬼灭之刃 游郭篇 / Kimetsu no Yaiba: Yuukaku-hen - 07 [MKV]", False),
        ("[Grp] Kimetsu no Yaiba Cour 2 - 07 (1080p)", False),
        ("[Grp] Demon Slayer Swordsmith Village Arc S01E07 1080p", False),
    ],
)
def test_exact_series_name(release: str, exact: bool) -> None:
    """Arcs and spin-offs that restart their numbers are told apart."""
    titles = ["Demon Slayer: Kimetsu no Yaiba", "Kimetsu no Yaiba"]
    parsed = release_parser.parse(release)
    assert names_exact_series(parsed, titles, [7]) == exact
