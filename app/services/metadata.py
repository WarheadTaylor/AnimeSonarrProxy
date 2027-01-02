"""Resolve manager requests into search contexts for Nyaa."""

import logging
import re
from dataclasses import dataclass, field, replace
from typing import FrozenSet, List, Optional, Tuple

from app.config import settings
from app.models import EpisodeInfo, SeriesMetadata
from app.services.anime_db import SeriesMatch, anime_db
from app.services.radarr import radarr_client
from app.services.sonarr import sonarr_client
from app.services.thexem import thexem_client
from app.services.tmdb import tmdb_client
from app.services.tvmaze import tvmaze_client

logger = logging.getLogger(__name__)

# Higher episode numbers can continue through a TVDB season boundary.
MAX_SEASONAL_EPISODE = 30
ALIAS_SEASON = re.compile(
    r"\s+(?:S(\d{1,2})|Season (\d{1,2})|(\d{1,2})(?:st|nd|rd|th) Season)$",
    re.IGNORECASE,
)


@dataclass
class TvSearchContext:
    """Resolved metadata for a Sonarr episode search."""

    tvdb_id: int
    season: int
    episode: int
    absolute_episode: Optional[int]
    search_titles: list[str]
    returned_title: str
    episode_title: Optional[str] = None
    is_special: bool = False
    is_live_action: bool = False
    year: Optional[int] = None
    # Search titles that no manager or external provider supplied.
    local_titles: list[str] = field(default_factory=list)
    # Titles for the whole series, only safe to search with a season number.
    series_titles: list[str] = field(default_factory=list)
    # A season or cour can have its own release name and restart at episode 1.
    entry_titles: list[str] = field(default_factory=list)
    entry_episode: Optional[int] = None
    absolute_is_series_wide: bool = False
    # A first-season episode is searched by its season number, because Sonarr's
    # absolute number differs and no scene number confirms it.
    scene_number_override: bool = False
    first_season_years: List[int] = field(default_factory=list)
    # Only use these Sonarr aliases after checking the full release name.
    alternate_titles: List[str] = field(default_factory=list)
    wanted: bool = False
    # Every regular season and episode number that Sonarr has for the series.
    known_episodes: FrozenSet[Tuple[int, int]] = frozenset()
    # Titles of other later seasons, such as "Kakegurui XX" in a season 1 search.
    other_season_titles: List[str] = field(default_factory=list)

    def without_restarted_absolute(self) -> "TvSearchContext":
        """Drop an absolute number that TheXEM restarted in a later season.

        Under the series title, that number is a first-season episode. It is only
        safe under a mapped entry name.
        """
        if (
            self.is_special
            or self.is_live_action
            or self.absolute_is_series_wide
            or self.season <= 1
            or not self.absolute_episode
            or self.absolute_episode > self.episode
        ):
            return self
        return replace(self, absolute_episode=None)

    @property
    def confirmed_titles(self) -> list[str]:
        """Return search titles supplied by a manager or external provider."""
        return [t for t in self.search_titles if t not in self.local_titles]

    @property
    def known_titles(self) -> list[str]:
        """Return every title that can name the requested series or entry."""
        return list(
            dict.fromkeys(
                [
                    self.returned_title,
                    *self.search_titles,
                    *self.series_titles,
                    *self.entry_titles,
                ]
            )
        )


@dataclass
class MovieSearchContext:
    """Resolved metadata for a Radarr movie search."""

    search_titles: list[str]
    returned_title: str
    year: Optional[int] = None
    tmdb_id: Optional[int] = None
    imdb_id: Optional[str] = None
    # Search titles that neither the request nor Radarr supplied.
    local_titles: list[str] = field(default_factory=list)

    @property
    def confirmed_titles(self) -> list[str]:
        """Return search titles supplied by the request or Radarr."""
        return [t for t in self.search_titles if t not in self.local_titles]


class MetadataResolver:
    """Resolves Sonarr and Radarr identifiers into Nyaa search metadata."""

    async def resolve_tv(
        self, tvdb_id: int, season: int, episode: int, is_live_action: bool = False
    ) -> Optional[TvSearchContext]:
        """Resolve a TVDB season/episode request."""
        episode_info = None
        series_metadata = None
        known_episodes: FrozenSet[Tuple[int, int]] = frozenset()
        if sonarr_client.is_configured():
            episode_info = await sonarr_client.get_episode_by_season_episode(
                tvdb_id, season, episode
            )
            if is_live_action:
                series_metadata = await sonarr_client.get_series_metadata_by_tvdb_id(
                    tvdb_id
                )
            elif episode_info:
                known_episodes = await sonarr_client.get_episode_numbers(tvdb_id)

        return await self._tv_context(
            tvdb_id,
            season,
            episode,
            episode_info,
            series_metadata,
            is_live_action,
            known_episodes=known_episodes,
        )

    async def resolve_season(self, tvdb_id: int, season: int) -> List[TvSearchContext]:
        """Build regular episode contexts from a single cached Sonarr snapshot."""
        if season <= 0 or not sonarr_client.is_configured():
            return []
        episodes = await sonarr_client.get_season_episodes(tvdb_id, season)
        known_episodes = await sonarr_client.get_episode_numbers(tvdb_id)
        contexts = []
        for info in episodes:
            context = await self._tv_context(
                tvdb_id,
                season,
                info.episode_number,
                info,
                None,
                False,
                lookup_xem=False,
                known_episodes=known_episodes,
            )
            if context is not None:
                contexts.append(context)
        return sorted(contexts, key=lambda item: item.episode)

    async def _tv_context(
        self,
        tvdb_id: int,
        season: int,
        episode: int,
        episode_info: Optional[EpisodeInfo],
        series_metadata: Optional[SeriesMetadata],
        is_live_action: bool,
        *,
        lookup_xem: bool = True,
        known_episodes: FrozenSet[Tuple[int, int]] = frozenset(),
    ) -> Optional[TvSearchContext]:
        """Resolve one episode, avoiding remote lookups during a season search."""
        titles: list[str] = []
        if series_metadata:
            titles = self._prepend_unique(
                titles,
                series_metadata.title,
                series_metadata.original_title,
                *series_metadata.alternate_titles,
            )
        if episode_info and episode_info.series_title:
            titles = self._prepend_unique(titles, episode_info.series_title)

        external_metadata = []
        if is_live_action and settings.DRAMA_METADATA_ENABLED:
            external_metadata = await self._drama_metadata(tvdb_id, series_metadata)
            for metadata in external_metadata:
                titles = self._prepend_unique(
                    titles,
                    metadata.title,
                    metadata.original_title,
                    *metadata.alternate_titles,
                )

        local_match = anime_db.get_series(tvdb_id, season, episode)
        if not titles and not local_match:
            logger.warning("TVDB %s could not be resolved to search titles", tvdb_id)
            return None

        absolute_episode = None
        scene_number_override = False
        first_season_years = []
        counts_whole_series = is_live_action
        if not is_live_action:
            if season == 1 and not (local_match and local_match.entry_titles):
                series_year = episode_info.series_year if episode_info else None
                if not series_year and local_match:
                    series_year = local_match.year
                air_year = episode_info.air_year if episode_info else None
                first_season_years = [y for y in (series_year, air_year) if y]
            if season == 1 and episode_info:
                absolute = episode_info.absolute_episode_number
                scene = episode_info.scene_absolute_episode_number
                if absolute:
                    # The offset usually counts specials, which release groups
                    # leave out. Use it only if the scene number agrees.
                    scene_number_override = absolute not in (episode, scene)
                else:
                    # A separate cour may be scene season 2 with numbering reset
                    # to 1. Never pair that number with the parent series title.
                    scene_number_override = (
                        scene == episode
                        and episode_info.scene_season_number in (None, 1)
                        and episode_info.scene_episode_number in (None, episode)
                    )
            if scene_number_override:
                absolute_episode = episode
                counts_whole_series = True
            elif episode_info and episode_info.absolute_episode_number:
                absolute_episode = episode_info.absolute_episode_number
                counts_whole_series = True
            elif season == 0 and not titles and local_match:
                absolute_episode = local_match.entry_episode
            elif lookup_xem:
                absolute_episode = await self._absolute_episode(
                    tvdb_id, season, episode
                )
                if season == 1 and absolute_episode and absolute_episode < episode:
                    # The number restarted in a later cour. Only the named entry
                    # can use it; under the series title it is another episode.
                    absolute_episode = None
                    scene_number_override = True
            if absolute_episode is None and season == 1:
                absolute_episode = episode
                counts_whole_series = True
            if absolute_episode == episode and episode > MAX_SEASONAL_EPISODE:
                counts_whole_series = True

        if (
            not counts_whole_series
            and season > 1
            and absolute_episode
            and absolute_episode <= episode
            and local_match
            and (local_match.entry_titles or local_match.season_aliases)
            and local_match.entry_episode is None
        ):
            # A stale or ambiguous mapping cannot confirm TheXEM's restarted
            # number. Explicit season markers still identify the episode.
            absolute_episode = None

        if not is_live_action and absolute_episode is None and season != 0:
            logger.info(
                "TVDB %s S%02dE%02d has no confident absolute episode; "
                "searching by season only",
                tvdb_id,
                season,
                episode,
            )

        confirmed_titles = titles
        returned_title = titles[0] if titles else ""
        if local_match:
            returned_title = returned_title or local_match.series_title
            titles = self._dedupe(
                titles
                + self._local_tv_titles(
                    local_match, season, episode, absolute_episode, counts_whole_series
                )
            )
        if not titles:
            logger.warning(
                "TVDB %s S%02dE%02d has no title that fits its episode number",
                tvdb_id,
                season,
                episode,
            )
            return None
        titles = titles[:8] if is_live_action else titles[:4]

        return TvSearchContext(
            tvdb_id=tvdb_id,
            season=season,
            episode=episode,
            absolute_episode=absolute_episode,
            episode_title=episode_info.title if episode_info else None,
            search_titles=titles,
            returned_title=self._returned_tv_title(
                episode_info, series_metadata, returned_title
            ),
            is_special=season == 0 or bool(episode_info and episode_info.is_special),
            is_live_action=is_live_action,
            year=self._metadata_year(
                series_metadata,
                external_metadata,
                # A local year must not reject releases of a confirmed title.
                None if confirmed_titles else local_match,
            ),
            local_titles=[t for t in titles if t not in confirmed_titles],
            series_titles=local_match.series_titles if local_match else [],
            entry_titles=local_match.entry_titles if local_match else [],
            entry_episode=local_match.entry_episode if local_match else None,
            absolute_is_series_wide=counts_whole_series,
            scene_number_override=scene_number_override,
            first_season_years=first_season_years,
            alternate_titles=(
                self._anime_aliases(episode_info, first_season_years)
                if episode_info and season > 0 and not is_live_action
                else []
            ),
            wanted=bool(episode_info and episode_info.wanted),
            known_episodes=known_episodes,
            other_season_titles=local_match.other_season_titles if local_match else [],
        )

    def _anime_aliases(self, info: EpisodeInfo, years: List[int]) -> List[str]:
        """Extract short names, requiring a matching marker for later seasons."""
        aliases = []
        for alias in self._dedupe(info.alternate_titles):
            marker = ALIAS_SEASON.search(alias)
            if marker:
                if next(int(n) for n in marker.groups() if n) != info.season_number:
                    continue
                alias = alias[: marker.start()]
            if len(alias) > 96 or alias.isdecimal():
                continue
            if (
                info.season_number == 1
                and alias.casefold() == info.series_title.casefold()
            ):
                continue
            if re.search(r"\b(?:OVA|OAD|Special|Movie)s?\b", alias, re.I):
                continue
            if years and any(
                int(year) not in years
                for year in re.findall(r"\b((?:19|20)\d{2})\b", alias)
            ):
                continue
            aliases.append(alias)
        return sorted(self._dedupe(aliases), key=len)

    def _local_tv_titles(
        self,
        match: SeriesMatch,
        season: int,
        episode: int,
        absolute_episode: Optional[int],
        counts_whole_series: bool,
    ) -> list[str]:
        """Choose local titles that fit the way the episode number is counted.

        Sonarr's absolute number counts from the start of the series. TheXEM's
        number counts inside one AniDB entry, so it restarts at 1 for most
        seasons. Searching the series title with a restarted number would
        return an episode from season 1.
        """
        if counts_whole_series and season != 0:
            return match.entry_titles + match.series_titles
        if match.entry_episode is not None and match.entry_episode == absolute_episode:
            return match.entry_titles + match.season_aliases
        if season == 0:
            return []
        if absolute_episode is None:
            # Only season numbers can match, so the series title is safe.
            return match.entry_titles + match.series_titles
        if absolute_episode > episode or (season == 1 and absolute_episode == episode):
            return match.series_titles
        return []

    async def resolve_movie(
        self,
        tmdb_id: Optional[int],
        imdb_id: Optional[str],
        query: Optional[str],
        year: Optional[int],
    ) -> Optional[MovieSearchContext]:
        """Resolve a Radarr movie request."""
        if imdb_id and not imdb_id.startswith("tt"):
            imdb_id = f"tt{imdb_id}"

        movie_info = None
        if tmdb_id and radarr_client.is_configured():
            movie_info = await radarr_client.get_movie_by_tmdb_id(tmdb_id)
        elif imdb_id and radarr_client.is_configured():
            movie_info = await radarr_client.get_movie_by_imdb_id(imdb_id)

        local_match = anime_db.get_movie(tmdb_id, imdb_id)
        titles: list[str] = []
        if movie_info:
            titles = self._prepend_unique(
                titles,
                movie_info.title,
                movie_info.original_title,
                *movie_info.alternative_titles,
            )
            year = year or movie_info.year
            tmdb_id = tmdb_id or movie_info.tmdb_id
            imdb_id = imdb_id or movie_info.imdb_id

        if query:
            titles = self._prepend_unique(titles, query)

        confirmed_titles = titles
        returned_title = titles[0] if titles else ""
        if local_match:
            if not confirmed_titles:
                # A local year must not reject releases of a confirmed title.
                year = year or local_match.year
                returned_title = local_match.title
            titles = self._dedupe(titles + local_match.titles)

        if not titles:
            logger.warning("Movie request could not be resolved to search titles")
            return None

        titles = titles[:4]
        return MovieSearchContext(
            search_titles=titles,
            returned_title=movie_info.title if movie_info else returned_title,
            year=year,
            tmdb_id=tmdb_id,
            imdb_id=imdb_id,
            local_titles=[t for t in titles if t not in confirmed_titles],
        )

    async def _absolute_episode(
        self, tvdb_id: int, season: int, episode: int
    ) -> Optional[int]:
        if season == 0:
            return episode
        try:
            return await thexem_client.tvdb_to_anidb_episode(tvdb_id, season, episode)
        except Exception as exc:
            logger.warning("TheXEM episode lookup failed for TVDB %s: %s", tvdb_id, exc)
            return None

    async def _drama_metadata(
        self, tvdb_id: int, series_metadata: Optional[SeriesMetadata]
    ) -> list[SeriesMetadata]:
        metadata = []
        source_order = settings.DRAMA_METADATA_SOURCE_ORDER or []
        for source in source_order:
            normalized_source = str(source).casefold()
            if normalized_source == "sonarr":
                continue
            if normalized_source == "tmdb":
                tmdb_metadata = await self._tmdb_metadata(tvdb_id, series_metadata)
                if tmdb_metadata:
                    metadata.append(tmdb_metadata)
                continue
            if normalized_source == "tvmaze":
                tvmaze_metadata = await self._tvmaze_metadata(tvdb_id, series_metadata)
                if tvmaze_metadata:
                    metadata.append(tvmaze_metadata)
                continue
            logger.warning("Ignoring unknown drama metadata source %r", source)
        return metadata

    async def _tmdb_metadata(
        self, tvdb_id: int, series_metadata: Optional[SeriesMetadata]
    ) -> Optional[SeriesMetadata]:
        if not tmdb_client.is_configured():
            return None
        if series_metadata and series_metadata.tmdb_id:
            metadata = await tmdb_client.get_tv(series_metadata.tmdb_id)
            if metadata:
                return metadata
        metadata = await tmdb_client.find_tv_by_tvdb_id(tvdb_id)
        if metadata:
            return metadata
        if series_metadata and series_metadata.imdb_id:
            return await tmdb_client.find_tv_by_imdb_id(series_metadata.imdb_id)
        return None

    async def _tvmaze_metadata(
        self, tvdb_id: int, series_metadata: Optional[SeriesMetadata]
    ) -> Optional[SeriesMetadata]:
        if series_metadata and series_metadata.tvmaze_id:
            metadata = await tvmaze_client.get_show(series_metadata.tvmaze_id)
            if metadata:
                return metadata
        metadata = await tvmaze_client.lookup_by_tvdb_id(tvdb_id)
        if metadata:
            return metadata
        if series_metadata and series_metadata.imdb_id:
            return await tvmaze_client.lookup_by_imdb_id(series_metadata.imdb_id)
        return None

    def _returned_tv_title(
        self, episode_info, series_metadata: Optional[SeriesMetadata], fallback: str
    ) -> str:
        if episode_info and episode_info.series_title:
            return episode_info.series_title
        if series_metadata and series_metadata.title:
            return series_metadata.title
        return fallback

    def _metadata_year(
        self,
        series_metadata: Optional[SeriesMetadata],
        external_metadata: list[SeriesMetadata],
        local_match: Optional[SeriesMatch],
    ) -> Optional[int]:
        if series_metadata and series_metadata.year:
            return series_metadata.year
        for metadata in external_metadata:
            if metadata.year:
                return metadata.year
        return local_match.year if local_match else None

    def _prepend_unique(
        self, titles: list[str], *candidates: Optional[str]
    ) -> list[str]:
        merged = [candidate for candidate in candidates if candidate]
        merged.extend(titles)
        return self._dedupe(merged)

    def _dedupe(self, titles) -> list[str]:
        seen: set[str] = set()
        unique: list[str] = []
        for title in titles:
            cleaned = " ".join(str(title).split())
            key = cleaned.casefold()
            if cleaned and key not in seen:
                seen.add(key)
                unique.append(cleaned)
        return unique


metadata_resolver = MetadataResolver()
