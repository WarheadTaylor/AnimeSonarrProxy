"""Local anime title lookup by TVDB, TMDB movie, and IMDb ID.

Fribb/anime-lists maps those IDs to AniDB, MyAnimeList, and AniList entries but
has no titles. anime-offline-database has titles but none of the manager IDs.
Both files are stored as downloaded and joined in memory at startup.
"""

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

READ_CHUNK_CHARS = 1 << 20
MAX_ENTRY_CHARS = 8 << 20
MIN_TITLE_LENGTH = 3

# Fribb merges its sources on the AniDB ID, so that ID is the best evidence.
JOIN_FIELDS = (
    ("anidb.net", "anidb_id"),
    ("myanimelist.net", "mal_id"),
    ("anilist.co", "anilist_id"),
)
SOURCE_ID = re.compile(r"(anidb\.net|myanimelist\.net|anilist\.co)/\D*(\d+)")
SERIES_KINDS = {"TV", "ONA", "UNKNOWN"}


def iter_json_array(path: Path, start: str) -> Iterator[Dict[str, Any]]:
    """Yield the objects of one JSON array without loading the whole file.

    Args:
        path: JSON file to read.
        start: Pattern that ends at the opening bracket of the array.

    Raises:
        ValueError: If the array is missing, malformed, or truncated.
    """
    decoder = json.JSONDecoder()
    with open(path, "r", encoding="utf-8") as file:
        buffer = file.read(READ_CHUNK_CHARS)
        match = re.search(start, buffer)
        if not match:
            raise ValueError("JSON array not found")
        position = match.end()
        while True:
            while position < len(buffer) and buffer[position] in " \t\r\n,":
                position += 1
            if buffer[position : position + 1] == "]":
                return
            try:
                entry, position = decoder.raw_decode(buffer, position)
            except json.JSONDecodeError as exc:
                # The entry can continue in the next chunk.
                chunk = file.read(READ_CHUNK_CHARS)
                if not chunk or len(buffer) - position > MAX_ENTRY_CHARS:
                    raise ValueError("JSON array is malformed or truncated") from exc
                buffer = buffer[position:] + chunk
                position = 0
                continue
            if not isinstance(entry, dict):
                raise ValueError("JSON array contains a non-object entry")
            yield entry


def iter_id_mappings(path: Path) -> Iterator[Dict[str, Any]]:
    """Yield Fribb/anime-lists entries."""
    return iter_json_array(path, r"^\s*\[")


def iter_title_entries(path: Path) -> Iterator[Dict[str, Any]]:
    """Yield anime-offline-database entries."""
    return iter_json_array(path, r'"data"\s*:\s*\[')


def _is_id_mapping(entry: Dict[str, Any]) -> bool:
    return isinstance(entry.get("tvdb_id"), int)


def _is_title_entry(entry: Dict[str, Any]) -> bool:
    return isinstance(entry.get("title"), str) and bool(entry.get("sources"))


@dataclass(frozen=True)
class DataFile:
    """One downloaded data file and the checks it must pass before use."""

    name: str
    url_setting: str
    iter_entries: Callable[[Path], Iterator[Dict[str, Any]]]
    is_usable: Callable[[Dict[str, Any]], bool]

    @property
    def path(self) -> Path:
        """Return the stored file location."""
        return settings.DATA_DIR / f"{self.name}.json"


ID_MAPPINGS = DataFile(
    "fribb-anime-lists", "ANIME_ID_MAPPING_URL", iter_id_mappings, _is_id_mapping
)
TITLES = DataFile(
    "anime-offline-database", "ANIME_DB_URL", iter_title_entries, _is_title_entry
)


@dataclass(slots=True, eq=False)
class AnimeEntry:
    """The mapping and title fields kept for one anime entry."""

    kind: str
    tvdb_id: Optional[int]
    season: Optional[int]  # None when TVDB numbers the show as one long run
    offset: int  # TVDB episode number = entry episode number + offset
    movie_ids: Tuple[int, ...]
    imdb_ids: Tuple[str, ...]
    slug: str
    join_rank: int = len(JOIN_FIELDS)
    title: str = ""
    english: str = ""
    episodes: int = 0
    year: Optional[int] = None

    @property
    def is_series(self) -> bool:
        """Return whether this is a main series, not an OVA, special, or movie."""
        return self.kind in SERIES_KINDS

    @property
    def names(self) -> List[str]:
        """Return distinct titles long enough to identify a release."""
        names: Dict[str, str] = {}
        for name in (self.title, self.english):
            key = _title_key(name)
            if len(key) >= MIN_TITLE_LENGTH:
                names.setdefault(key, name)
        return list(names.values())

    @property
    def display_title(self) -> str:
        """Return the English title managers are most likely to recognize."""
        return self.english or self.title

    def covers(self, episode: int) -> bool:
        """Return whether a TVDB episode number falls inside this entry."""
        if episode <= self.offset:
            return False
        return not self.episodes or episode <= self.offset + self.episodes


@dataclass
class SeriesMatch:
    """Local titles for one requested episode, grouped by what they identify."""

    series_title: str
    year: Optional[int] = None
    # Titles for the whole series.
    series_titles: List[str] = field(default_factory=list)
    # Titles only for the season, cour, or special that has the episode.
    entry_titles: List[str] = field(default_factory=list)
    # Short season forms used in releases, such as "Title S2".
    season_aliases: List[str] = field(default_factory=list)
    # Episode number inside the entry named by entry_titles.
    entry_episode: Optional[int] = None
    # Titles that only name seasons after the first, except the requested one.
    other_season_titles: List[str] = field(default_factory=list)


@dataclass
class MovieMatch:
    """Local titles for one movie."""

    title: str
    titles: List[str]
    year: Optional[int] = None


def _title_key(title: str) -> str:
    return re.sub(r"[^a-z0-9]", "", title.casefold())


def _slug(title: str) -> str:
    without_apostrophes = re.sub(r"['’.]", "", title.casefold())
    return re.sub(r"[^a-z0-9]+", "-", without_apostrophes).strip("-")


def _is_latin(title: str) -> bool:
    """Return whether every letter is Latin, so release matching keeps the title."""
    return all(
        ord(char) < 0x0250 or 0x1E00 <= ord(char) <= 0x1EFF
        for char in title
        if char.isalpha()
    )


def _as_int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _tvdb_number(entry: Dict[str, Any], key: str) -> Optional[int]:
    """Read the TVDB part of a Fribb season or episode_offset object."""
    value = entry.get(key)
    return _as_int(value.get("tvdb")) if isinstance(value, dict) else None


class AnimeDatabase:
    """Joins downloaded ID mappings to titles and answers ID lookups."""

    def __init__(self) -> None:
        self._by_tvdb: Dict[int, List[AnimeEntry]] = {}
        self._by_tmdb_movie: Dict[int, List[AnimeEntry]] = {}
        self._by_imdb: Dict[str, List[AnimeEntry]] = {}
        self._first_years: Dict[str, Optional[int]] = {}

    def first_season_year(self, title: str) -> Optional[int]:
        """Return a year only if first-season entries agree on this exact title."""
        return self._first_years.get(_title_key(title))

    async def initialize(self) -> None:
        """Refresh missing or old files, then build the lookup indexes.

        A failed refresh keeps the stored file. Startup continues with empty
        indexes when no usable file is available.
        """
        attempted = {
            source for source in (ID_MAPPINGS, TITLES) if self._is_stale(source)
        }
        await asyncio.gather(*(self._refresh(source) for source in attempted))

        # A damaged file can be recent, so replace it regardless of its age.
        while (unreadable := self._load()) and unreadable not in attempted:
            attempted.add(unreadable)
            await self._refresh(unreadable)

    def get_series(
        self, tvdb_id: int, season: int, episode: int
    ) -> Optional[SeriesMatch]:
        """Get titles for a TVDB episode, or None when none are known."""
        entries = self._by_tvdb.get(tvdb_id, [])
        regular = [entry for entry in entries if entry.season != 0]
        main = [entry for entry in regular if entry.is_series] or regular
        series = min(
            main,
            key=lambda entry: (entry.season or 0, entry.offset, entry.kind != "TV"),
            default=None,
        )

        entry = (
            self._special_entry(entries, episode)
            if season == 0
            else self._season_entry(regular, season, episode)
        )
        source = series or entry
        if source is None:
            return None

        match = SeriesMatch(series_title=source.display_title, year=source.year)
        if series:
            match.series_titles = series.names
        # The first season's titles also name the whole series.
        shared = {
            _title_key(title)
            for other in regular
            if other.season in (None, 1, season)
            for title in other.names
        }
        match.other_season_titles = [
            title
            for other in regular
            if other.season not in (None, 1, season)
            for title in other.names
            if _title_key(title) not in shared
        ]
        if entry and entry is not series:
            # Sequels such as "Nisekoi:" can differ only in punctuation. Those
            # titles cannot tell the season apart from the series.
            known = {
                _title_key(title)
                for other in regular
                if other is not entry
                for title in other.names
            }
            match.entry_titles = [
                title for title in entry.names if _title_key(title) not in known
            ]
            # A stale entry can still supply titles, but cannot prove a number
            # outside its run or in an unspecified TVDB season.
            ambiguous = any(
                other is not entry
                and other.season == season
                and other.is_series
                and other.covers(episode)
                for other in regular
            )
            if entry.season == season and entry.covers(episode) and not ambiguous:
                match.entry_episode = episode - entry.offset
            if entry.season and entry.season > 1 and not entry.offset:
                match.season_aliases = [
                    f"{title} S{entry.season}" for title in match.series_titles
                ]
        return match

    def get_movie(
        self, tmdb_id: Optional[int] = None, imdb_id: Optional[str] = None
    ) -> Optional[MovieMatch]:
        """Get movie titles by TMDB movie ID, falling back to IMDb ID."""
        for entries in (
            self._by_tmdb_movie.get(tmdb_id, []) if tmdb_id else [],
            self._by_imdb.get(imdb_id, []) if imdb_id else [],
        ):
            movies = [entry for entry in entries if entry.kind == "MOVIE"] or entries
            # Do not guess when one ID covers several different entries.
            if len(movies) == 1 and movies[0].names:
                movie = movies[0]
                return MovieMatch(movie.display_title, movie.names, movie.year)
        return None

    def _special_entry(
        self, entries: List[AnimeEntry], episode: int
    ) -> Optional[AnimeEntry]:
        """Return the only season 0 entry for an episode, if it is unambiguous."""
        specials = [
            entry for entry in entries if entry.season == 0 and entry.covers(episode)
        ]
        return specials[0] if len(specials) == 1 else None

    def _season_entry(
        self, regular: List[AnimeEntry], season: int, episode: int
    ) -> Optional[AnimeEntry]:
        """Return the entry that best fits a regular season episode."""
        started = [
            entry
            for entry in regular
            if entry.season in (season, None) and entry.offset < episode
        ]
        # An OVA or special wins only for an episode that no main entry covers.
        return max(
            started,
            key=lambda entry: (
                entry.covers(episode),
                entry.is_series,
                entry.season is not None,
                entry.offset,
                entry.kind == "TV",
            ),
            default=None,
        )

    def _is_stale(self, source: DataFile) -> bool:
        try:
            age = time.time() - source.path.stat().st_mtime
        except OSError:
            return True
        return age > settings.ANIME_DB_UPDATE_INTERVAL

    async def _refresh(self, source: DataFile) -> None:
        """Replace a stored file only after its download passes validation."""
        url = getattr(settings, source.url_setting)
        partial = source.path.with_suffix(".json.part")
        logger.info("Downloading %s from %s", source.name, url)
        try:
            settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
            async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
                async with client.stream("GET", url) as response:
                    response.raise_for_status()
                    with open(partial, "wb") as file:
                        async for chunk in response.aiter_bytes():
                            file.write(chunk)
                        file.flush()
                        os.fsync(file.fileno())
            # Read every entry so that a truncated file is rejected.
            usable = sum(map(source.is_usable, source.iter_entries(partial)))
            if not usable:
                raise ValueError("download has no usable entries")
            os.replace(partial, source.path)
            logger.info("Updated %s with %s usable entries", source.name, usable)
        except Exception as exc:
            logger.error(
                "Failed to update %s; keeping any stored file: %s", source.name, exc
            )
        finally:
            try:
                partial.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not remove %s: %s", partial, exc)

    def _load(self) -> Optional[DataFile]:
        """Build the indexes, or return the stored file that could not be read."""
        self._by_tvdb, self._by_tmdb_movie, self._by_imdb = {}, {}, {}
        self._first_years.clear()
        try:
            by_source_id = self._read_mappings(ID_MAPPINGS.path)
        except (OSError, ValueError) as exc:
            logger.error("Failed to load %s: %s", ID_MAPPINGS.name, exc)
            return ID_MAPPINGS
        try:
            entries = self._read_titles(TITLES.path, by_source_id)
        except (OSError, ValueError) as exc:
            logger.error("Failed to load %s: %s", TITLES.name, exc)
            return TITLES

        self._index(entries)
        logger.info(
            "Loaded anime titles for %s TVDB, %s TMDB movie, and %s IMDb movie IDs",
            len(self._by_tvdb),
            len(self._by_tmdb_movie),
            len(self._by_imdb),
        )
        return None

    def _read_mappings(self, path: Path) -> Dict[Tuple[str, int], AnimeEntry]:
        """Read mappings that have a manager ID, keyed by their title source IDs."""
        by_source_id: Dict[Tuple[str, int], AnimeEntry] = {}
        for raw in iter_id_mappings(path):
            tmdb = raw.get("themoviedb_id")
            entry = AnimeEntry(
                kind=str(raw.get("type") or "UNKNOWN"),
                tvdb_id=_as_int(raw.get("tvdb_id")),
                season=_tvdb_number(raw, "season"),
                offset=_tvdb_number(raw, "episode_offset") or 0,
                # TMDB numbers TV shows separately, so ignore its "tv" IDs.
                movie_ids=tuple(
                    movie_id
                    for movie_id in _as_list(
                        tmdb.get("movie") if isinstance(tmdb, dict) else None
                    )
                    if _as_int(movie_id)
                ),
                imdb_ids=tuple(
                    imdb_id
                    for imdb_id in _as_list(raw.get("imdb_id"))
                    if isinstance(imdb_id, str) and re.fullmatch(r"tt\d+", imdb_id)
                ),
                slug=str(raw.get("anime-planet_id") or ""),
            )
            if not (entry.tvdb_id or entry.movie_ids or entry.imdb_ids):
                continue
            for host, id_field in JOIN_FIELDS:
                source_id = _as_int(raw.get(id_field))
                if source_id:
                    by_source_id[host, source_id] = entry
        return by_source_id

    def _read_titles(
        self, path: Path, by_source_id: Dict[Tuple[str, int], AnimeEntry]
    ) -> List[AnimeEntry]:
        """Copy titles onto the mappings and return the entries that joined."""
        ranks = {host: rank for rank, (host, _) in enumerate(JOIN_FIELDS)}
        for raw in iter_title_entries(path):
            if not _is_title_entry(raw):
                continue
            for source in raw["sources"]:
                match = SOURCE_ID.search(str(source))
                if not match:
                    continue
                host = match.group(1)
                entry = by_source_id.get((host, int(match.group(2))))
                if entry and ranks[host] < entry.join_rank:
                    entry.join_rank = ranks[host]
                    self._set_titles(entry, raw)
        # Several source IDs point to one entry. Keep the mapping file order.
        return [
            entry
            for entry in dict.fromkeys(by_source_id.values())
            if entry.join_rank < len(JOIN_FIELDS)
        ]

    def _set_titles(self, entry: AnimeEntry, raw: Dict[str, Any]) -> None:
        """Keep the main title and the English title from a title entry.

        Synonyms have no language labels and include many translations. The
        Anime-Planet slug identifies the synonym used as the English title.
        """
        synonyms = [
            title for title in _as_list(raw.get("synonyms")) if isinstance(title, str)
        ]
        latin = [title for title in [raw["title"], *synonyms] if _is_latin(title)]
        entry.english = next(
            (title for title in latin if entry.slug and _slug(title) == entry.slug), ""
        )
        entry.title = raw["title"] if _is_latin(raw["title"]) else ""
        if not entry.title and not entry.english:
            entry.title = next(
                (t for t in latin if len(_title_key(t)) >= MIN_TITLE_LENGTH), ""
            )
        if entry.kind == "UNKNOWN":
            entry.kind = str(raw.get("type") or "UNKNOWN")
        entry.episodes = _as_int(raw.get("episodes")) or 0
        season = raw.get("animeSeason")
        entry.year = _as_int(season.get("year")) if isinstance(season, dict) else None

    def _index(self, entries: List[AnimeEntry]) -> None:
        """Index joined entries by each manager ID namespace."""
        series_imdb_ids = {
            imdb_id
            for entry in entries
            if entry.kind == "TV"
            for imdb_id in entry.imdb_ids
        }
        for entry in entries:
            if entry.tvdb_id:
                self._by_tvdb.setdefault(entry.tvdb_id, []).append(entry)
                if entry.is_series and entry.season == 1 and not entry.offset:
                    for name in entry.names:
                        key = _title_key(name)
                        if self._first_years.setdefault(key, entry.year) != entry.year:
                            self._first_years[key] = None
            for movie_id in entry.movie_ids:
                self._by_tmdb_movie.setdefault(movie_id, []).append(entry)
            if entry.kind == "MOVIE" or entry.movie_ids:
                for imdb_id in entry.imdb_ids:
                    # Recap movies can carry the IMDb ID of the whole series.
                    if imdb_id not in series_imdb_ids:
                        self._by_imdb.setdefault(imdb_id, []).append(entry)


# Singleton instance
anime_db = AnimeDatabase()
