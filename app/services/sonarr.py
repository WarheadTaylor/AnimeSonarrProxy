"""Sonarr API client for episode metadata lookup."""

import asyncio
import logging
from collections import defaultdict
from time import monotonic
from typing import Any, DefaultDict, Dict, FrozenSet, List, Optional, Tuple

import httpx

from app.config import settings
from app.models import EpisodeInfo, SeriesMetadata
from app.services.expiring_cache import ExpiringCache

logger = logging.getLogger(__name__)

# Seconds before another missing episode of the same series triggers a refetch.
# Sonarr sends several searches per episode.
MISS_REFETCH_COOLDOWN = 60.0


class SonarrClient:
    """Client for Sonarr API v3.

    Used to get accurate episode metadata (season/episode numbers, specials)
    when Sonarr sends requests with absolute episode numbers.
    """

    def __init__(self):
        self._base_url: Optional[str] = None
        self._api_key: Optional[str] = None
        self._series_cache = ExpiringCache("Sonarr series TVDB")
        self._episodes_cache = ExpiringCache("Sonarr episodes for series ID")
        self._last_miss: Dict[int, float] = {}  # tvdb_id -> confirmed miss time
        self._miss_locks: DefaultDict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    def configure(self, base_url: Optional[str], api_key: Optional[str]):
        """Configure the Sonarr client with URL and API key."""
        if base_url and api_key:
            self._base_url = base_url.rstrip("/")
            self._api_key = api_key
            logger.info(f"Sonarr client configured: {self._base_url}")
        else:
            self._base_url = None
            self._api_key = None
            logger.info("Sonarr client not configured (missing URL or API key)")

    def is_configured(self) -> bool:
        """Check if Sonarr integration is enabled and configured."""
        return bool(self._base_url and self._api_key)

    async def _get_list(
        self, path: str, params: Dict[str, Any], timeout: float
    ) -> List[Dict[str, Any]]:
        """Request a Sonarr list endpoint, raising on any unusable response."""
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(
                f"{self._base_url}/api/v3/{path}",
                params=params,
                headers={"X-Api-Key": self._api_key},
            )
            response.raise_for_status()
            data = response.json()
        if not isinstance(data, list):
            raise ValueError(f"expected a list from /{path}")
        return data

    async def get_series_by_tvdb_id(
        self, tvdb_id: int, newer_than: Optional[float] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Get series information from Sonarr by TVDB ID.

        Args:
            tvdb_id: TVDB series ID
            newer_than: Refetch data cached before this monotonic time

        Returns:
            Series data dict or None if not found
        """
        if not self.is_configured():
            return None

        async def fetch() -> Optional[Dict[str, Any]]:
            series_list = await self._get_list("series", {"tvdbId": tvdb_id}, 10.0)
            if not series_list:
                logger.debug(f"No series found in Sonarr for TVDB {tvdb_id}")
                return None
            series = series_list[0]
            logger.info(
                f"Found series in Sonarr: '{series.get('title')}' "
                f"(ID: {series.get('id')}, TVDB: {tvdb_id})"
            )
            return series

        return await self._series_cache.get(tvdb_id, fetch, newer_than)

    async def get_series_metadata_by_tvdb_id(
        self, tvdb_id: int
    ) -> Optional[SeriesMetadata]:
        """Get normalized series metadata from Sonarr by TVDB ID."""
        series = await self.get_series_by_tvdb_id(tvdb_id)
        if not series:
            return None

        title = series.get("title")
        if not title:
            return None

        alternate_titles = self._alternate_titles(series.get("alternateTitles"))
        original_title = series.get("originalTitle")
        if original_title:
            alternate_titles.append(original_title)

        imdb_id = series.get("imdbId")
        if imdb_id and not str(imdb_id).startswith("tt"):
            imdb_id = f"tt{imdb_id}"

        return SeriesMetadata(
            tvdb_id=series.get("tvdbId") or tvdb_id,
            tmdb_id=series.get("tmdbId"),
            tvmaze_id=series.get("tvMazeId"),
            imdb_id=imdb_id,
            title=title,
            original_title=original_title,
            alternate_titles=self._dedupe_titles(alternate_titles),
            year=series.get("year"),
            country=series.get("country"),
            language=series.get("language")
            if isinstance(series.get("language"), str)
            else None,
            source="sonarr",
        )

    def _alternate_titles(self, raw_titles: Any) -> List[str]:
        """Normalize Sonarr alternate title shapes into plain strings."""
        titles: List[str] = []
        for item in raw_titles if isinstance(raw_titles, list) else []:
            if isinstance(item, str):
                titles.append(item)
            elif isinstance(item, dict):
                title = item.get("title") or item.get("name")
                if title:
                    titles.append(str(title))
        return titles

    def _dedupe_titles(self, titles: List[str]) -> List[str]:
        """Deduplicate normalized titles while preserving order."""
        seen = set()
        unique = []
        for title in titles:
            cleaned = " ".join(str(title).split())
            key = cleaned.casefold()
            if cleaned and key not in seen:
                seen.add(key)
                unique.append(cleaned)
        return unique

    async def get_episodes_by_series_id(self, series_id: int) -> List[Dict[str, Any]]:
        """
        Get all episodes for a series from Sonarr.

        Args:
            series_id: Sonarr series ID

        Returns:
            List of episode data dicts
        """
        return await self._load_episodes(series_id) or []

    async def _load_episodes(
        self, series_id: int, newer_than: Optional[float] = None
    ) -> Optional[List[Dict[str, Any]]]:
        """Get a series' episodes, or None if they could not be fetched."""
        if not self.is_configured():
            return None

        async def fetch() -> List[Dict[str, Any]]:
            episodes = await self._get_list("episode", {"seriesId": series_id}, 15.0)
            logger.info(f"Retrieved {len(episodes)} episodes for series ID {series_id}")
            return episodes

        return await self._episodes_cache.get(series_id, fetch, newer_than)

    async def _load_series_and_episodes(
        self, tvdb_id: int, newer_than: Optional[float] = None
    ) -> Optional[Tuple[Dict[str, Any], List[Dict[str, Any]]]]:
        """Get a series with its episodes, or None if either is unavailable."""
        series = await self.get_series_by_tvdb_id(tvdb_id, newer_than)
        if not series or not series.get("id"):
            return None
        episodes = await self._load_episodes(series["id"], newer_than)
        return None if episodes is None else (series, episodes)

    async def get_season_episodes(self, tvdb_id: int, season: int) -> List[EpisodeInfo]:
        """Read one season from the cached Sonarr series and episode list."""
        loaded = await self._load_series_and_episodes(tvdb_id)
        if loaded is None:
            return []
        series, episodes = loaded
        return [
            EpisodeInfo.from_sonarr_response(item, series)
            for item in episodes
            if item.get("seasonNumber") == season
            and (item.get("episodeNumber") or 0) > 0
        ]

    async def get_episode_numbers(self, tvdb_id: int) -> FrozenSet[Tuple[int, int]]:
        """Return the season and episode numbers of every regular episode.

        Args:
            tvdb_id: TVDB series ID

        Returns:
            Season and episode pairs, empty if Sonarr does not know the series
        """
        loaded = await self._load_series_and_episodes(tvdb_id)
        if loaded is None:
            return frozenset()
        return frozenset(
            (item["seasonNumber"], item["episodeNumber"])
            for item in loaded[1]
            if item.get("seasonNumber") and item.get("episodeNumber")
        )

    async def get_episode_by_absolute_number(
        self, tvdb_id: int, absolute_ep: int
    ) -> Optional[EpisodeInfo]:
        """
        Find episode information by the number in Sonarr's anime ID search.

        Sonarr sends the scene absolute number, or the absolute number when the
        episode has no scene number. Scene numbers can restart each season.

        Args:
            tvdb_id: TVDB series ID
            absolute_ep: Number sent by Sonarr

        Returns:
            EpisodeInfo with season/episode details, or None if no episode or more
            than one episode has this number
        """
        if not self.is_configured():
            logger.debug("Sonarr not configured, skipping episode lookup")
            return None

        # Get series first
        series = await self.get_series_by_tvdb_id(tvdb_id)
        if not series:
            logger.debug(f"Series TVDB {tvdb_id} not found in Sonarr")
            return None

        series_id = series.get("id")
        if not series_id:
            return None

        # Get all episodes for the series
        episodes = await self.get_episodes_by_series_id(series_id)
        if not episodes:
            logger.debug(f"No episodes found for series ID {series_id}")
            return None

        matches = [
            info
            for episode in episodes
            if (
                info := EpisodeInfo.from_sonarr_response(episode, series)
            ).search_number
            == absolute_ep
        ]
        if len(matches) == 1:
            episode_info = matches[0]
            logger.info(
                f"Found episode in Sonarr: TVDB {tvdb_id} abs {absolute_ep} -> "
                f"S{episode_info.season_number:02d}E{episode_info.episode_number:02d} "
                f"(special={episode_info.is_special})"
            )
            return episode_info
        if matches:
            names = ", ".join(
                f"S{m.season_number:02d}E{m.episode_number:02d}" for m in matches
            )
            logger.info(
                f"Number {absolute_ep} is ambiguous for TVDB {tvdb_id}: {names}"
            )
            return None

        # If no absolute match, try matching by episode number for non-anime series
        # Some series might not have absolute numbering
        series_type = series.get("seriesType", "standard")
        if series_type != "anime":
            logger.debug(
                f"Series {tvdb_id} is type '{series_type}', "
                f"absolute ep {absolute_ep} not found"
            )

        logger.debug(
            f"Episode with absolute number {absolute_ep} not found for TVDB {tvdb_id}"
        )
        return None

    async def get_episode_by_season_episode(
        self, tvdb_id: int, season: int, episode: int
    ) -> Optional[EpisodeInfo]:
        """
        Find episode information by TVDB ID and season/episode numbers.

        Sonarr may have learned about the episode after its list was cached, so a
        miss refetches the series and its episodes once, unless this lookup already
        fetched them or the series had a miss within MISS_REFETCH_COOLDOWN.

        Args:
            tvdb_id: TVDB series ID
            season: Season number
            episode: Episode number within season

        Returns:
            EpisodeInfo with full details, or None if not found
        """
        if not self.is_configured():
            return None

        started = monotonic()
        loaded = await self._load_series_and_episodes(tvdb_id)
        if loaded is None:
            return None
        found = self._match_season_episode(loaded, season, episode)
        if found:
            return found

        async with self._miss_locks[tvdb_id]:
            last_miss = self._last_miss.get(tvdb_id)
            refetch = (
                last_miss is None or monotonic() - last_miss >= MISS_REFETCH_COOLDOWN
            )
            # Look again even without a refetch: another lookup may have just done one.
            loaded = await self._load_series_and_episodes(
                tvdb_id, newer_than=started if refetch else None
            )
            found = self._match_season_episode(loaded, season, episode)
            if refetch and not found:
                self._last_miss[tvdb_id] = monotonic()

        if not found:
            logger.debug(
                f"Episode S{season:02d}E{episode:02d} not found for TVDB {tvdb_id}"
            )
        return found

    def _match_season_episode(
        self,
        loaded: Optional[Tuple[Dict[str, Any], List[Dict[str, Any]]]],
        season: int,
        episode: int,
    ) -> Optional[EpisodeInfo]:
        """Pick an episode by season and episode number."""
        if loaded is None:
            return None
        series, episodes = loaded
        for ep in episodes:
            if ep.get("seasonNumber") == season and ep.get("episodeNumber") == episode:
                return EpisodeInfo.from_sonarr_response(ep, series)
        return None

    async def get_wanted_episodes_by_episode_number(
        self, tvdb_id: int, episode_num: int
    ) -> List[EpisodeInfo]:
        """
        Find all wanted (monitored + missing) episodes with the given episode number.

        When Sonarr sends q=01 without season info, it's the episode number within
        a season, not the absolute number. This method finds ALL seasons' episodes
        that match and are wanted (e.g., both S02E01 and S03E01 if both are missing).

        Args:
            tvdb_id: TVDB series ID
            episode_num: Episode number within season (e.g., 1 for S2E01)

        Returns:
            List of EpisodeInfo for all wanted episodes with that episode number.
            Returns empty list if none found.
        """
        if not self.is_configured():
            return []

        series = await self.get_series_by_tvdb_id(tvdb_id)
        if not series:
            return []

        series_id = series.get("id")
        if not series_id:
            return []

        episodes = await self.get_episodes_by_series_id(series_id)
        if not episodes:
            return []

        # Find all episodes with the matching episode number (could be S1E01, S2E01, etc.)
        candidates = []
        for ep in episodes:
            if ep.get("episodeNumber") == episode_num and ep.get("seasonNumber", 0) > 0:
                candidates.append(ep)

        if not candidates:
            logger.debug(
                f"No episodes with episodeNumber={episode_num} found for TVDB {tvdb_id}"
            )
            return []

        candidate_names = [
            f"S{ep.get('seasonNumber')}E{ep.get('episodeNumber')}" for ep in candidates
        ]
        logger.debug(
            f"Found {len(candidates)} episodes with episodeNumber={episode_num}: {candidate_names}"
        )

        # Filter to monitored episodes without files (wanted/missing)
        wanted = [
            ep
            for ep in candidates
            if ep.get("monitored", False) and not ep.get("hasFile", True)
        ]

        if wanted:
            # Return ALL wanted episodes (could be multiple seasons)
            results = [EpisodeInfo.from_sonarr_response(ep, series) for ep in wanted]
            wanted_names = [
                f"S{e.season_number:02d}E{e.episode_number:02d}(abs={e.absolute_episode_number})"
                for e in results
            ]
            logger.info(
                f"Found {len(results)} wanted episodes for episodeNumber={episode_num}: {wanted_names}"
            )
            return results

        # No wanted episodes - fall back to the most recent season's episode
        # (User might be re-searching for an episode they already have)
        candidates.sort(key=lambda x: x.get("seasonNumber", 0), reverse=True)
        best_match = candidates[0]
        episode_info = EpisodeInfo.from_sonarr_response(best_match, series)
        logger.info(
            f"No wanted episodes, using most recent: TVDB {tvdb_id} episodeNumber={episode_num} -> "
            f"S{episode_info.season_number:02d}E{episode_info.episode_number:02d} "
            f"(abs={episode_info.absolute_episode_number})"
        )
        return [episode_info]

    def clear_cache(self):
        """Clear all cached data."""
        self._series_cache.clear()
        self._episodes_cache.clear()
        self._last_miss.clear()
        logger.debug("Sonarr cache cleared")


# Singleton instance
sonarr_client = SonarrClient()
