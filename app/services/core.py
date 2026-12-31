"""Core Sonarr/Radarr request flow for direct Nyaa search."""

import logging
import re
from dataclasses import replace
from typing import Optional, Union

from app.config import settings
from app.models import SearchResult
from app.services.anime_db import anime_db
from app.services.metadata import (
    MovieSearchContext,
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
from app.services.season_search import season_search_service
from app.services.strict_matching import (
    conflicts_with_first_season,
    names_exact_series,
    names_extra,
    names_later_sequel,
)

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

        anime_episode = not context.is_special and not context.is_live_action
        if (
            anime_episode
            and not context.absolute_is_series_wide
            and season > 1
            and context.absolute_episode
            and context.absolute_episode <= episode
        ):
            # TheXEM can restart at 1. Only search this number under a mapped
            # entry name below, never as an absolute under the whole series.
            context = replace(context, absolute_episode=None)

        absolute = context.absolute_episode
        results = []
        if anime_episode:
            results = await self._search_episode(context, limit, categories)
        if not anime_episode or absolute:
            results.extend(
                await self._search_titles(
                    context,
                    episodes=[absolute] if absolute else None,
                    keywords=(
                        self._special_keywords(context.episode_title)
                        if context.is_special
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
        if anime_episode and context.alternate_titles:
            # Keep the main feed intact. A popular short alias can fill 75
            # results by itself and is safe only with an exact name and number.
            query = nyaa_client.build_episode_query(
                context.alternate_titles[:3],
                season,
                episode,
                absolute if season == 1 and absolute == episode else None,
            )
            releases = await nyaa_client.search(
                query, limit=limit, categories=categories
            )
            matched.extend(
                normalized
                for result in releases
                if (normalized := season_search_service.match_alias(result, context))
                is not None
            )
        if anime_episode and context.entry_titles and context.entry_episode:
            query = nyaa_client.build_entry_query(
                context.entry_titles, context.entry_episode
            )
            releases = await nyaa_client.search(
                query, limit=limit, categories=categories
            )
            matched.extend(
                normalized
                for result in releases
                if (normalized := release_matcher.match_tv_entry(result, context))
                is not None
            )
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
        if (
            parsed.is_batch
            or (parsed.is_fractional_episode and not parsed.has_movie_version)
            or parsed.season_numbers
            or parsed.episode_numbers
        ):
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
        anime_only = categories == [TORZNAB_CATEGORY_ANIME]
        if season is None or episode is None:
            # Sonarr also sends t=search with a title and absolute number.
            # Leave manual keywords, movie searches and indexer tests alone.
            if (
                anime_only
                and absolute_episode
                and re.search(r"\S\s+\d{2,5}\s*$", query)
            ):
                title = query.rsplit(None, 1)[0]
                results = [
                    result
                    for result in results
                    if not names_extra(
                        parsed := release_parser.parse(
                            result.original_title or result.title
                        ),
                        [title],
                    )
                    and release_matcher.matches_fallback_title(parsed, title)
                ]
            return self._rank(results, limit)
        if self._is_live_action_search(categories):
            return self._rank(
                self._filter_live_action_episode_mismatches(results, season, episode),
                limit,
            )
        titles: list[str] = []
        if season == 1 and absolute_episode and absolute_episode != episode:
            # A title-only fallback cannot establish an offset caused by specials.
            # Never relabel a different episode as the requested first-season one.
            titles.append(query)
            query = re.sub(r"\s+\d{1,5}\s*$", "", query).strip()
            absolute_episode = None
        if absolute_episode is None:
            if anime_only and query and season > 0:
                # A title-only RSS page can be filled entirely by newer episodes.
                # Keep the first page for shows that use absolute numbering.
                results = results + await nyaa_client.search(
                    f"{query} {episode:02d}", limit=limit, categories=categories
                )
            return self._rank(
                self._filter_known_seasonal_mismatches(
                    results, query, season, episode, [query, *titles]
                ),
                limit,
            )

        series_title = re.sub(r"\s+\d{1,5}\s*$", "", query).strip()
        if not series_title:
            return self._rank(results, limit)

        first_year = anime_db.first_season_year(series_title) if season == 1 else None
        context = TvSearchContext(
            tvdb_id=0,
            season=season,
            episode=episode,
            absolute_episode=absolute_episode,
            episode_title=None,
            search_titles=[series_title],
            returned_title=series_title,
            first_season_years=[first_year] if first_year else [],
        )
        matched = [
            normalized
            for result in results
            if (normalized := release_matcher.match_tv(result, context)) is not None
        ]
        return self._rank(matched, limit)

    def _filter_known_seasonal_mismatches(
        self,
        results: list[SearchResult],
        query: str,
        season: int,
        episode: int,
        titles: list[str],
    ) -> list[SearchResult]:
        """Drop generic results that explicitly disagree with the requested S/E.

        The titles also hold the full query, whose last number can be a name.
        """
        filtered = []
        first_year = anime_db.first_season_year(query) if season == 1 else None
        for result in results:
            parsed = release_parser.parse(result.original_title or result.title)
            if season > 0 and (
                names_extra(parsed, titles)
                or names_later_sequel(parsed, titles, season)
            ):
                continue
            if first_year and conflicts_with_first_season(parsed, [first_year], titles):
                continue
            if (
                parsed.is_batch
                or (season > 0 and parsed.is_fractional_episode)
                or (season > 0 and not parsed.episode_numbers)
            ):
                continue
            if parsed.season_numbers and season not in parsed.season_numbers:
                continue
            different_number = (
                bool(parsed.episode_numbers) and episode not in parsed.episode_numbers
            )
            if different_number and (
                season == 1
                or parsed.season_numbers
                or (season > 0 and max(parsed.episode_numbers) < episode)
            ):
                continue
            if release_matcher.matches_fallback_title(
                parsed, query, unknown_absolute=season > 0 and different_number
            ):
                filtered.append(result)
        return filtered

    def _filter_live_action_episode_mismatches(
        self, results: list[SearchResult], season: int, episode: int
    ) -> list[SearchResult]:
        """Drop live-action releases that disagree with the requested episode."""
        filtered = []
        for result in results:
            parsed = release_parser.parse(result.original_title or result.title)
            if parsed.is_batch or (season > 0 and parsed.is_fractional_episode):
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
        # "Maou 2099" ends in its name, not in an episode number.
        return None if episode <= 0 or 1900 <= episode <= 2099 else episode

    def _special_keywords(self, episode_title: Optional[str]) -> list[str]:
        keywords = ["OVA", "OAD", "Special"]
        cleaned_title = " ".join((episode_title or "").split())
        if cleaned_title:
            keywords.append(cleaned_title)
        return keywords

    def _is_live_action_search(self, categories: Optional[list[int]]) -> bool:
        return bool(categories and TORZNAB_CATEGORY_LIVE_ACTION_ENGLISH in categories)


core_search_service = CoreSearchService()
