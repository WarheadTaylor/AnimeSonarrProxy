"""Direct Nyaa.si RSS client for anime torrent searches."""

import asyncio
import logging
import re
from typing import List, Dict, Optional, Tuple
from datetime import datetime, timezone
from xml.etree import ElementTree as ET
from urllib.parse import quote_plus
import httpx

from app.config import settings
from app.models import SearchResult

logger = logging.getLogger(__name__)

# Cache TTL for Nyaa search results (in seconds)
NYAA_CACHE_TTL = 60

# Rate limiting defaults
NYAA_MAX_CONCURRENT_REQUESTS = 2
NYAA_REQUEST_DELAY_SECONDS = 0.5

# Nyaa category codes
NYAA_CATEGORY_ANIME_ENGLISH = "1_2"
NYAA_CATEGORY_ANIME_NON_ENGLISH = "1_3"
NYAA_CATEGORY_ANIME_RAW = "1_4"
NYAA_CATEGORY_ALL_ANIME = "1_0"
NYAA_CATEGORY_LIVE_ACTION_ENGLISH = "4_1"
NYAA_CATEGORY_ALL = "0_0"

# Nyaa filter codes
NYAA_FILTER_NONE = "0"
NYAA_FILTER_NO_REMAKES = "1"
NYAA_FILTER_TRUSTED = "2"

# Nyaa RSS namespace
NYAA_NS = {"nyaa": "https://nyaa.si/xmlns/nyaa"}

# Torznab category IDs used to select Nyaa source categories.
TORZNAB_CATEGORY_ANIME = 5070
TORZNAB_CATEGORY_MOVIES_ANIME = 2060
TORZNAB_CATEGORY_LIVE_ACTION_ENGLISH = 100041

TORZNAB_CATEGORY_TO_NYAA = {
    TORZNAB_CATEGORY_ANIME: NYAA_CATEGORY_ANIME_ENGLISH,
    TORZNAB_CATEGORY_MOVIES_ANIME: NYAA_CATEGORY_ANIME_ENGLISH,
    TORZNAB_CATEGORY_LIVE_ACTION_ENGLISH: NYAA_CATEGORY_LIVE_ACTION_ENGLISH,
}


class NyaaClient:
    """Direct client for Nyaa.si RSS feed.

    Searches Nyaa.si directly, allowing for Nyaa-specific filtering, caching,
    and rate limiting.

    Features:
    - Combined query support using Nyaa's | (OR) operator
    - Rate limiting with semaphore and delay between requests
    - Automatic retry with backoff on 429 errors
    """

    def __init__(self):
        self.base_url = settings.NYAA_URL.rstrip("/")
        # Search result cache: {cache_key: (results, timestamp)}
        self._search_cache: Dict[str, Tuple[List[SearchResult], datetime]] = {}
        # Rate limiting
        self._semaphore = asyncio.Semaphore(NYAA_MAX_CONCURRENT_REQUESTS)
        self._last_request_time: float = 0
        self._request_lock = asyncio.Lock()

    def _get_cache_key(
        self, query: str, category: str, filter_code: str, limit: int
    ) -> str:
        """Generate cache key for a search query."""
        return f"nyaa|{query}|{category}|{filter_code}|{limit}"

    def _selected_categories(
        self, torznab_categories: Optional[List[int]] = None
    ) -> List[str]:
        """Return Nyaa categories selected by Torznab category IDs."""
        if not torznab_categories:
            return []

        mapped = [
            nyaa_category
            for category in torznab_categories
            if (nyaa_category := TORZNAB_CATEGORY_TO_NYAA.get(category))
        ]
        return self._dedupe_categories(mapped)

    def _dedupe_categories(self, raw_categories: List[str]) -> List[str]:
        """Remove blank and duplicate Nyaa categories while preserving order."""
        categories: List[str] = []
        seen = set()

        for raw_category in raw_categories:
            category = raw_category.strip()
            if not category or category in seen:
                continue
            seen.add(category)
            categories.append(category)

        return categories

    def _torznab_categories_for_nyaa_category(self, category_id: str) -> List[int]:
        """Map a Nyaa RSS category ID to Torznab categories."""
        if category_id == NYAA_CATEGORY_LIVE_ACTION_ENGLISH:
            return [TORZNAB_CATEGORY_LIVE_ACTION_ENGLISH]
        return [TORZNAB_CATEGORY_ANIME]

    def _get_cached_results(self, cache_key: str) -> Optional[List[SearchResult]]:
        """Get cached results if still valid."""
        if cache_key in self._search_cache:
            results, cached_at = self._search_cache[cache_key]
            age = (datetime.utcnow() - cached_at).total_seconds()
            if age < NYAA_CACHE_TTL:
                logger.debug(f"Nyaa cache hit for '{cache_key}' (age: {age:.1f}s)")
                return results
            else:
                # Cache expired, remove it
                del self._search_cache[cache_key]
        return None

    def _cache_results(self, cache_key: str, results: List[SearchResult]):
        """Cache search results."""
        self._search_cache[cache_key] = (results, datetime.utcnow())
        # Prune old cache entries (keep max 100)
        if len(self._search_cache) > 100:
            oldest_key = min(
                self._search_cache.keys(), key=lambda k: self._search_cache[k][1]
            )
            del self._search_cache[oldest_key]

    def clear_cache(self):
        """Clear the search result cache."""
        self._search_cache.clear()
        logger.debug("Nyaa search cache cleared")

    def _build_rss_url(self, query: str, category: str, filter_code: str) -> str:
        """Build Nyaa RSS search URL.

        Args:
            query: Search query string
            category: Nyaa category code (e.g., "1_2" for English anime)
            filter_code: Nyaa filter code (0=none, 1=no remakes, 2=trusted only)

        Returns:
            Full RSS URL for the search
        """
        encoded_query = quote_plus(query)
        return (
            f"{self.base_url}/?page=rss&q={encoded_query}&c={category}&f={filter_code}"
        )

    def build_combined_query(
        self,
        titles: List[str],
        episodes: Optional[List[int]] = None,
        keywords: Optional[List[str]] = None,
    ) -> str:
        """Build a combined Nyaa search query using | (OR) operator.

        Nyaa search syntax:
        - foo|bar matches foo OR bar
        - "foo bar" matches exact phrase
        - (foo|bar) baz matches (foo OR bar) AND baz

        Args:
            titles: List of title variants to search for
            episodes: Optional list of episode numbers to include
            keywords: Optional list of keywords (e.g., ["OVA", "Special", "Movie"])

        Returns:
            Combined query string optimized for Nyaa search

        Examples:
            titles=["Initial D Fifth Stage", "Initial D"], episodes=[1, 27]
            -> ("Initial D Fifth Stage"|"Initial D") (1|27)

            titles=["Kaguya-sama"], keywords=["OVA", "Special"]
            -> Kaguya-sama (OVA|Special)
        """
        title_terms = [t for t in titles if t.strip()]
        if not title_terms:
            return ""

        # Build title part
        title_part = self._search_group(title_terms)

        # Build episode part if provided
        episode_part = ""
        if episodes:
            unique_eps = sorted(set(episodes))
            if len(unique_eps) == 1:
                episode_part = str(unique_eps[0])
            else:
                episode_part = f"({'|'.join(str(e) for e in unique_eps)})"

        # Build keyword part if provided
        keyword_part = ""
        if keywords:
            unique_kw = [kw for kw in dict.fromkeys(keywords) if kw.strip()]
            if unique_kw:
                keyword_part = self._search_group(unique_kw)

        if '"' in title_part and '"' in keyword_part:
            title_part = self._quoted_group(title_terms)
            keyword_part = self._quoted_group(unique_kw)

        # Combine parts
        parts = [title_part]
        if keyword_part:
            parts.append(keyword_part)
        if episode_part:
            parts.append(episode_part)

        combined = " ".join(parts)

        # Log the combined query for debugging
        logger.debug(f"Built combined Nyaa query: {combined}")

        return combined

    async def _rate_limited_request(
        self, client: httpx.AsyncClient, url: str, max_retries: int = 3
    ) -> httpx.Response:
        """Make a rate-limited request with retry on 429.

        Args:
            client: httpx AsyncClient to use
            url: URL to request
            max_retries: Maximum number of retries on 429

        Returns:
            httpx Response object

        Raises:
            httpx.HTTPError: On non-429 HTTP errors after retries exhausted
        """
        async with self._semaphore:
            # Enforce minimum delay between requests
            async with self._request_lock:
                now = asyncio.get_event_loop().time()
                time_since_last = now - self._last_request_time
                if time_since_last < NYAA_REQUEST_DELAY_SECONDS:
                    await asyncio.sleep(NYAA_REQUEST_DELAY_SECONDS - time_since_last)
                self._last_request_time = asyncio.get_event_loop().time()

            # Make request with retry logic for 429 errors
            last_response = await client.get(url)
            attempt = 0

            while last_response.status_code == 429 and attempt < max_retries:
                attempt += 1
                backoff = attempt * 1.0  # 1s, 2s, 3s
                logger.warning(
                    f"Nyaa rate limited (429), retrying in {backoff}s "
                    f"(attempt {attempt}/{max_retries})"
                )
                await asyncio.sleep(backoff)
                last_response = await client.get(url)

            return last_response

    async def search(
        self,
        query: str,
        limit: Optional[int] = None,
        categories: Optional[
            List[int]
        ] = None,
    ) -> List[SearchResult]:
        """
        Search Nyaa.si RSS feed.

        Args:
            query: Search query
            limit: Maximum results to return (applied after fetch)
            categories: Optional Torznab categories selected by the manager

        Returns:
            List of SearchResult objects
        """
        if limit is None:
            limit = settings.MAX_RESULTS_PER_QUERY

        categories_to_search = self._selected_categories(categories)
        if not categories_to_search:
            logger.info("Nyaa search skipped for %r: no supported category selected", query)
            return []

        if settings.NYAA_TRUSTED_ONLY:
            filter_code = NYAA_FILTER_TRUSTED
        elif settings.NYAA_NO_REMAKES:
            filter_code = NYAA_FILTER_NO_REMAKES
        else:
            filter_code = NYAA_FILTER_NONE

        logger.info(
            "Nyaa search categories for %r: %s",
            query,
            ", ".join(categories_to_search),
        )

        merged: Dict[str, SearchResult] = {}
        for category in categories_to_search:
            category_results = await self._search_category(
                query, category, filter_code, limit
            )
            logger.info(
                "Nyaa category %s search for %r returned %s results",
                category,
                query,
                len(category_results),
            )
            for result in category_results:
                key = result.info_hash or result.guid
                current = merged.get(key)
                if current is None or (result.seeders, result.pub_date) > (
                    current.seeders,
                    current.pub_date,
                ):
                    merged[key] = result

        results = list(merged.values())
        results.sort(key=lambda result: (result.seeders, result.pub_date), reverse=True)
        return results[:limit]

    async def _search_category(
        self, query: str, category: str, filter_code: str, limit: int
    ) -> List[SearchResult]:
        """Search one configured Nyaa category."""
        # Check cache first
        cache_key = self._get_cache_key(query, category, filter_code, limit)
        cached = self._get_cached_results(cache_key)
        if cached is not None:
            logger.info(
                "Nyaa cache hit for %r category %s (%s results)",
                query,
                category,
                len(cached),
            )
            return cached

        # Build RSS URL
        url = self._build_rss_url(query, category, filter_code)

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                logger.info("Nyaa RSS request initiated for category %s", category)

                response = await self._rate_limited_request(client, url)

                logger.debug(
                    f"Nyaa response: status={response.status_code}, content-type={response.headers.get('content-type')}"
                )
                response.raise_for_status()

                # Parse RSS response
                results = self._parse_rss_response(response.text)

                # Apply limit
                if len(results) > limit:
                    results = results[:limit]

                # Sort by seeders (descending) - matching current behavior
                results.sort(key=lambda x: x.seeders, reverse=True)

                # Cache the results
                self._cache_results(cache_key, results)

                # Log sample results
                if results:
                    sample_titles = [r.title for r in results[:3]]
                    logger.info(
                        "Nyaa search %r category %s returned %s results. Sample: %s",
                        query,
                        category,
                        len(results),
                        sample_titles,
                    )
                else:
                    logger.info(
                        "Nyaa search %r category %s returned 0 results",
                        query,
                        category,
                    )

                return results

        except httpx.HTTPError as e:
            logger.error(
                "Nyaa search failed for query %r category %s: %s",
                query,
                category,
                e,
            )
            return []
        except ET.ParseError as e:
            logger.error(
                "Nyaa RSS parse error for query %r category %s: %s",
                query,
                category,
                e,
            )
            return []

    async def search_multi(
        self,
        titles: List[str],
        episodes: Optional[List[int]] = None,
        keywords: Optional[List[str]] = None,
        limit: Optional[int] = None,
        categories: Optional[List[int]] = None,
    ) -> List[SearchResult]:
        """
        Search Nyaa.si using a combined query with multiple titles/episodes.

        Uses Nyaa's | (OR) operator to combine multiple search terms into
        a single query, avoiding rate limiting from multiple requests.

        Args:
            titles: List of anime title variants to search for
            episodes: Optional list of episode numbers to include
            keywords: Optional list of keywords (e.g., ["OVA", "Special"])
            limit: Maximum results to return
            categories: Optional Torznab categories selected by the manager

        Returns:
            List of SearchResult objects

        Example:
            search_multi(
                titles=["Initial D Fifth Stage", "Initial D Second Stage"],
                episodes=[1, 27, 42]
            )
            -> Single query: ("Initial D Fifth Stage"|"Initial D Second Stage") (1|27|42)
        """
        if not titles:
            logger.warning("search_multi called with empty titles list")
            return []

        # Build combined query
        combined_query = self.build_combined_query(titles, episodes, keywords)

        if not combined_query:
            logger.warning("build_combined_query returned empty string")
            return []

        logger.info(f"Nyaa combined search: {combined_query}")

        # Use the standard search method with the combined query
        results = await self.search(combined_query, limit=limit, categories=categories)
        if results or len(titles) <= 1:
            return results

        logger.info(
            "Nyaa combined search returned 0 results; retrying %s title queries",
            len(titles),
        )
        merged: Dict[str, SearchResult] = {}
        for title in titles:
            fallback_query = self._build_plain_title_query(title, episodes, keywords)
            if not fallback_query:
                continue
            title_results = await self.search(
                fallback_query, limit=limit, categories=categories
            )
            for result in title_results:
                key = result.info_hash or result.guid
                current = merged.get(key)
                if current is None or (result.seeders, result.pub_date) > (
                    current.seeders,
                    current.pub_date,
                ):
                    merged[key] = result

        fallback_results = list(merged.values())
        fallback_results.sort(
            key=lambda result: (result.seeders, result.pub_date), reverse=True
        )
        return fallback_results[:limit]

    def _build_plain_title_query(
        self,
        title: str,
        episodes: Optional[List[int]] = None,
        keywords: Optional[List[str]] = None,
    ) -> str:
        """Build an unquoted fallback query for Nyaa's stricter RSS search."""
        parts = [title.strip()]
        if keywords:
            unique_kw = [kw for kw in dict.fromkeys(keywords) if kw.strip()]
            if unique_kw:
                parts.append(self._search_group(unique_kw))
        if episodes:
            unique_eps = sorted(set(episodes))
            parts.append(
                str(unique_eps[0])
                if len(unique_eps) == 1
                else f"({'|'.join(str(episode) for episode in unique_eps)})"
            )
        return " ".join(part for part in parts if part)

    def build_entry_query(self, titles: List[str], episode: int) -> str:
        """Search a named season or cour by its own episode number."""
        # Nyaa matches punctuation literally inside quoted phrases. Metadata
        # often uses a colon where release groups use a spaced dash.
        variants = list(
            dict.fromkeys(
                title.replace(": ", separator)
                for separator in (": ", " - ", " ")
                for title in titles
            )
        )
        return self.build_combined_query(
            variants,
            episodes=[episode],
            keywords=[f"- {episode:02d}", f"S01E{episode:02d}"],
        )

    def build_episode_query(
        self,
        titles: List[str],
        season: int,
        episode: int,
        absolute_episode: Optional[int] = None,
    ) -> str:
        """Build one query for the ways release groups number a TV episode.

        Phrases keep releases of other episodes out of the 75 results that one
        Nyaa RSS response can hold.

        Args:
            titles: List of title variants to search for
            season: Season number
            episode: Episode number within the season
            absolute_episode: Episode number counted from the start of the series

        Returns:
            Query string, or an empty string without titles

        Example:
            titles=["Show"], season=2, episode=1, absolute_episode=13
            -> ("Show"|"Show") ("S02E01"|"S2 - 01"|...|"- 13"|"S01E13") (1|13)
        """
        title_terms = [t for t in titles if t.strip()]
        if not title_terms:
            return ""
        phrases = [
            f"S{season:02d}E{episode:02d}",
            f"S{season} - {episode:02d}",
            f"S{season:02d} - {episode:02d}",
            f"{self._ordinal(season)} Season - {episode:02d}",
            f"Season {season} - {episode:02d}",
        ]
        numbers = [episode]
        if absolute_episode:
            phrases += [f"- {absolute_episode:02d}", f"S01E{absolute_episode:02d}"]
            numbers.append(absolute_episode)
        # Nyaa needs one unquoted term, and every phrase contains one of these.
        unquoted = "|".join(str(number) for number in dict.fromkeys(numbers))
        return (
            f"{self._quoted_group(title_terms)} {self._quoted_group(phrases)} "
            + (f"({unquoted})" if "|" in unquoted else unquoted)
        )

    def build_season_query(
        self,
        titles: List[str],
        season: int,
        episodes: List[int],
        plain_numbers: List[int],
        max_titles: int = 12,
    ) -> str:
        """Build one query for several episodes of a season.

        Args:
            titles: Title variants, most reliable first
            season: Season number
            episodes: Episode numbers to search with a season marker
            plain_numbers: Absolute or cour numbers to search without one
            max_titles: Most title phrases to include

        Returns:
            Query string, or an empty string without titles or numbers
        """
        # Nyaa rejected full episode-style expansions with HTTP 400. Preserve
        # every requested number before adding less common spelling variants.
        variants = list(
            dict.fromkeys(
                title.replace(": ", separator).strip()[:96]
                for separator in (": ", " - ", " ")
                for title in titles
                if title.strip()
            )
        )[:max_titles]
        phrases = [f"S{season:02d}E{n:02d}" for n in episodes]
        phrases.extend(f"- {n:02d}" for n in plain_numbers)
        if not variants or not phrases:
            return ""

        numbers = "|".join(str(n) for n in dict.fromkeys(episodes + plain_numbers))
        suffix = f"({numbers})" if "|" in numbers else numbers

        def build() -> str:
            return (
                f"{self._quoted_group(variants)} {self._quoted_group(phrases)} {suffix}"
            )

        while len(variants) > 2 and len(build()) > 460:
            variants.pop()
        query = build()
        for extras in (
            [f"S{season} - {n:02d}" for n in episodes],
            [f"S01E{n:02d}" for n in plain_numbers],
            [f"S{season:02d} - {n:02d}" for n in episodes],
        ):
            phrases.extend(extras)
            expanded = build()
            if len(expanded) > 460:
                break
            query = expanded
        return query

    def build_long_season_query(self, title: str, numbers: List[int]) -> str:
        """Search a dense run of absolute numbers in one 75-item RSS page.

        The resolution term keeps alternate encodes from filling the page.
        In the first window, "- 10" also matches 100–109. Include the next
        delimiter there. The caller falls back to unrestricted queries when
        the sampled releases don't follow this convention.
        """
        first = 1 in numbers and re.fullmatch(r"[\w ]+", title)
        name = title if first else self._quoted_group([title])
        suffix = " [" if first else ""
        phrases = [f"- {number:02d}{suffix}" for number in numbers]
        return f"{name} {self._quoted_group(phrases)} 1080p"

    def build_adjacent_query(self, title: str, numbers: List[int]) -> str:
        """Join a title to each number so sequels cannot fill the page."""
        phrases = [f"{title} - {number:02d}" for number in numbers]
        marker = re.fullmatch(r"(.+) S(\d{1,2})", title, re.IGNORECASE)
        if marker and 2 * (len(title) + 14) * len(numbers) < 900:
            phrases.extend(
                f"{marker[1]} S{int(marker[2]):02d}E{n:02d}" for n in numbers
            )
        terms = "|".join(str(number) for number in numbers)
        return (
            self._quoted_group(phrases)
            + " "
            + (f"({terms})" if "|" in terms else terms)
        )

    def _ordinal(self, number: int) -> str:
        """Return a number with its English ordinal suffix."""
        if number % 100 in {11, 12, 13}:
            return f"{number}th"
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
        return f"{number}{suffix}"

    def _search_group(self, terms: List[str]) -> str:
        """Join terms with OR. Nyaa finds nothing if only some are quoted."""
        quoted = [self._quote_search_term(term) for term in terms]
        if len(quoted) == 1:
            return quoted[0]
        if any(term.startswith('"') for term in quoted):
            return self._quoted_group(terms)
        return f"({'|'.join(quoted)})"

    def _quoted_group(self, terms: List[str]) -> str:
        """Join quoted terms with OR.

        Nyaa ignores a lone quoted term next to a quoted group, so a single term
        is repeated to make it a group too.
        """
        unique = list(dict.fromkeys(term.replace('"', "").strip() for term in terms))
        if len(unique) == 1:
            unique *= 2
        return "(" + "|".join(f'"{term}"' for term in unique) + ")"

    def _quote_search_term(self, term: str) -> str:
        """Quote a Nyaa search term when it must be matched as a phrase."""
        cleaned = term.replace('"', "").strip()
        if " " in cleaned or any(char in cleaned for char in "|()"):
            return f'"{cleaned}"'
        return cleaned

    def _parse_rss_response(self, xml_text: str) -> List[SearchResult]:
        """Parse Nyaa RSS XML response into SearchResult objects."""
        results: List[SearchResult] = []

        try:
            if not xml_text or not xml_text.strip():
                logger.error("Nyaa returned empty response")
                return results

            root = ET.fromstring(xml_text)
            channel = root.find("channel")
            if channel is None:
                logger.warning("Nyaa RSS response has no channel element")
                return results

            for item in channel.findall("item"):
                try:
                    result = self._parse_item(item)
                    if result:
                        results.append(result)
                except Exception as e:
                    logger.warning(f"Failed to parse Nyaa RSS item: {e}")

        except ET.ParseError as e:
            logger.error(f"Failed to parse Nyaa RSS XML: {e}")
            preview = xml_text[:500] if xml_text else "(empty)"
            logger.error(f"Response preview: {preview}")

        return results

    def _parse_item(self, item: ET.Element) -> Optional[SearchResult]:
        """Parse a single RSS item into SearchResult."""
        title = item.findtext("title", "")
        guid = item.findtext("guid", "")  # View URL (e.g., https://nyaa.si/view/123)
        link = item.findtext("link", "")  # .torrent download URL
        pub_date_str = item.findtext("pubDate", "")

        if not all([title, guid, link]):
            return None

        # Parse Nyaa-specific fields from nyaa namespace
        # Using namespace-aware findtext
        seeders_str = self._get_nyaa_text(item, "seeders", "0")
        leechers_str = self._get_nyaa_text(item, "leechers", "0")
        size_str = self._get_nyaa_text(item, "size", "0 B")
        category_id = self._get_nyaa_text(item, "categoryId", "")
        info_hash = self._get_nyaa_text(item, "infoHash", "")
        trusted = self._get_nyaa_text(item, "trusted", "No")
        remake = self._get_nyaa_text(item, "remake", "No")

        # Parse numeric fields
        try:
            seeders = int(seeders_str)
        except ValueError:
            seeders = 0

        try:
            leechers = int(leechers_str)
        except ValueError:
            leechers = 0

        size = self._parse_size(size_str)
        pub_date = self._parse_date(pub_date_str)

        is_trusted = trusted.lower() == "yes"
        is_remake = remake.lower() == "yes"

        if is_trusted:
            logger.debug(f"Trusted release: {title}")

        return SearchResult(
            title=title,
            original_title=title,
            guid=guid,
            link=link,  # .torrent download URL (user preference)
            info_url=guid,  # View page URL
            pub_date=pub_date,
            size=size,
            seeders=seeders,
            peers=seeders + leechers,
            indexer="nyaa",
            categories=self._torznab_categories_for_nyaa_category(category_id),
            info_hash=info_hash.lower() if info_hash else None,
            nyaa_category_id=category_id,
            trusted=is_trusted,
            remake=is_remake,
        )

    def _get_nyaa_text(self, item: ET.Element, tag: str, default: str = "") -> str:
        """Get text from a nyaa-namespaced element."""
        # Try with namespace
        elem = item.find(f"nyaa:{tag}", NYAA_NS)
        if elem is not None and elem.text:
            return elem.text

        # Fallback: try without namespace (some RSS feeds might not use it properly)
        elem = item.find(tag)
        if elem is not None and elem.text:
            return elem.text

        return default

    def _parse_size(self, size_str: str) -> int:
        """Parse human-readable size to bytes.

        Examples:
            "5.1 GiB" -> 5476083712
            "409.1 MiB" -> 429016268
            "1.2 TiB" -> 1319413953331
        """
        if not size_str:
            return 0

        match = re.match(r"([\d.]+)\s*(TiB|GiB|MiB|KiB|B)", size_str, re.IGNORECASE)
        if not match:
            logger.warning(f"Could not parse size: {size_str}")
            return 0

        value = float(match.group(1))
        unit = match.group(2).lower()

        multipliers = {
            "b": 1,
            "kib": 1024,
            "mib": 1024**2,
            "gib": 1024**3,
            "tib": 1024**4,
        }

        return int(value * multipliers.get(unit, 1))

    def _parse_date(self, date_str: str) -> datetime:
        """Parse RSS date string to datetime.

        Nyaa uses RFC 2822 format: "Tue, 09 Sep 2025 20:24:10 -0000"
        """
        if not date_str:
            return datetime.now(timezone.utc)

        # Try common RSS date formats
        formats = [
            "%a, %d %b %Y %H:%M:%S %z",  # RFC 2822 with timezone
            "%a, %d %b %Y %H:%M:%S GMT",  # RFC 2822 with GMT
            "%a, %d %b %Y %H:%M:%S -0000",  # Nyaa's typical format
            "%Y-%m-%dT%H:%M:%S",  # ISO 8601
            "%Y-%m-%d %H:%M:%S",  # Simple format
        ]

        for fmt in formats:
            try:
                parsed = datetime.strptime(date_str, fmt)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return parsed.astimezone(timezone.utc)
            except ValueError:
                continue

        logger.warning(f"Could not parse date: {date_str}")
        return datetime.now(timezone.utc)


# Singleton instance
nyaa_client = NyaaClient()
