"""Coverage for Torznab searches that name a season but no episode."""

from datetime import datetime, timezone
from typing import Dict, List, Optional
from xml.etree import ElementTree as ET

import pytest

import app.services.season_search as season_module
from app.api import torznab
from app.models import SearchResult
from app.services.anime_db import SeriesMatch
from app.services.metadata import TvSearchContext
from app.services.nyaa import NyaaClient
from tests.test_strict_matching import make_result

SECOND_SEASON = "Monogatari Series: Second Season"
LOOP = (
    "7th Time Loop: The Villainess Enjoys a Carefree Life Married to Her Worst Enemy!"
)
LOOP_ROMAJI = (
    "Loop 7-kaime no Akuyaku Reijou wa, Moto Tekikoku de Jiyuu Kimama na "
    "Hanayome Seikatsu wo Mankitsu suru"
)
TORZNAB = "{http://torznab.com/schemas/2015/feed}attr"


def make_season(
    title: str,
    season: int,
    count: int,
    before: int = 0,
    entry: Optional[str] = None,
    aliases: Optional[List[str]] = None,
    years: Optional[List[int]] = None,
) -> List[TvSearchContext]:
    """Create one context per episode, as Sonarr's episode list gives them."""
    entries = [entry] if entry else []
    return [
        TvSearchContext(
            tvdb_id=1,
            season=season,
            episode=episode,
            absolute_episode=before + episode,
            search_titles=[title, *entries, *(aliases or [])],
            returned_title=title,
            entry_titles=entries,
            entry_episode=episode if entry else None,
            absolute_is_series_wide=True,
            first_season_years=years or [],
        )
        for episode in range(1, count + 1)
    ]


class FakeNyaa(NyaaClient):
    """Build real queries but return canned results."""

    def __init__(self, releases: List[SearchResult]) -> None:
        super().__init__()
        self.releases = releases
        self.queries: List[str] = []

    async def search(self, query, limit=None, categories=None) -> List[SearchResult]:
        """Record the query."""
        self.queries.append(query)
        return self.releases


def release(title: str, year: int = 2026, seeders: int = 0) -> SearchResult:
    """Create a release with a unique GUID."""
    return make_result(title).model_copy(
        update={
            "guid": title,
            "seeders": seeders,
            "pub_date": datetime(year, 1, 1, tzinfo=timezone.utc),
        }
    )


def install(
    monkeypatch: pytest.MonkeyPatch,
    contexts: List[TvSearchContext],
    releases: List[SearchResult],
    local: Optional[SeriesMatch] = None,
) -> FakeNyaa:
    """Replace Nyaa, the resolver, and the local titles."""

    class Resolver:
        """Return the given season."""

        async def resolve_season(self, tvdb_id, season) -> List[TvSearchContext]:
            """Return the contexts."""
            return contexts

    nyaa = FakeNyaa(releases)
    monkeypatch.setattr(season_module, "metadata_resolver", Resolver())
    monkeypatch.setattr(season_module, "nyaa_client", nyaa)
    monkeypatch.setattr(season_module.anime_db, "get_series", lambda *_: local)
    return nyaa


async def request(
    tvdb_id: Optional[int] = 1,
    season: int = 1,
    query: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    categories: Optional[List[int]] = None,
) -> ET.Element:
    """Send a season request and return the parsed RSS."""
    response = await torznab.handle_tvsearch(
        tvdb_id, season, None, query, limit, offset, categories or [5070]
    )
    return ET.fromstring(response.body)


def by_source(root: ET.Element) -> Dict[str, str]:
    """Map each GUID, which is the source title, to its returned title."""
    return {i.findtext("guid"): i.findtext("title") for i in root.iter("item")}


@pytest.mark.asyncio
async def test_named_season_uses_the_entry_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Number 16 under the season's name is E16, not absolute 16 (E01)."""
    named = "[Commie] Monogatari Series Second Season - 16 [3D6669E1].mkv"
    wrong = [
        "[Grp] Monogatari Series - Off & Monster Season - 08 [1080p]",
        "[Grp] Monogatari Series - Off & Monster Season S03E08 [1080p]",
        "[Grp] Kekkon Yubiwa Monogatari S03E02 [1080p]",
        "[Grp] Monogatari Series Second Season - 01 ~ 26 [1080p]",
        "[Grp] Monogatari Series Second Season [BD 1080p]",
        "[Grp] Monogatari - 08 [1080p]",
    ]
    nyaa = install(
        monkeypatch,
        make_season("Monogatari", 3, 26, before=15, entry=SECOND_SEASON),
        [release(title) for title in [named, *wrong]],
    )
    root = await request(season=3)
    assert by_source(root) == {
        named: "[Commie] Monogatari - S03E16 - 31 [3D6669E1].mkv"
    }
    assert any('"Monogatari Series Second Season"' in q for q in nyaa.queries)
    attrs = {a.get("name"): a.get("value") for a in root.iter(TORZNAB)}
    assert attrs["season"] == "3" and attrs["tvdbid"] == "1"
    assert "episode" not in attrs


@pytest.mark.asyncio
async def test_unproven_low_number_under_a_season_name_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a mapped number, 16 could be E16 or absolute 16."""
    contexts = make_season("Monogatari", 3, 26, before=15, entry=SECOND_SEASON)
    for context in contexts:
        context.entry_episode = None
    absolute = "[Grp] Monogatari Series Second Season - 30 [1080p]"
    install(
        monkeypatch,
        contexts,
        [
            release("[Grp] Monogatari Series Second Season - 16 [1080p]"),
            release(absolute),
        ],
    )
    assert list(by_source(await request(season=3))) == [absolute]


@pytest.mark.asyncio
async def test_remake_season_rejects_other_adaptation_and_seasons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 1981 series and season 2 share the remake's name and numbers."""
    correct = [
        "[SubsPlease] Urusei Yatsura (2022) - 02 (1080p) [AAAAAAAA].mkv",
        "[Grp] Urusei Yatsura (2022) - S01E03 [1080p]",
    ]
    wrong = [
        release("[Grp] Urusei Yatsura (1981) - 02 [480p]"),
        release("[Grp] Urusei Yatsura - 04 [480p]", year=2018),
        release("[SubsPlease] Urusei Yatsura (2022) - 24 (1080p)"),
        release("[Grp] Urusei Yatsura (2022) 2nd Season - 01 [1080p]"),
        release("[Grp] Urusei Yatsura (2022) S01E01-E12 [1080p]"),
        release("[Grp] Urusei Yatsura (2022) - 01 - 12 [1080p]"),
        release("[Grp] Urusei Yatsura (2022) OVA - 01 [1080p]"),
    ]
    install(
        monkeypatch,
        make_season(
            "Urusei Yatsura (2022)", 1, 23, aliases=["Urusei Yatsura"], years=[2022]
        ),
        [release(title) for title in correct] + wrong,
    )
    matched = by_source(await request())
    assert sorted(matched) == sorted(correct)
    assert "S01E02" in matched[correct[0]] and "S01E03" in matched[correct[1]]


@pytest.mark.asyncio
async def test_title_with_a_number_is_not_an_episode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 7 in the title must not become episode 7."""
    correct = {
        f"[SubsPlease] {LOOP_ROMAJI} - 02 (1080p) [AAAAAAAA].mkv": "S01E02",
        "7th.Time.Loop.The.Villainess.Enjoys.a.Carefree.Life.Married.to.Her."
        "Worst.Enemy.S01E05.1080p.WEB.H264-GRP": "S01E05",
    }
    install(
        monkeypatch,
        make_season(LOOP, 1, 12, aliases=[LOOP_ROMAJI]),
        [release(t) for t in [*correct, f"[Grp] {LOOP_ROMAJI} [1080p]"]],
    )
    matched = by_source(await request())
    assert set(matched) == set(correct)
    for source, number in correct.items():
        assert number in matched[source]


@pytest.mark.asyncio
async def test_explicit_season_number_wins_over_the_absolute_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S02E13 is episode 13, although episode 1 has absolute number 13."""
    correct = {
        "[Grp] Show Name S02E13 [1080p]": "S02E13",
        "[Grp] Show Name - 13 [1080p]": "S02E01",
        "[Grp] Show Name S2 - 30 [1080p]": "S02E18",
    }
    install(
        monkeypatch,
        make_season("Show Name", 2, 24, before=12),
        [
            release(t)
            for t in [
                *correct,
                "[Grp] Show Name S03E13 [1080p]",
                "[Grp] Show Name - 05 [1080p]",
                "[Grp] Show Name Season 2 Part 2 - 01 [1080p]",
            ]
        ],
    )
    matched = by_source(await request(season=2))
    assert set(matched) == set(correct)
    for source, number in correct.items():
        assert number in matched[source]


@pytest.mark.asyncio
async def test_pages_cover_every_episode_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """Popular episodes must not push others off page one; pages do not overlap."""
    releases = [
        release(f"[G{group}] Show Name - {ep:02d} [1080p]", seeders=100 * ep + group)
        for ep in range(1, 13)
        for group in range(12)
    ]
    install(monkeypatch, make_season("Show Name", 1, 12), releases)
    first = by_source(await request(limit=100))
    second = by_source(await request(limit=100, offset=100))
    assert len(first) == 100 and len(second) == 44
    assert not set(first) & set(second)
    assert {t.split("S01E")[1][:2] for t in list(first.values())[:12]} == {
        f"{ep:02d}" for ep in range(1, 13)
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 12, 26, 200, 1000])
async def test_query_count_and_length_are_bounded(
    monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    """Even when every page is full, the request count does not follow the season."""
    noise = [release(f"[Grp] Other {n} - 01 [1080p]") for n in range(75)]
    nyaa = install(
        monkeypatch,
        make_season("Show Name", 2, count, before=12, entry="Show Name: Next"),
        noise,
    )
    await request(season=2)
    assert len(nyaa.queries) <= season_module.MAX_SEASON_QUERIES
    assert max(len(nyaa._build_rss_url(q, "1_2", "0")) for q in nyaa.queries) < 8000


@pytest.mark.asyncio
async def test_full_page_is_repeated_only_for_missing_episodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second query names the episode that the first page left out."""
    releases = [
        release(f"[G{group}] Show Name - {ep:02d} [1080p]")
        for ep in range(2, 13)
        for group in range(7)
    ]
    nyaa = install(monkeypatch, make_season("Show Name", 1, 12), releases)
    await request()
    assert '"S01E01"' in nyaa.queries[1] and '"S01E02"' not in nyaa.queries[1]


@pytest.mark.asyncio
async def test_later_seasons_cannot_fill_the_first_season_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full page of dated sequels triggers one more specific query."""
    noise = [release(f"[G{n}] One Punch Man (2025) - 05 [1080p]") for n in range(75)]
    valid = "[HorribleSubs] One-Punch Man - 05 [1080p].mkv"
    contexts = make_season("One-Punch Man", 1, 12, years=[2015])
    nyaa = install(monkeypatch, contexts, noise)

    async def search(
        query: str, limit: int, categories: List[int]
    ) -> List[SearchResult]:
        nyaa.queries.append(query)
        return [release(valid)] if '"One-Punch Man - 05"' in query else noise

    monkeypatch.setattr(nyaa, "search", search)
    assert list(by_source(await request())) == [valid]
    assert len(nyaa.queries) == 2


def test_season_query_fits_the_feed_with_long_aliases() -> None:
    """Long names and punctuation variants must leave room for the episode list."""
    numbers = list(range(1, 14))
    query = NyaaClient().build_season_query([LOOP, LOOP_ROMAJI], 1, numbers, numbers)
    assert len(query) < 1024
    for number in numbers:
        assert f'"S01E{number:02d}"' in query
        assert f'"- {number:02d}"' in query


@pytest.mark.asyncio
async def test_full_page_retries_only_the_episode_without_seeders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Newer releases may leave an old episode with no seeded alternatives."""
    releases = [release(f"[G{n}] Show Name - 02 [1080p]", seeders=5) for n in range(74)]
    releases.append(release("[Other] Show Name - 01 [480p]"))
    nyaa = install(monkeypatch, make_season("Show Name", 1, 2), releases)
    await request()
    assert len(nyaa.queries) == 2
    assert '"S01E01"' in nyaa.queries[1] and '"S01E02"' not in nyaa.queries[1]


@pytest.mark.asyncio
async def test_without_sonarr_only_named_seasons_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local titles cannot prove which season a plain number belongs to."""
    correct = "[Grp] Show Name S02E03 [1080p]"
    install(
        monkeypatch,
        [],
        [release(correct), release("[Grp] Show Name - 03 [1080p]")],
        SeriesMatch("Show Name", series_titles=["Show Name"]),
    )
    assert by_source(await request(season=2)) == {
        correct: "[Grp] Show Name - S02E03 - [1080p]"
    }


@pytest.mark.asyncio
async def test_unknown_series_makes_no_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """No titles, specials, and unsupported categories stay empty."""
    nyaa = install(monkeypatch, [], [release("[Grp] Show Name S01E01")])
    assert not by_source(await request())
    assert not by_source(await request(season=0))
    assert not by_source(await request(query="Show Name", categories=[100041]))
    assert nyaa.queries == []


@pytest.mark.asyncio
async def test_title_search_keeps_source_titles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A title search returns raw names, and plain numbers only for season 1."""
    plain, first, second = (
        "[Grp] Show Name - 03 [1080p]",
        "[Grp] Show Name S01E04 [1080p]",
        "[Grp] Show Name S02E04 [1080p]",
    )
    other = "[Grp] Show Name Spinoff - 03 [1080p]"
    install(monkeypatch, [], [release(t) for t in (plain, first, second, other)])
    root = await request(tvdb_id=None, query="Show Name")
    assert by_source(root) == {plain: plain, first: first}
    names = {a.get("name") for a in root.iter(TORZNAB)}
    assert not names & {"season", "episode", "tvdbid"}
    root = await request(tvdb_id=None, season=2, query="Show Name")
    assert by_source(root) == {second: second}
