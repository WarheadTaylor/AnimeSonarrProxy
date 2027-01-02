"""Core Sonarr Newznab request flow for upstream Usenet providers."""

import asyncio
import logging
import re
from dataclasses import replace
from typing import Dict, List, Optional, Union

from app.config import NewznabProviderSettings, settings
from app.models import SearchResult
from app.services.metadata import TvSearchContext, metadata_resolver
from app.services.newznab import (
    NewznabResults,
    configured_newznab_providers,
    newznab_client,
)
from app.services.release_matcher import release_matcher
from app.services.release_parser import release_parser
from app.services.sonarr import sonarr_client
from app.services.strict_matching import names_extra, names_later_sequel

logger = logging.getLogger(__name__)

NEWZNAB_FALLBACK_CONCURRENCY = 3


class NewznabCoreService:
    """Coordinates metadata resolution, provider search, matching, and ranking."""

    async def tv_search(
        self,
        tvdb_id: int,
        season: int,
        episode: int,
        limit: int,
        categories: Optional[list[int]] = None,
    ) -> list[SearchResult]:
        """Search Newznab providers for a Sonarr TV request."""
        context = await metadata_resolver.resolve_tv(tvdb_id, season, episode)
        if (
            context is None
            or not context.confirmed_titles
            or (context.absolute_episode is None and not context.is_special)
        ):
            # Local titles can miss the title an upstream release uses, and a
            # release can use an absolute number that is unknown here. Trust the
            # provider's ID match instead of filtering its results.
            results = await self.structured_search(
                {"t": "tvsearch", "tvdbid": tvdb_id, "season": season, "ep": episode},
                limit,
                categories,
            )
            # Special matching ignores episode numbers, so an unconfirmed title
            # search could return the wrong special.
            if results or context is None or context.is_special:
                return results

        providers = configured_newznab_providers()
        fallback_semaphore = asyncio.Semaphore(NEWZNAB_FALLBACK_CONCURRENCY)
        provider_results = await asyncio.gather(
            *(
                self._search_tv_provider(
                    provider,
                    context,
                    limit,
                    categories,
                    fallback_semaphore,
                )
                for provider in providers
            )
        )
        matched = [result for results in provider_results for result in results]
        return self._rank(matched, limit, providers)

    def rate_limit_remaining(self) -> int:
        """Return the seconds until any provider can be searched again.

        Zero means that at least one provider is not rate limited.
        """
        return min(
            (
                newznab_client.cooldown_remaining(provider)
                for provider in configured_newznab_providers()
            ),
            default=0,
        )

    async def structured_search(
        self,
        params: Dict[str, object],
        limit: int,
        categories: Optional[List[int]] = None,
    ) -> List[SearchResult]:
        """Forward TV/movie constraints unchanged and return ranked provider results.

        Optional episode fields are valid for RSS, season, and absolute searches.
        Providers resolve identifiers even when local metadata is unavailable.
        """
        providers = configured_newznab_providers()
        title = await self._first_season_title(params)
        # Rank and page the same filtered set for every offset. Reuse the
        # bounded full-feed cache for later pages of the same season search.
        upstream_limit = settings.MAX_RESULTS_PER_QUERY if title else limit
        batches = await asyncio.gather(
            *(
                newznab_client.search(
                    provider,
                    {
                        **params,
                        "limit": upstream_limit,
                        "cat": self._categories(provider, categories),
                    },
                    fallback_categories=self._categories(provider, categories),
                    fetch_all=bool(title),
                )
                for provider in providers
            )
        )
        results = [result for batch in batches for result in batch]
        total = sum(getattr(batch, "total", len(batch)) for batch in batches)
        if title:
            results = [
                r
                for r in results
                if not names_later_sequel(
                    release_parser.parse(r.original_title or r.title), [title], 1
                )
            ]
            total = len(results)
        return self._rank(results, limit, providers, total=total)

    async def _first_season_title(self, params: Dict[str, object]) -> Optional[str]:
        """Only reject sequels such as Series.II.E04 under a confirmed name."""
        if (
            params.get("t") != "tvsearch"
            or params.get("season") != 1
            or params.get("ep") is not None
        ):
            return None
        title = params.get("q")
        tvdb_id = params.get("tvdbid")
        if isinstance(tvdb_id, int):
            series = await sonarr_client.get_series_by_tvdb_id(tvdb_id)
            if series:
                title = series.get("title")
        return title if isinstance(title, str) and not title.isdecimal() else None

    async def generic_search(
        self,
        query: str,
        limit: int,
        *,
        season: Optional[int] = None,
        episode: Optional[Union[int, str]] = None,
        categories: Optional[list[int]] = None,
    ) -> list[SearchResult]:
        """Run a generic Newznab provider search."""
        if (season is not None or episode is not None) and not (
            season is not None and isinstance(episode, int)
        ):
            return await self.structured_search(
                {"t": "tvsearch", "q": query or None, "season": season, "ep": episode},
                limit,
                categories,
            )
        providers = configured_newznab_providers()
        provider_results = await asyncio.gather(
            *(
                newznab_client.search(
                    provider,
                    {
                        **self._generic_params(provider, query, limit, categories),
                        **(
                            {"t": "tvsearch", "season": season, "ep": episode}
                            if season is not None
                            else {}
                        ),
                    },
                    fallback_categories=self._categories(provider, categories),
                    fetch_all=season is not None and episode is not None,
                )
                for provider in providers
            )
        )
        results = [result for batch in provider_results for result in batch]

        series_title, absolute_episode = self._split_trailing_episode(query)

        if season is not None and episode is not None:
            if series_title and absolute_episode is not None:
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
                    if (normalized := release_matcher.match_tv(result, context))
                    is not None
                ]
                return self._rank(matched, limit, providers)
            return self._rank(
                self._filter_episode_mismatches(results, season, episode, [query]),
                limit,
                providers,
            )

        return self._rank(
            results,
            limit,
            providers,
            total=sum(
                getattr(batch, "total", len(batch)) for batch in provider_results
            ),
        )

    async def _search_tv_provider(
        self,
        provider: NewznabProviderSettings,
        context: TvSearchContext,
        limit: int,
        categories: Optional[list[int]],
        fallback_semaphore: asyncio.Semaphore,
    ) -> list[SearchResult]:
        """Search one provider, using title fallbacks only when TVDB search misses.

        A context without confirmed titles gets title searches only. The caller has
        already run its ID search.
        """
        params = self._tv_params(provider, context, limit, categories)
        fallback_categories = self._categories(provider, categories)
        # Set by an account or quota error; ends this provider's requests only.
        stop = asyncio.Event()
        primary_matches: list[SearchResult] = []
        if context.confirmed_titles:
            primary_results = await newznab_client.search(
                provider,
                params[0],
                fallback_categories=fallback_categories,
                fetch_all=True,
                stop=stop,
            )
            primary_matches = self._match_tv_results(primary_results, context)
            # A match on a local title alone must not skip the title searches,
            # because they can find more releases of the confirmed title.
            confirmed = replace(
                context, search_titles=context.confirmed_titles, entry_titles=[]
            )
            if self._match_tv_results(primary_results, confirmed):
                return primary_matches

        async def search_fallback(
            fallback_params: dict[str, object],
        ) -> list[SearchResult]:
            async with fallback_semaphore:
                return await newznab_client.search(
                    provider,
                    fallback_params,
                    fallback_categories=fallback_categories,
                    fetch_all=True,
                    stop=stop,
                )

        fallback_results = await asyncio.gather(
            *(search_fallback(fallback_params) for fallback_params in params[1:])
        )
        return primary_matches + self._match_tv_results(
            [result for batch in fallback_results for result in batch], context
        )

    def _match_tv_results(
        self, results: list[SearchResult], context: TvSearchContext
    ) -> list[SearchResult]:
        """Normalize results that confidently match a TV search context.

        A season or cour with its own name can restart its episode numbers. Such a
        number is never matched under the series title.
        """
        context = context.without_restarted_absolute()
        by_entry = not context.is_special and not context.is_live_action
        return [
            normalized
            for result in results
            if (
                normalized := release_matcher.match_tv(result, context)
                or (
                    release_matcher.match_tv_entry(result, context)
                    if by_entry
                    else None
                )
            )
            is not None
        ]

    def _split_trailing_episode(
        self, query: str
    ) -> tuple[Optional[str], Optional[int]]:
        """Split a Sonarr-style '<title> <episode>' query into title and episode."""
        match = re.search(r"^(?P<title>.*\S)\s+0*(?P<ep>\d{1,4})\s*$", query or "")
        if not match:
            return None, None
        episode = int(match.group("ep"))
        if episode <= 0 or 1900 <= episode <= 2099:
            return None, None
        return match.group("title").strip(), episode

    def _tv_params(
        self,
        provider: NewznabProviderSettings,
        context: TvSearchContext,
        limit: int,
        categories: Optional[list[int]],
    ) -> list[dict[str, object]]:
        selected_categories = self._categories(provider, categories)
        variants: list[dict[str, object]] = [
            {
                "t": "tvsearch",
                "tvdbid": context.tvdb_id,
                "season": context.season,
                "ep": context.episode,
                "cat": selected_categories,
                "limit": limit,
            }
        ]

        query_values = self._tv_queries(context)
        for query in query_values[: settings.NEWZNAB_MAX_QUERY_VARIANTS]:
            variants.append(
                {
                    "t": "search",
                    "q": query,
                    "cat": selected_categories,
                    "limit": limit,
                }
            )
        return variants

    def _generic_params(
        self,
        provider: NewznabProviderSettings,
        query: str,
        limit: int,
        categories: Optional[list[int]],
    ) -> dict[str, object]:
        params: dict[str, object] = {
            "t": "search",
            "cat": self._categories(provider, categories),
            "limit": limit,
        }
        if query:
            params["q"] = query
        return params

    def _tv_queries(self, context: TvSearchContext) -> list[str]:
        queries: list[str] = []
        for index, title in enumerate(context.search_titles):
            if context.absolute_episode:
                queries.append(f"{title} {context.absolute_episode}")
                queries.append(f"{title} {context.absolute_episode:02d}")
            queries.append(f"{title} S{context.season:02d}E{context.episode:02d}")
            if index == 0 and context.entry_episode and not context.is_special:
                # Keep these inside the query limit, before less specific titles.
                queries.extend(
                    f"{entry_title} {context.entry_episode:02d}"
                    for entry_title in context.entry_titles
                )
            if context.is_special:
                for keyword in self._special_keywords(context.episode_title):
                    queries.append(f"{title} {keyword}")
        return self._dedupe_text(queries)

    def _special_keywords(self, episode_title: Optional[str]) -> list[str]:
        keywords = ["OVA", "OAD", "Special"]
        cleaned_title = " ".join((episode_title or "").split())
        if cleaned_title:
            keywords.append(cleaned_title)
        return keywords

    def _categories(
        self,
        provider: NewznabProviderSettings,
        categories: Optional[list[int]],
    ) -> list[int]:
        return categories or provider.categories or settings.NEWZNAB_DEFAULT_CATEGORIES

    def _filter_episode_mismatches(
        self,
        results: list[SearchResult],
        season: int,
        episode: int,
        titles: Optional[List[str]] = None,
    ) -> list[SearchResult]:
        filtered = []
        for result in results:
            parsed = release_parser.parse(result.original_title or result.title)
            if parsed.is_batch or (season > 0 and parsed.is_fractional_episode):
                continue
            if (
                season > 0
                and titles
                and (
                    names_extra(parsed, titles)
                    or names_later_sequel(parsed, titles, season)
                )
            ):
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

    def _rank(
        self,
        results: list[SearchResult],
        limit: int,
        providers: list[NewznabProviderSettings],
        total: Optional[int] = None,
    ) -> list[SearchResult]:
        priorities = {provider.id: provider.priority for provider in providers}
        unique: dict[str, SearchResult] = {}
        for result in results:
            key = self._dedupe_key(result)
            current = unique.get(key)
            if current is None or self._sort_key(result, priorities) > self._sort_key(
                current, priorities
            ):
                unique[key] = result

        ranked = list(unique.values())
        ranked.sort(key=lambda result: self._sort_key(result, priorities), reverse=True)
        # The API applies the page limit after filtering and deduplication.
        # Keep all matches here so offsets and the reported total stay valid.
        if total is not None:
            return NewznabResults(ranked, total - (len(results) - len(ranked)))
        return ranked

    def _sort_key(
        self, result: SearchResult, priorities: dict[str, int]
    ) -> tuple[int, object, int]:
        priority = priorities.get(result.provider_id or "", 100)
        return (-priority, result.pub_date, result.size)

    def _dedupe_key(self, result: SearchResult) -> str:
        if result.provider_attrs.get("guid"):
            return f"{result.provider_id}:{result.provider_attrs['guid']}"
        if result.provider_guid:
            return f"{result.provider_id}:{result.provider_guid}"
        if result.guid:
            return result.guid
        normalized_title = re.sub(r"\s+", " ", result.title.casefold()).strip()
        return f"{normalized_title}|{result.size}|{result.pub_date.isoformat()}"

    def _dedupe_text(self, values: list[str]) -> list[str]:
        unique: list[str] = []
        seen = set()
        for value in values:
            cleaned = " ".join(value.split())
            key = cleaned.casefold()
            if cleaned and key not in seen:
                seen.add(key)
                unique.append(cleaned)
        return unique


newznab_core_service = NewznabCoreService()
