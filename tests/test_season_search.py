"""Coverage for season-numbered Nyaa searches and the parsing fixes behind them."""

from typing import List, Optional

import pytest

import app.services.core as core_module
import app.services.metadata as metadata_module
import app.services.newznab_core as newznab_core_module
from app.models import SearchResult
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
from app.services.strict_matching import names_exact_series
from tests.test_strict_matching import make_result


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
