"""Replay releases of later seasons that were returned as first-season episodes."""

from typing import Dict, List, Optional
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.models import SearchResult
from app.services import core, metadata, newznab_core, season_search
from app.services.anime_db import AnimeDatabase, AnimeEntry
from app.services.metadata import TvSearchContext
from app.services.release_matcher import release_matcher
from app.services.release_parser import release_parser
from app.services.sonarr import SonarrClient
from app.services.strict_matching import is_later_sequel, names_later_sequel
from tests.test_newznab_flow import make_provider
from tests.test_season_search import FakeNyaa
from tests.test_strict_matching import make_result

TVDB = 1
SHOW = "Is It Wrong to Try to Pick Up Girls in a Dungeon?"
ROMAJI = "Dungeon ni Deai wo Motomeru no wa Machigatteiru Darou ka"
DOTTED = ROMAJI.replace(" ", ".")

# Source release titles and CRCs from the reported searches, episodes 4 to 8.
THIRD_SEASON = {
    4: "24DE7340",
    5: "15B2DA19",
    6: "41008C3E",
    7: "FEB84F59",
    8: "23BB75EF",
}
SECOND_SEASON = {
    4: "C8011149",
    5: "65D4E58E",
    6: "1CA3AFD9",
    7: "257989E3",
    8: "C71CC0CC",
}
FIRST = f"[sam] {ROMAJI} - 04 [BD 1080p FLAC] [017AA236]"


def sequels(episode: int) -> List[str]:
    """Return the dotted and spaced source titles of both wrong seasons."""
    third, second = THIRD_SEASON[episode], SECOND_SEASON[episode]
    return [
        f"[sam].{DOTTED}.III-{episode:02d}v2.[BD.1080p.FLAC].[{third}]",
        f"[sam] {ROMAJI} III - {episode:02d}v2 [BD 1080p FLAC] [{third}]",
        f"[sam].{DOTTED}.II-{episode:02d}.[BD.1080p.FLAC].[{second}]",
        f"[sam] {ROMAJI} II - {episode:02d} [BD 1080p FLAC] [{second}]",
    ]


def entry(kind: str, season: int, suffix: str, count: int, year: int) -> AnimeEntry:
    """Create one local database entry of the series."""
    return AnimeEntry(
        kind=kind,
        tvdb_id=TVDB,
        season=season,
        offset=0,
        movie_ids=(),
        imdb_ids=(),
        slug="",
        title=f"{ROMAJI}{suffix}",
        english=f"{SHOW}{suffix}",
        episodes=count,
        year=year,
    )


@pytest.fixture
def show(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve the series from Sonarr and the local database without a network."""
    client = SonarrClient()
    client.configure("http://sonarr.test", "key")
    client._series_cache.put(
        TVDB,
        {
            "id": 86,
            "title": SHOW,
            "year": 2015,
            "alternateTitles": [{"title": "DanMachi", "sceneSeasonNumber": -1}],
        },
    )
    offsets = {0: None, 1: 0, 2: 13, 3: 25}
    client._episodes_cache.put(
        86,
        [
            {
                "seriesId": 86,
                "seasonNumber": season,
                "episodeNumber": number,
                "absoluteEpisodeNumber": None if offset is None else number + offset,
            }
            for season, offset in offsets.items()
            for number in range(1, 13)
        ],
    )
    database = AnimeDatabase()
    database._index(
        [
            entry("TV", 1, "", 13, 2015),
            entry("OVA", 0, " OVA", 1, 2016),
            entry("TV", 2, " II", 12, 2019),
            entry("TV", 3, " III", 12, 2020),
        ]
    )
    monkeypatch.setattr(metadata, "sonarr_client", client)
    monkeypatch.setattr(metadata, "anime_db", database)
    monkeypatch.setattr(newznab_core, "sonarr_client", client)


async def search(
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    season: int,
    episode: int,
    releases: List[str],
) -> Dict[str, str]:
    """Run one complete episode search and map source titles to returned titles."""
    if source == "torznab":
        nyaa = FakeNyaa(releases)
        monkeypatch.setattr(core, "nyaa_client", nyaa)
        monkeypatch.setattr(season_search, "nyaa_client", nyaa)
        results, _ = await core.CoreSearchService().tv_search(
            TVDB, season, episode, 100, [5070]
        )
    else:
        items = [
            make_result(title).model_copy(update={"guid": title}) for title in releases
        ]
        monkeypatch.setattr(
            newznab_core, "configured_newznab_providers", lambda: [make_provider()]
        )
        monkeypatch.setattr(
            newznab_core.newznab_client, "search", AsyncMock(return_value=items)
        )
        results = await newznab_core.NewznabCoreService().tv_search(
            TVDB, season, episode, 100, [5070]
        )
    return {result.original_title or result.title: result.title for result in results}


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["newznab", "torznab"])
@pytest.mark.parametrize("episode", range(4, 9))
async def test_later_seasons_are_never_returned_as_season_one(
    monkeypatch: pytest.MonkeyPatch, show: None, source: str, episode: int
) -> None:
    """Every reported release is dropped, and the real season 1 release is kept."""
    good = f"[sam] {ROMAJI} - {episode:02d} [BD 1080p FLAC] [017AA236]"
    earlier = [
        "Is.It.Wrong.To.Try.To.Pick.Up.Girls.In.A.Dungeon."
        f"II.E{episode:02d}.1080p.WEB.x264.1-URANiME-Obfuscated",
        f"[Erai-raws] danmachi5 - {episode:02d} [1080p][HEVC][EAC3][252D6752]",
    ]
    found = await search(
        monkeypatch, source, 1, episode, [*sequels(episode), *earlier, good]
    )
    assert found == {
        good: f"[sam] {SHOW} - S01E{episode:02d} - {episode} "
        "[BD 1080p FLAC] [017AA236]"
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["newznab", "torznab"])
async def test_correct_later_season_is_returned(
    monkeypatch: pytest.MonkeyPatch, show: None, source: str
) -> None:
    """Names of season 3 are S03E04, and only S03E04."""
    dotted, spaced, *second = sequels(4)
    found = await search(monkeypatch, source, 3, 4, [dotted, spaced, *second, FIRST])
    assert set(found) == {dotted, spaced}
    assert all("S03E04v2" in title for title in found.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["newznab", "torznab"])
async def test_season_packs_are_not_the_requested_special(
    monkeypatch: pytest.MonkeyPatch, show: None, source: str
) -> None:
    """A season pack with an OVA, or a sequel's OVA, is not special 1."""
    good = f"[sam] {ROMAJI} OVA [BD 1080p FLAC]"
    wrong = [
        f"[sam] {ROMAJI} II + OVA [BD 1080p FLAC]",
        f"[sam].{DOTTED}.III.+.OVA.[BD.1080p.FLAC]",
        f"[sam] {ROMAJI} + OVA [BD 1080p FLAC]",
        f"[sam] {ROMAJI} II OVA [BD 1080p FLAC]",
    ]
    assert set(await search(monkeypatch, source, 0, 1, [*wrong, good])) == {good}


def match(
    release: str, titles: List[str], season: int = 1, **values: object
) -> Optional[SearchResult]:
    """Match a release against episode 4 of a season."""
    context = TvSearchContext(
        tvdb_id=TVDB,
        season=season,
        episode=4,
        absolute_episode=4,
        search_titles=titles,
        returned_title=titles[0],
        **values,
    )
    return release_matcher.match_tv(make_result(release), context)


@pytest.mark.parametrize(
    "name",
    [
        "Show Name III-04v2 [1080p]",
        "Show.Name.III-04v2.1080p.BluRay",
        "Show Name III - E04 [1080p]",
        "Show Name III \u2013 04 [1080p]",
        "Show Name III #04 [1080p]",
        "Show Name III 04 1080p BluRay",
        "Show Name \u2162 - 04 [1080p]",
        "[Show Name III][04][1080p]",
        "[Show Name 3][04][1080p]",
        "Show Name 3 \u2013 04 [1080p]",
        "Show Name IV: Some Arc - 04 [1080p]",
        "Show Name IV Some Arc-04 [1080p]",
        "Show Name V: Some Arc-hen - 04 [1080p]",
        "Show Name 2: Some Arc - 04 [1080p]",
        "Show.Name.Second.Season-04.[1080p]",
        "Show.Name.3rd.Season-04v2.[1080p]",
    ],
)
def test_sequel_marker_survives_punctuation(name: str) -> None:
    """The separators around a sequel marker do not hide it."""
    assert match(f"[Grp] {name}", ["Show Name"]) is None


@pytest.mark.parametrize(
    "titles,name",
    [
        (["Show Name"], "Show Name-04v2 [1080p]"),
        (["Show Name"], "Show.Name-04.[1080p]"),
        (["Show Name"], "[Show Name][04][1080p]"),
        (["Show Name"], "Show Name Part II-04 [1080p]"),
        (["Show Name"], "Show Name I-04 [1080p]"),
        (["Show Name"], "Show Name - 04 - Chapter II [1080p]"),
        (["Show Name"], "Show Name - S01E04 (Show Name II - 02) [1080p]"),
        (["Show Name"], "Show Name x Other Name - 04 [1080p]"),
        # The numeral belongs to the requested title.
        (["Show Name II"], "Show.Name.II-04v2.[1080p]"),
        (["Show Name III", "Show Name"], "Show Name III-04 [1080p]"),
        (["Show Name", "Show Name II: Arc"], "Show Name II: Arc-04 [1080p]"),
        (["Show Name", "Show Name II"], "Show Name II-04 | Alias [1080p]"),
        (["Show Name", "Show Name II"], "Show Name II | Alias-04 [1080p]"),
        (["Final Saga VII: Crisis"], "Final.Saga.VII.Crisis-04.[1080p]"),
        (["Show Name 2"], "[Show Name 2][04][1080p]"),
    ],
)
def test_correct_and_roman_numeral_titles_still_match(
    titles: List[str], name: str
) -> None:
    """A numeral in the title, or elsewhere, is not a sequel marker."""
    found = match(f"[Grp] {name}", titles)
    assert found and "S01E04" in found.title


@pytest.mark.parametrize(
    "name", ["Show.Name.2nd.Season-04.[1080p]", "Show Name 2nd Season - 04 [1080p]"]
)
def test_season_in_the_entry_name_is_not_a_conflict(name: str) -> None:
    """TVDB can count an entry named "2nd Season" as part of season 1."""
    entry_titles = ["Show Name 2nd Season"]
    titles = [*entry_titles, "Show Name"]
    assert match(f"[Grp] {name}", titles, entry_titles=entry_titles)
    assert match(f"[Grp] {name}", ["Show Name"]) is None


@pytest.mark.parametrize("numeral,season", [("II", 2), ("III", 3), ("III", 4)])
def test_marker_up_to_the_requested_season_is_kept(numeral: str, season: int) -> None:
    """Only a marker above the requested season contradicts it."""
    parsed = release_parser.parse(f"[Grp] Show.Name.{numeral}-04v2.[1080p]")
    assert not names_later_sequel(parsed, ["Show Name"], season)
    assert names_later_sequel(parsed, ["Show Name"], 1)
    assert not is_later_sequel(f"Show Name {numeral}", ["Show Name"], season)


@pytest.mark.parametrize(
    "name,sequel",
    [
        ("Show.Name.III.1080p.BluRay-GRP", True),
        ("Show Name III: Some Arc [1080p]", True),
        ("Show.Name.1080p.BluRay-GRP", False),
        ("Show Name 01-12 [1080p]", False),
        ("Show Name 02-12 [1080p]", False),
        ("Show Name + II + III [1080p]", False),
    ],
)
def test_sequel_packs_without_an_episode_number(name: str, sequel: bool) -> None:
    """Season packs follow the same rule in season-only searches."""
    parsed = release_parser.parse(f"[Grp] {name}")
    assert names_later_sequel(parsed, ["Show Name"], 1) == sequel


@pytest.mark.parametrize(
    "release,entry_titles,kept",
    [
        ("Show Name II OVA [1080p]", ["Show Name II OVA"], True),
        ("Show Name II OVA [1080p]", ["Show Name: Beach Trip"], True),
        ("Show Name II OVA [1080p]", [], True),
        ("Show Name II OVA [1080p]", ["Show Name OVA"], False),
        ("Show Name + Special [1080p]", ["Show Name + Special"], True),
    ],
)
def test_sequel_special_needs_a_contradicting_entry(
    release: str, entry_titles: List[str], kept: bool
) -> None:
    """A sequel's OVA is dropped only if the special belongs to the first run."""
    titles = ["Show Name", *entry_titles]
    found = match(
        f"[Grp] {release}", titles, 0, is_special=True, entry_titles=entry_titles
    )
    assert (found is not None) == kept


@pytest.mark.asyncio
async def test_newznab_title_search_drops_sequels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A title request with a season and episode uses the same rule."""
    good = make_result(FIRST)
    wrong = [make_result(title) for title in sequels(4)]
    monkeypatch.setattr(
        newznab_core, "configured_newznab_providers", lambda: [make_provider()]
    )
    service = newznab_core.NewznabCoreService()
    monkeypatch.setattr(
        newznab_core.newznab_client, "search", AsyncMock(return_value=[*wrong, good])
    )
    monkeypatch.setattr(service, "_dedupe_key", lambda result: result.title)
    for query in (ROMAJI, f"{ROMAJI} 04"):
        found = await service.generic_search(query, 100, season=1, episode=4)
        assert [result.original_title or result.title for result in found] == [FIRST]


@pytest.mark.asyncio
async def test_newznab_searches_the_season_name(
    monkeypatch: pytest.MonkeyPatch, show: None
) -> None:
    """An ID search miss also queries the season's own name and number."""
    spaced = sequels(4)[1]
    queries: List[Optional[str]] = []

    async def fake_search(
        provider: object, params: Dict[str, object], **kwargs: object
    ) -> List[SearchResult]:
        queries.append(params.get("q"))
        found = params.get("q") == f"{ROMAJI} III 04"
        return [make_result(spaced)] if found else []

    monkeypatch.setattr(
        newznab_core, "configured_newznab_providers", lambda: [make_provider()]
    )
    monkeypatch.setattr(newznab_core.newznab_client, "search", fake_search)
    results = await newznab_core.NewznabCoreService().tv_search(TVDB, 3, 4, 100)
    assert [result.original_title for result in results] == [spaced]
    assert "S03E04v2" in results[0].title
    assert len(queries) <= 1 + settings.NEWZNAB_MAX_QUERY_VARIANTS


def second_season_context(**values: object) -> TvSearchContext:
    """Create S02E01 with absolute number 13, in a season of 13 episodes."""
    fields = {
        "tvdb_id": TVDB,
        "season": 2,
        "episode": 1,
        "absolute_episode": 13,
        "search_titles": ["Show Name"],
        "returned_title": "Show Name",
        "known_episodes": frozenset(
            (season, n)
            for season, count in [(1, 12), (2, 13)]
            for n in range(1, count + 1)
        ),
        "absolute_is_series_wide": True,
    }
    return TvSearchContext(**{**fields, **values})


@pytest.mark.parametrize(
    "name,kept",
    [
        ("Show.Name.S02E13.1080p.BluRay", False),
        ("Show Name S2 - 13 [1080p]", False),
        ("Show Name 2nd Season - 13 [1080p]", False),
        ("Show Name Season 2 - 13v2 [1080p]", False),
        ("Show Name 2nd Season - episode 13 english sub", False),
        ("Show Name - 13 [1080p]", True),
        ("Show.Name.S02E01.1080p.BluRay", True),
        ("Show Name - S02E01 - 13 [1080p]", True),
        # Season 1 has no episode 13, so this is an absolute number.
        ("Show.Name.S01E13.1080p.BluRay", True),
    ],
)
def test_number_of_another_known_episode_is_not_absolute(name: str, kept: bool) -> None:
    """S02E13 exists, so it is not S02E01 with absolute number 13."""
    context = second_season_context()
    result = make_result(f"[Grp] {name}")
    assert (release_matcher.match_tv(result, context) is not None) == kept


def test_absolute_number_past_the_season_still_matches() -> None:
    """Without an S02E13 in Sonarr, the number can only be absolute."""
    context = second_season_context(known_episodes=frozenset({(2, 1), (2, 2)}))
    result = make_result("Show.Name.S02E13.1080p.BluRay-GRP")
    assert release_matcher.match_tv(result, context)
    adjacent = second_season_context(
        season=23,
        episode=1,
        absolute_episode=1156,
        known_episodes=frozenset({(22, 71), (23, 1)}),
    )
    result = make_result("Show.Name.S22E71 - 1156 [1080p]")
    assert release_matcher.match_tv(result, adjacent)


@pytest.mark.parametrize(
    "name,kept",
    [
        ("Show Name XX - 04 [1080p]", False),
        ("Show.Name.XX-04v2.[1080p]", False),
        ("Show Name 4th Stage Ep04 [1080p]", False),
        ("[Show Name XX][04][1080p]", False),
        ("Show Name XX | Other Alias - 04 [1080p]", False),
        ("Show Name - 04 [1080p]", True),
        ("Show Name | Show Alias - 04 [1080p]", True),
        ("Show Name - 04 - Show Name XX [1080p]", True),
    ],
)
def test_title_of_another_season_is_rejected(name: str, kept: bool) -> None:
    """A sequel with its own name needs no number to be recognized."""
    found = match(
        f"[Grp] {name}",
        ["Show Name"],
        other_season_titles=["Show Name XX", "Show Name Fourth Stage"],
    )
    assert (found is not None) == kept


def test_database_separates_titles_of_other_seasons() -> None:
    """First-season titles name the whole series, so they are never excluded."""
    database = AnimeDatabase()
    database._index(
        [
            entry("TV", 1, "", 12, 2015),
            entry("TV", 2, " XX", 12, 2019),
            entry("TV", 3, " San", 12, 2020),
        ]
    )
    expected = {1: [" XX", " San"], 2: [" San"], 3: [" XX"]}
    for season, suffixes in expected.items():
        found = database.get_series(TVDB, season, 4)
        assert found is not None
        assert found.other_season_titles == [
            f"{title}{suffix}" for suffix in suffixes for title in (ROMAJI, SHOW)
        ]


@pytest.mark.asyncio
async def test_newznab_restarted_number_needs_the_season_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Number 4 from TheXEM is season 1 under the series title."""
    context = second_season_context(
        episode=4,
        absolute_episode=4,
        absolute_is_series_wide=False,
        entry_titles=["Show Name XX"],
        entry_episode=4,
    )
    good = make_result("[Grp] Show Name XX - 04 [1080p]")
    wrong = make_result("[Grp] Show Name - 04 [1080p]")
    found = newznab_core.NewznabCoreService()._match_tv_results([good, wrong], context)
    assert [result.original_title for result in found] == [good.title]
    assert "S02E04" in found[0].title
