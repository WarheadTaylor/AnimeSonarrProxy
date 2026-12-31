"""Season-only Nyaa searches that return single episodes of one season."""

import logging
import re
from collections import deque
from dataclasses import dataclass, replace
from typing import Deque, Dict, List, Optional, Set, Tuple

from app.models import SearchResult
from app.services.anime_db import anime_db
from app.services.metadata import (
    MAX_SEASONAL_EPISODE,
    TvSearchContext,
    metadata_resolver,
)
from app.services.nyaa import (
    TORZNAB_CATEGORY_ANIME,
    TORZNAB_CATEGORY_LIVE_ACTION_ENGLISH,
    nyaa_client,
)
from app.services.release_matcher import release_matcher
from app.services.release_parser import release_parser
from app.services.strict_matching import has_exact_title, is_later_sequel, names_extra

logger = logging.getLogger(__name__)

# Total Nyaa queries for one season request, whatever the season length.
MAX_SEASON_QUERIES = 8
# Ordinary seasons leave room for named entries and narrower retries.
MAX_CHUNKS = 3
CHUNK_EPISODES = 13
# Longer queries risk exceeding URL limits.
MAX_CHUNK_EPISODES = 26
MAX_QUERY_TITLES = 12
# One Nyaa RSS response holds at most this many releases, newest first.
NYAA_PAGE_SIZE = 75
# Above one page, so results are not cut before matching.
FETCH_LIMIT = 300
# Without Sonarr the season length is unknown.
UNKNOWN_SEASON_EPISODES = 26
MAX_UNKNOWN_EPISODE = 100

_NUMBER = r"0*(\d{1,4})(?:v\d+)?(?!\w)"
_EPISODE = re.compile(
    rf"\bS(?P<s>\d{{1,2}})\s*(?:-\s*)?E\s?{_NUMBER}"
    rf"|\bS(?P<d>\d{{1,2}})\s*-\s*{_NUMBER}"
    rf"|\b(?P<o>\d{{1,2}})(?:st|nd|rd|th)\s+Season\s*(?:-\s*|EP?\s?){_NUMBER}"
    rf"|\bSeason\s+(?P<w>\d{{1,2}})\s*(?:-\s*|EP?\s?){_NUMBER}"
    rf"|\s-\s*(?:EP?\s?)?{_NUMBER}"
    rf"|\sEP?\s?{_NUMBER}",
    re.IGNORECASE,
)
_RANGE = re.compile(
    r"\s*(?:[~&+,]\s*(?:S\d+)?E?\d|-(?:S\d+)?E?\d{1,4}(?!\w)"
    r"|-\s+(?:S\d+)?E\d|-\s+\d{1,4}\s*(?:[\[(]|$)|to\s+(?:S\d+)?E?\d)",
    re.IGNORECASE,
)
_CREDITLESS = re.compile(r"\b(?:NCOP|NCED)\d*\b", re.IGNORECASE)
_YEAR = re.compile(r"[\[(]((?:19|20)\d{2})[\])]")


@dataclass
class EpisodeName:
    """The series name, season, and number written in a release title."""

    series: str
    season: Optional[int]
    number: int


@dataclass
class SeasonQuery:
    """One planned query for a run of episodes."""

    contexts: List[TvSearchContext]
    by_entry: bool = False
    adjacent_title: Optional[str] = None
    dense: bool = False


class SeasonSearchService:
    """Finds the single-episode releases of one season with few Nyaa queries."""

    async def search(
        self,
        season: int,
        *,
        tvdb_id: Optional[int] = None,
        query: Optional[str] = None,
        limit: int,
        categories: Optional[List[int]] = None,
    ) -> List[SearchResult]:
        """Search one regular season.

        Args:
            season: Season number; specials are not supported
            tvdb_id: TVDB series ID, or None for a title search
            query: Series title, used when the ID gives no titles
            limit: Results to return, counted from the first page
            categories: Torznab categories selected by the manager

        Returns:
            Releases with normalized titles, or with their source titles for a
            title search. The best release of every episode comes first.
        """
        categories = [
            category
            for category in categories or []
            if category != TORZNAB_CATEGORY_LIVE_ACTION_ENGLISH
        ]
        if season <= 0 or limit <= 0 or TORZNAB_CATEGORY_ANIME not in categories:
            return []

        contexts: List[TvSearchContext] = []
        known_season = False
        if tvdb_id is not None:
            # This snapshot never includes per-episode TheXEM guesses.
            contexts = await metadata_resolver.resolve_season(tvdb_id, season)
            known_season = bool(contexts)
        if not contexts:
            contexts = self._fallback_contexts(tvdb_id, season, query)
        if not contexts:
            logger.warning("No titles for TVDB %s season %s", tvdb_id, season)
            return []

        matches = await self._run(contexts, known_season, categories)
        wanted = {c.episode for c in contexts if c.wanted}
        ranked = self._rank(matches, wanted)[:limit]
        if tvdb_id is None:
            # Sonarr interprets the source title, as in other title searches.
            return [
                result.model_copy(
                    update={"title": result.original_title or result.title}
                )
                for result in ranked
            ]
        return ranked

    def _fallback_contexts(
        self, tvdb_id: Optional[int], season: int, query: Optional[str]
    ) -> List[TvSearchContext]:
        """Build contexts from titles alone when Sonarr has no episode list.

        They have no absolute numbers, so a release must name the season. A title
        search for season 1 also accepts low plain numbers: its results keep their
        source titles and Sonarr decides which episode they are.
        """
        query = " ".join((query or "").split())
        titles = [query] if query and (tvdb_id is None or not query.isdecimal()) else []
        year = anime_db.first_season_year(query) if query else None
        if tvdb_id is not None:
            match = anime_db.get_series(tvdb_id, season, 1)
            if match:
                titles = list(dict.fromkeys(match.series_titles + titles))
                year = match.year
        if not titles:
            return []
        return [
            TvSearchContext(
                tvdb_id=tvdb_id or 0,
                season=season,
                episode=episode,
                absolute_episode=(
                    episode
                    if tvdb_id is None
                    and season == 1
                    and episode <= MAX_SEASONAL_EPISODE
                    else None
                ),
                search_titles=titles,
                returned_title=titles[0],
                first_season_years=[year] if year and season == 1 else [],
            )
            for episode in range(1, MAX_UNKNOWN_EPISODE + 1)
        ]

    async def _run(
        self,
        contexts: List[TvSearchContext],
        known_season: bool,
        categories: List[int],
    ) -> Dict[int, Dict[str, SearchResult]]:
        """Run the planned queries, repeating full pages for missing episodes."""
        wanted = contexts if known_season else contexts[:UNKNOWN_SEASON_EPISODES]
        gaps = [c for c in wanted if c.wanted]
        # Don't spend the entire budget searching episodes already on disk.
        # Keep the full context list for matching and detecting ambiguous numbers.
        ordinary_capacity = MAX_CHUNKS * MAX_CHUNK_EPISODES
        if len(wanted) > ordinary_capacity and 0 < len(gaps) <= ordinary_capacity:
            wanted = gaps
        long_season = len(wanted) > ordinary_capacity
        # A failed probe must leave enough queries to cover every number.
        fallback_capacity = (MAX_SEASON_QUERIES - 1) * MAX_CHUNK_EPISODES
        dense = 100 <= len(wanted) <= fallback_capacity and all(
            c.season == 1 and c.absolute_episode == c.episode and not c.entry_titles
            for c in wanted
        )
        budget = MAX_CHUNKS
        if long_season:
            # Leave room for retries unless all eight windows are needed.
            budget = (
                MAX_SEASON_QUERIES
                if dense
                else max(MAX_SEASON_QUERIES - 2, -(-len(wanted) // MAX_CHUNK_EPISODES))
            )
        queue: Deque[SeasonQuery] = deque(
            self._chunks(wanted, budget=min(budget, MAX_SEASON_QUERIES), dense=dense)
        )
        entries = [c for c in wanted if c.entry_titles and c.entry_episode]
        queue.extend(self._chunks(entries, by_entry=True))
        # A full RSS page is evidence of missing results. Retry it before
        # spending the remaining budget on alternate spellings.
        aliases = deque(self._targeted_queries(wanted) if known_season else [])
        found: Dict[int, Dict[str, SearchResult]] = {}
        seen: Dict[str, Optional[int]] = {}
        queries: Set[str] = set()
        while (queue or aliases) and len(queries) < MAX_SEASON_QUERIES:
            planned = (queue or aliases).popleft()
            query = self._query_text(planned)
            if not query or query in queries:
                continue
            queries.add(query)
            results = await nyaa_client.search(
                query, limit=FETCH_LIMIT, categories=categories
            )
            for result in results:
                key = result.info_hash or result.guid
                if key in seen:
                    # Overlapping feeds can disagree about seeders. A stale
                    # zero must not hide the only live copy of an episode.
                    episode = seen[key]
                    if episode is not None:
                        previous = found[episode][key]
                        if result.seeders > previous.seeders:
                            found[episode][key] = previous.model_copy(
                                update={
                                    "seeders": result.seeders,
                                    "peers": result.peers,
                                }
                            )
                    continue
                match = self._match(result, contexts)
                seen[key] = match[0] if match else None
                if match:
                    episode, normalized = match
                    found.setdefault(episode, {})[key] = normalized

            if planned.dense:
                targets = [c for c in planned.contexts if c.wanted or not gaps]
                retry = [
                    c
                    for c in targets
                    if not any(r.seeders for r in found.get(c.episode, {}).values())
                ]
                remaining = MAX_SEASON_QUERIES - len(queries)
                # A single dead release isn't evidence of a format change.
                # A missing run at the end can signal a change mid-window.
                missing_tail = len(retry) >= 3 and retry[-3:] == targets[-3:]
                if (
                    remaining
                    and retry
                    and (len(retry) * 3 >= len(targets) or missing_tail)
                ):
                    # Adapt if the release format changes mid-season. Keep
                    # every unsearched window and retry gaps with any quality.
                    pending = [c for plan in queue for c in plan.contexts]
                    retry = retry[: remaining * MAX_CHUNK_EPISODES - len(pending)]
                    queue.clear()
                    queue.extend(self._chunks(retry + pending, budget=remaining))
                continue
            if len(results) < NYAA_PAGE_SIZE:
                continue
            # A full page holds only the newest releases, so older episodes can
            # be missing from it.
            targets = [c for c in planned.contexts if c.wanted] or planned.contexts
            missing = [c for c in targets if c.episode not in found]
            if not missing:
                # A full page can also leave an episode with only dead torrents.
                # Retry only if this narrows the search to a smaller group.
                missing = [
                    c
                    for c in targets
                    if not any(r.seeders for r in found[c.episode].values())
                ]
                if len(missing) == len(planned.contexts):
                    continue
            if (
                missing
                and not planned.adjacent_title
                and not planned.by_entry
                and missing[0].season == 1
                and all(c.absolute_episode == c.episode for c in missing)
                and len(missing) == len(planned.contexts)
                and (len(missing[0].returned_title) + 14) * len(missing) < 900
            ):
                queue.append(
                    SeasonQuery(missing, adjacent_title=missing[0].returned_title)
                )
            elif missing and len(missing) < len(planned.contexts):
                queue.append(SeasonQuery(missing, planned.by_entry))
            elif len(missing) > 1:
                middle = len(missing) // 2
                queue.append(SeasonQuery(missing[:middle], planned.by_entry))
                queue.append(SeasonQuery(missing[middle:], planned.by_entry))
        if queue or aliases:
            logger.info("Season search stopped after %s Nyaa queries", len(queries))
        return found

    def _chunks(
        self,
        contexts: List[TvSearchContext],
        by_entry: bool = False,
        *,
        budget: int = MAX_CHUNKS,
        dense: bool = False,
    ) -> List[SeasonQuery]:
        """Cover the season, prioritizing monitored gaps when it cannot fit."""
        most = budget * MAX_CHUNK_EPISODES
        if len(contexts) > most:
            gaps = [c for c in contexts if c.wanted]
            # Spread any remaining slots across the season. If the missing
            # set alone exceeds the budget, spread all slots over that set.
            if len(gaps) >= most:
                pool, keep = gaps, []
            else:
                pool, keep = [c for c in contexts if not c.wanted], gaps
            count = most - len(keep)
            sampled = [
                pool[i * (len(pool) - 1) // max(1, count - 1)] for i in range(count)
            ]
            contexts = sorted(keep + sampled, key=lambda c: c.episode)
        if not dense and not by_entry and len(contexts) > MAX_CHUNK_EPISODES:
            # Nyaa also matches "- 10" against 100 through 109. Keep these
            # prefixes together so newer episodes don't flood the first page.
            contexts = sorted(contexts, key=lambda c: f"{c.episode:02d}")
        size = max(CHUNK_EPISODES, -(-len(contexts) // budget))
        return [
            SeasonQuery(contexts[start : start + size], by_entry, dense=dense)
            for start in range(0, len(contexts), size)
        ]

    def _targeted_queries(self, contexts: List[TvSearchContext]) -> List[SeasonQuery]:
        """Use a small missing set or an alternate spelling to avoid crowded pages."""
        gaps = [c for c in contexts if c.wanted]
        targets = gaps or contexts
        first = targets[0]
        plain = first.season == 1 and all(
            c.absolute_episode == c.episode for c in targets
        )
        titles = []
        if (
            plain
            and gaps
            and len(gaps) < len(contexts)
            and len(gaps) <= CHUNK_EPISODES
            and (len(first.returned_title) + 14) * len(gaps) < 900
        ):
            titles.append(first.returned_title)
        for alias in first.alternate_titles:
            if not plain and alias in first.entry_titles:
                continue
            titles.append(alias if plain else f"{alias} S{first.season}")
        plans = []
        for title in titles:
            size = min(CHUNK_EPISODES, 899 // (len(title) + 14))
            if not size or len(targets) > MAX_CHUNKS * size:
                continue
            for start in range(0, len(targets), size):
                plans.append(
                    SeasonQuery(targets[start : start + size], adjacent_title=title)
                )
                if len(plans) == MAX_CHUNKS:
                    return plans
        return plans

    def _query_text(self, planned: SeasonQuery) -> str:
        """Build the Nyaa query for one planned search."""
        if planned.dense:
            return nyaa_client.build_long_season_query(
                planned.contexts[0].returned_title,
                [c.episode for c in planned.contexts],
            )
        if planned.adjacent_title:
            return nyaa_client.build_adjacent_query(
                planned.adjacent_title,
                [c.episode for c in planned.contexts],
            )
        titles: List[str] = []
        for context in planned.contexts:
            titles.extend(
                context.entry_titles
                if planned.by_entry
                else context.search_titles + context.series_titles
            )
        return nyaa_client.build_season_query(
            titles,
            planned.contexts[0].season,
            [] if planned.by_entry else [c.episode for c in planned.contexts],
            [
                number
                for c in planned.contexts
                if (
                    number := (
                        c.entry_episode if planned.by_entry else c.absolute_episode
                    )
                )
            ],
            max_titles=MAX_QUERY_TITLES,
        )

    def _match(
        self, result: SearchResult, contexts: List[TvSearchContext]
    ) -> Optional[Tuple[int, SearchResult]]:
        """Return the one episode a release can be, with its normalized result."""
        title = result.original_title or result.title
        parsed = release_parser.parse(title)
        titles = list(dict.fromkeys(t for c in contexts for t in c.known_titles))
        if (
            parsed.is_batch
            or parsed.is_fractional_episode
            or _CREDITLESS.search(title)
            or names_extra(parsed, titles)
        ):
            return None
        name = self._episode_name(title)
        if name is None or self._wrong_year(result, name, contexts[0]):
            return None

        # A mapped season name proves its own number, even where the same number
        # is also the absolute number of another episode.
        entries = [
            (context.episode, match)
            for context in contexts
            # Matching parses the title again, so check the number first.
            if context.entry_episode == name.number
            and (match := release_matcher.match_tv_entry(result, context))
        ]
        if entries:
            return entries[0] if len(entries) == 1 else None

        chosen = self._numbered_context(name, contexts)
        if chosen is None:
            return None
        match = release_matcher.match_tv(result, chosen)
        return (chosen.episode, match) if match else None

    def _numbered_context(
        self, name: EpisodeName, contexts: List[TvSearchContext]
    ) -> Optional[TvSearchContext]:
        """Pick the only episode that a release's name and number describe."""
        season = contexts[0].season
        last_episode = max(context.episode for context in contexts)
        if name.season == season:
            seasonal = [c for c in contexts if c.episode == name.number]
            if seasonal:
                return self._only_exact(name, seasonal)
            # Some groups write the absolute number after the season.
            if name.number <= last_episode:
                return None
        elif name.season not in (None, 1):
            return None

        absolute = [
            c
            for c in contexts
            if c.absolute_episode == name.number
            # Under a season's own name, a low number can count from its start.
            and not (
                c.absolute_episode != c.episode
                and name.number <= last_episode
                and has_exact_title(
                    name.series,
                    [t for t in c.entry_titles if t != c.returned_title],
                )
            )
        ]
        return self._only_exact(name, absolute)

    def _only_exact(
        self, name: EpisodeName, contexts: List[TvSearchContext]
    ) -> Optional[TvSearchContext]:
        """Return the only context whose titles are the whole release name."""
        undated = _YEAR.sub(" ", name.series)
        exact = []
        for c in contexts:
            titles = c.search_titles + c.series_titles
            if has_exact_title(name.series, titles) or has_exact_title(undated, titles):
                exact.append(c)
                continue
            alias = self._alias_context(name, c)
            if alias:
                exact.append(alias)
        return exact[0] if len(exact) == 1 else None

    def _alias_context(
        self, name: EpisodeName, context: TvSearchContext
    ) -> Optional[TvSearchContext]:
        """Confirm an exact Sonarr alias without promoting a restarted number."""
        if not context.alternate_titles or name.number != context.episode:
            return None
        if name.season is None:
            if context.season != 1 or context.absolute_episode != name.number:
                return None
        elif name.season != context.season:
            return None
        if not has_exact_title(
            name.series, context.alternate_titles
        ) or is_later_sequel(name.series, context.known_titles, context.season):
            return None
        return replace(
            context, search_titles=[*context.search_titles, name.series.strip()]
        )

    def match_alias(
        self, result: SearchResult, context: TvSearchContext
    ) -> Optional[SearchResult]:
        """Match a single-episode query result under an exact Sonarr alias."""
        title = result.original_title or result.title
        name = self._episode_name(title)
        if (
            not name
            or self._wrong_year(result, name, context)
            or _CREDITLESS.search(title)
            or names_extra(release_parser.parse(title), context.known_titles)
        ):
            return None
        confirmed = self._alias_context(name, context)
        return release_matcher.match_tv(result, confirmed) if confirmed else None

    def _episode_name(self, title: str) -> Optional[EpisodeName]:
        """Read the text before the first episode number, or None for ranges."""
        text = re.sub(r"^\s*\[[^\]]*\]", "", title)
        text = re.sub(r"\.(?:mkv|mp4|avi)$", "", text, flags=re.IGNORECASE)
        text = re.sub(r"[._]", " ", text)
        match = _EPISODE.search(text)
        if not match or _RANGE.match(text, match.end()):
            return None
        season = next((v for v in match.groupdict().values() if v), None)
        # The number is the last group that took part in the match.
        number = int(match.group(match.lastindex or 0))
        return EpisodeName(
            text[: match.start()], int(season) if season else None, number
        )

    def _wrong_year(
        self, result: SearchResult, name: EpisodeName, context: TvSearchContext
    ) -> bool:
        """Return whether a year shows that the release is another adaptation."""
        titles = context.search_titles + context.series_titles
        title_years: Set[int] = {
            int(year) for title in titles for year in _YEAR.findall(title)
        }
        named = {int(year) for year in _YEAR.findall(name.series)}
        if context.season == 1 and title_years and named - title_years:
            allowed = title_years | set(context.first_season_years)
            if named - allowed:
                return True
        years = title_years or set(context.first_season_years)
        return bool(years) and result.pub_date.year < min(years)

    def _rank(
        self, matches: Dict[int, Dict[str, SearchResult]], wanted: Set[int]
    ) -> List[SearchResult]:
        """Order releases so that the first page covers every episode."""
        ordered: List[Tuple[int, int, SearchResult]] = []
        for episode, releases in matches.items():
            best = sorted(
                releases.values(),
                key=lambda r: (r.seeders, r.pub_date, r.guid),
                reverse=True,
            )
            ordered.extend((place, episode, r) for place, r in enumerate(best))
        ordered.sort(key=lambda item: (item[0], item[1] not in wanted, item[1]))
        return [result for _, _, result in ordered]


season_search_service = SeasonSearchService()
