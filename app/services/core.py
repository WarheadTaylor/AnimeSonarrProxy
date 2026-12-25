"""Core Sonarr/Radarr request flow for direct Nyaa search."""

import logging
import re
from typing import Optional, Union

from app.config import settings
from app.models import SearchResult
from app.services.metadata import (
    MovieSearchContext,
    TvSearchContext,
    metadata_resolver,
)
from app.services.nyaa import TORZNAB_CATEGORY_LIVE_ACTION_ENGLISH, nyaa_client
from app.services.release_matcher import release_matcher
from app.services.release_parser import release_parser
from app.services.strict_matching import names_exact_series

logger = logging.getLogger(__name__)

# Nyaa has no movie category and its RSS returns one page of 75 items per query, so
# the recent movie feed combines two searches: titles that say they are movies, and
# titles with a release year that carry no season marker.
RECENT_MOVIE_QUERIES = (
    "movie|gekijouban|gekijoban|film",
    "(196*|197*|198*|199*|200*|201*|202*) -S0* -S1*",
)
# Above what one query can return, so results are not cut by seeders before sorting.
RECENT_MOVIE_FETCH_LIMIT = 300
SERIES_OR_PACK_PATTERN = re.compile(
    r"\bTV[ .-]?series\b"
    r"|\b(?:series|season|movies?|specials?)\s*\+"
    r"|\+\s*(?:series|movies?|specials?)\b"
    r"|\btrilogy\b|\bmovie collection\b",
    re.IGNORECASE,
)


class CoreSearchService:
    """Coordinates metadata resolution, Nyaa search, matching, and normalization."""

    async def tv_search(
        self,
        tvdb_id: int,
        season: int,
        episode: int,
        limit: int,
        categories: Optional[list[int]] = None,
    ) -> tuple[list[SearchResult], dict[str, object]]:
        """Search Nyaa for a Sonarr TV request."""
        is_live_action = self._is_live_action_search(categories)
        context = await metadata_resolver.resolve_tv(
            tvdb_id, season, episode, is_live_action=is_live_action
        )
        if context is None:
            return [], {}

        if context.is_special:
            results = await self._search_titles(
                context,
                episodes=(
                    [context.absolute_episode] if context.absolute_episode else None
                ),
                keywords=self._special_keywords(context.episode_title),
                limit=limit,
                categories=categories,
            )
        else:
            results = []
            if not context.is_live_action:
                results.extend(
                    await self._search_episode(context, limit, categories)
                )
            if context.is_live_action or context.absolute_episode:
                results.extend(
                    await self._search_titles(
                        context,
                        episodes=(
                            [context.absolute_episode]
                            if context.absolute_episode
                            else None
                        ),
                        limit=limit,
                        categories=categories,
                    )
                )

        matched = [
            normalized
            for result in results
            if (normalized := release_matcher.match_tv(result, context)) is not None
        ]
        return self._rank(matched, limit), {
            "tvdb_id": tvdb_id,
            "season": season,
            "episode": episode,
        }

    async def movie_search(
        self,
        tmdb_id: Optional[int],
        imdb_id: Optional[str],
        query: Optional[str],
        year: Optional[int],
        limit: int,
        categories: Optional[list[int]] = None,
    ) -> tuple[list[SearchResult], dict[str, object]]:
        """Search Nyaa for a Radarr movie request."""
        context = await metadata_resolver.resolve_movie(tmdb_id, imdb_id, query, year)
        if context is None:
            return [], {}

        keywords = ["movie", "gekijouban"]
        if context.year:
            keywords.insert(0, str(context.year))

        results = await self._search_titles(
            context,
            keywords=keywords if context.year else None,
            limit=limit,
            categories=categories,
        )
        if context.year:
            results.extend(
                await self._search_titles(
                    context,
                    limit=limit,
                    categories=categories,
                )
            )

        matched = [
            normalized
            for result in results
            if (normalized := release_matcher.match_movie(result, context)) is not None
        ]
        return self._rank(matched, limit), {
            "tmdb_id": context.tmdb_id,
            "imdb_id": context.imdb_id,
            "year": context.year,
        }

    async def recent_movies(
        self, categories: Optional[list[int]] = None
    ) -> list[SearchResult]:
        """Return recent Nyaa movie releases, newest first, for Radarr's RSS sync.

        No movie is requested here, so source release titles are returned unchanged
        for Radarr to match against its library.
        """
        unique: dict[str, SearchResult] = {}
        for query in RECENT_MOVIE_QUERIES:
            results = await nyaa_client.search(
                query, limit=RECENT_MOVIE_FETCH_LIMIT, categories=categories
            )
            for result in results:
                unique.setdefault(result.info_hash or result.guid, result)

        movies = [
            result.model_copy(update={"categories": [2000, 2060]})
            for result in unique.values()
            if self._is_single_movie(result)
        ]
        # The GUID keeps the order stable between pages when dates are equal.
        movies.sort(key=lambda result: (result.pub_date, result.guid), reverse=True)
        return movies

    def _is_single_movie(self, result: SearchResult) -> bool:
        """Reject releases that parse as episodes, seasons, or multi-title packs."""
        title = result.original_title or result.title
        parsed = release_parser.parse(title)
        if parsed.is_batch or parsed.season_numbers or parsed.episode_numbers:
            return False
        return SERIES_OR_PACK_PATTERN.search(title) is None

    async def _search_episode(
        self,
        context: TvSearchContext,
        limit: int,
        categories: Optional[list[int]] = None,
    ) -> list[SearchResult]:
        """Search the numbering styles release groups use for one episode."""
        absolute_episode = context.absolute_episode
        if absolute_episode and context.season > 1:
            # TheXEM's number can restart each season. It would then find an
            # episode of season 1.
            if absolute_episode <= context.episode:
                absolute_episode = None
        titles = list(dict.fromkeys(context.search_titles + context.series_titles))
        query = nyaa_client.build_episode_query(
            titles, context.season, context.episode, absolute_episode
        )
        if not query:
            return []
        results = await nyaa_client.search(query, limit=limit, categories=categories)
        numbers = [context.episode] + ([absolute_episode] if absolute_episode else [])
        return [
            result
            for result in results
            if names_exact_series(
                release_parser.parse(result.original_title or result.title),
                titles,
                numbers,
            )
        ]

    async def _search_titles(
        self,
        context: Union[TvSearchContext, MovieSearchContext],
        *,
        limit: int,
        episodes: Optional[list[int]] = None,
        keywords: Optional[list[str]] = None,
        categories: Optional[list[int]] = None,
    ) -> list[SearchResult]:
        """Search confirmed and local titles separately.

        One Nyaa RSS response holds at most 75 releases. A shared query would
        let releases found by local titles push out confirmed title matches.
        """
        results: list[SearchResult] = []
        for titles in (context.confirmed_titles, context.local_titles):
            if titles:
                results.extend(
                    await nyaa_client.search_multi(
                        titles=titles,
                        episodes=episodes,
                        keywords=keywords,
                        limit=limit,
                        categories=categories,
                    )
                )
        return results

    async def generic_search(
        self,
        query: str,
        limit: int,
        season: Optional[int] = None,
        episode: Optional[int] = None,
        categories: Optional[list[int]] = None,
    ) -> list[SearchResult]:
        """Run a guarded generic Nyaa search for indexer tests and manual searches."""
        results = await nyaa_client.search(query, limit=limit, categories=categories)
        absolute_episode = self._trailing_episode(query)
        if season is None or episode is None:
            return self._rank(results, limit)
        if self._is_live_action_search(categories):
            return self._rank(
                self._filter_live_action_episode_mismatches(results, season, episode),
                limit,
            )
        if absolute_episode is None:
            return self._rank(
                self._filter_known_seasonal_mismatches(results, season, episode),
                limit,
            )

        series_title = re.sub(r"\s+\d{1,5}\s*$", "", query).strip()
        if not series_title:
            return self._rank(results, limit)

        context = TvSearchContext(
            tvdb_id=0,
            season=season,
            episode=episode,
            absolute_episode=absolute_episode,
            episode_title=None,
            search_titles=[series_title],
            returned_title=series_title,
        )
        matched = [
            normalized
            for result in results
            if (normalized := release_matcher.match_tv(result, context)) is not None
        ]
        return self._rank(matched, limit)

    def _filter_known_seasonal_mismatches(
        self, results: list[SearchResult], season: int, episode: int
    ) -> list[SearchResult]:
        """Drop generic results that explicitly disagree with the requested S/E."""
        filtered = []
        for result in results:
            parsed = release_parser.parse(result.original_title or result.title)
            if parsed.is_batch:
                continue
            if not parsed.season_numbers:
                filtered.append(result)
                continue
            if season not in parsed.season_numbers:
                continue
            if parsed.episode_numbers and episode not in parsed.episode_numbers:
                continue
            filtered.append(result)
        return filtered

    def _filter_live_action_episode_mismatches(
        self, results: list[SearchResult], season: int, episode: int
    ) -> list[SearchResult]:
        """Drop live-action releases that disagree with the requested episode."""
        filtered = []
        for result in results:
            parsed = release_parser.parse(result.original_title or result.title)
            if parsed.is_batch:
                continue
            if parsed.season_numbers:
                if season not in parsed.season_numbers:
                    continue
                if episode not in parsed.episode_numbers:
                    continue
                filtered.append(result)
                continue
            if parsed.episode_numbers and episode in parsed.episode_numbers:
                filtered.append(result)
        return filtered

    def _rank(self, results: list[SearchResult], limit: int) -> list[SearchResult]:
        unique: dict[str, SearchResult] = {}
        for result in results:
            key = result.info_hash or result.guid
            current = unique.get(key)
            if current is None or (result.seeders, result.pub_date) > (
                current.seeders,
                current.pub_date,
            ):
                unique[key] = result

        ranked = list(unique.values())
        ranked.sort(key=lambda result: (result.seeders, result.pub_date), reverse=True)
        return ranked[: min(limit, settings.MAX_RESULTS_PER_QUERY)]

    def _trailing_episode(self, query: str) -> Optional[int]:
        match = re.search(r"(?:^|\s)(\d{1,5})\s*$", query or "")
        if not match:
            return None
        episode = int(match.group(1))
        return episode if episode > 0 else None

    def _special_keywords(self, episode_title: Optional[str]) -> list[str]:
        keywords = ["OVA", "OAD", "Special"]
        cleaned_title = " ".join((episode_title or "").split())
        if cleaned_title:
            keywords.append(cleaned_title)
        return keywords

    def _is_live_action_search(self, categories: Optional[list[int]]) -> bool:
        return bool(categories and TORZNAB_CATEGORY_LIVE_ACTION_ENGLISH in categories)


core_search_service = CoreSearchService()
