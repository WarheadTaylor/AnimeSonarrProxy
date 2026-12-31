"""Pydantic models for data validation and serialization."""

from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field, field_validator
from datetime import datetime


class SeriesMetadata(BaseModel):
    """Normalized series metadata from Sonarr and external providers."""

    tvdb_id: Optional[int] = None
    tmdb_id: Optional[int] = None
    tvmaze_id: Optional[int] = None
    imdb_id: Optional[str] = None
    title: str
    original_title: Optional[str] = None
    alternate_titles: List[str] = Field(default_factory=list)
    year: Optional[int] = None
    country: Optional[str] = None
    language: Optional[str] = None
    source: str


class SearchResult(BaseModel):
    """Internal search result before Torznab formatting."""

    title: str
    guid: str
    link: str  # Download URL (torrent/magnet)
    info_url: Optional[str] = None  # Info/details page URL
    pub_date: datetime
    size: int
    seeders: int = 0
    peers: int = 0
    indexer: str = ""
    categories: List[int] = Field(default_factory=lambda: [5070])  # TV > Anime
    original_title: Optional[str] = None
    info_hash: Optional[str] = None
    nyaa_category_id: Optional[str] = None
    trusted: bool = False
    remake: bool = False
    protocol: str = "torrent"
    provider_id: Optional[str] = None
    provider_guid: Optional[str] = None
    provider_attrs: Dict[str, str] = Field(default_factory=dict)


class EpisodeInfo(BaseModel):
    """Episode information from Sonarr API."""

    series_id: int
    series_title: str
    season_number: int
    episode_number: int
    absolute_episode_number: Optional[int] = None
    scene_absolute_episode_number: Optional[int] = None
    scene_season_number: Optional[int] = None
    scene_episode_number: Optional[int] = None
    series_year: Optional[int] = None
    air_year: Optional[int] = None
    title: Optional[str] = None
    is_special: bool = False  # True if seasonNumber == 0
    wanted: bool = False
    alternate_titles: List[str] = Field(default_factory=list)

    @field_validator(
        "absolute_episode_number",
        "scene_absolute_episode_number",
        "scene_season_number",
        "scene_episode_number",
        mode="before",
    )
    @classmethod
    def _zero_is_unknown(cls, value: Any) -> Any:
        """Treat a zero optional number as missing, like null."""
        return value or None

    @property
    def search_number(self) -> Optional[int]:
        """Return the number Sonarr sends in an anime ID search."""
        return self.scene_absolute_episode_number or self.absolute_episode_number

    @staticmethod
    def _episode_titles(
        series: Dict[str, Any], season: int, scene_season: Optional[int]
    ) -> List[str]:
        """Keep series aliases and names explicitly scoped to this season."""
        titles = []
        raw = series.get("alternateTitles")
        for item in raw if isinstance(raw, list) else []:
            if isinstance(item, str):
                titles.append(item)
                continue
            if not isinstance(item, dict):
                continue
            tvdb = item.get("seasonNumber")
            scene = item.get("sceneSeasonNumber")
            if tvdb not in (None, -1, season) or scene not in (None, -1, season):
                continue
            if scene == season and scene_season and scene_season != season:
                continue
            title = item.get("title") or item.get("name")
            if isinstance(title, str):
                titles.append(title)
        return titles

    @classmethod
    def from_sonarr_response(
        cls, episode: Dict[str, Any], series: Dict[str, Any]
    ) -> "EpisodeInfo":
        """Create EpisodeInfo from Sonarr API response."""
        season_num = episode.get("seasonNumber", 0)
        air_year = str(episode.get("airDate") or episode.get("airDateUtc") or "")[:4]
        return cls(
            series_id=episode.get("seriesId", 0),
            series_title=series.get("title", ""),
            season_number=season_num,
            episode_number=episode.get("episodeNumber", 0),
            absolute_episode_number=episode.get("absoluteEpisodeNumber"),
            scene_absolute_episode_number=episode.get("sceneAbsoluteEpisodeNumber"),
            scene_season_number=episode.get("sceneSeasonNumber"),
            scene_episode_number=episode.get("sceneEpisodeNumber"),
            series_year=series.get("year") or None,
            air_year=int(air_year) if air_year.isdecimal() else None,
            title=episode.get("title"),
            is_special=(season_num == 0),
            wanted=episode.get("monitored") is True and episode.get("hasFile") is False,
            alternate_titles=cls._episode_titles(
                series, season_num, episode.get("sceneSeasonNumber")
            ),
        )
