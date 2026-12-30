"""Anime release title parsing built around aniparse metadata."""

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Optional

import aniparse

logger = logging.getLogger(__name__)

# aniparse reads only the first number of "01 ~ 12".
EPISODE_RANGE = re.compile(r"(?<![\d.])\d{1,4}\s*~\s*\d{1,4}(?![\d.])")
# Picture sizes such as 1920x1080 look like years.
PICTURE_SIZE = re.compile(r"(?<!\d)\d{3,4}\s*[x×]\s*\d{3,4}(?!\d)", re.IGNORECASE)
# A recap such as "Final Season - 06.5" can parse as episode 5.
FRACTIONAL_EPISODE = re.compile(
    r"(?:\s-\s*|\bS\d{1,2}E)\d{1,4}\.\d{1,2}(?:v\d+)?\b", re.IGNORECASE
)
# A movie such as "Evangelion - 2.22" or "Evangelion - 3.0+1.0".
DASHED_DECIMAL = re.compile(
    r"\s-\s*(\d{1,4}\.\d{1,2}(?:\s*\+\s*\d{1,4}\.\d{1,2})*)(?![\w+]|\.\d)"
)
# The same decimal without a dash, as in "Evangelion 1.11 You Are (Not) Alone".
UNDASHED_DECIMAL = re.compile(
    r"(?<=[^\W_])[\s._:]+"
    r"(\d{1,4}\.\d{1,2}(?:\s*\+\s*\d{1,4}\.\d{1,2})*)(?![\w+]|\.\d{1,2}(?!\d))"
)
# Movie versions are 1.0, 1.01 or 1.11. Recaps are 5.5 or 05.5.
MOVIE_VERSION = re.compile(r"([1-9])\.(?:0|0\d|\1\1)")

# Home releases use 1.01 or 1.11, unlike audio channels such as 2.0.
HOME_VERSION = re.compile(r"(?<![\w.+])([1-9])\.(?:0[1-9]|\1\1)(?![\w+]|\.\d)")
SEASON_EPISODE = re.compile(
    r"(?<![A-Za-z0-9])S(\d{1,2})[\s._]*E(\d{1,5})(?:v\d+)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# "S01E01E02", "S01E01-E02", "S01E01 S01E02", "S01E01-02" or "S01E01 & 02".
MULTI_EPISODE = re.compile(
    r"(?<![A-Za-z0-9])S\d{1,2}[\s._]*E0*([1-9]\d*|0)(?!\d)(?:v\d+)?"
    r"(?:[\s._]*[-+&,~/]?[\s._]*(?:S\d{1,2}[\s._]*)?EP?(?=\d)"
    r"|(?:-|\s*[+&~]\s*)(?=\d\d))"
    r"(?!0*\1(?!\d))\d{1,5}(?:v\d+)?(?![A-DF-Z\d]|E(?!\d)|\.\d{1,2}(?!\d))",
    re.IGNORECASE,
)
# An absolute number next to the marker: "S22E71 - 1156" or "- 1156 (S22E71)".
ABSOLUTE_AFTER = re.compile(
    r"\s+(?:-\s*)?0*(\d{2,5})(?:v\d+)?(?=\s*(?:$|[\[(-]|\d{3,4}[pi]\b|\.\w+$))",
    re.IGNORECASE,
)
ABSOLUTE_BEFORE = re.compile(r"\s-\s*0*(\d{2,5})(?:v\d+)?\s*[\[(-]?\s*$", re.IGNORECASE)
# Smaller numbers can be seasonal, so they cannot override an SxxEyy marker.
MIN_LONG_ABSOLUTE = 31


@dataclass
class ParsedRelease:
    """Parsed metadata extracted from an anime release title."""

    original_title: str
    release_group: Optional[str] = None
    series_title: Optional[str] = None
    season_numbers: list[int] = field(default_factory=list)
    episode_numbers: list[int] = field(default_factory=list)
    episode_ranges: list[tuple[int, int]] = field(default_factory=list)
    year: Optional[int] = None
    resolution: Optional[str] = None
    source: Optional[str] = None
    release_version: Optional[str] = None
    metadata_suffix: str = ""
    parser_confidence: float = 0.0

    @property
    def is_fractional_episode(self) -> bool:
        """Whether this release explicitly names a fractional episode."""
        return FRACTIONAL_EPISODE.search(self.original_title) is not None

    @property
    def dashed_decimal(self) -> Optional[str]:
        """Return the only decimal after a dash, or None if a season is named."""
        if self.season_numbers or re.search(
            r"\bseason\b", self.original_title, re.IGNORECASE
        ):
            return None
        if len(FRACTIONAL_EPISODE.findall(self.original_title)) != 1:
            return None
        match = DASHED_DECIMAL.search(self.original_title)
        return re.sub(r"\s", "", match.group(1)) if match else None

    @property
    def has_movie_version(self) -> bool:
        """Whether the decimal after a dash looks like a movie version."""
        decimal = self.dashed_decimal
        return bool(decimal) and all(
            MOVIE_VERSION.fullmatch(part) for part in decimal.split("+")
        )

    @property
    def is_batch(self) -> bool:
        """Whether the parsed title appears to be a batch or episode range."""
        lowered = self.original_title.lower()
        if any(term in lowered for term in ("batch", "complete", "season pack")):
            return True
        if EPISODE_RANGE.search(lowered):
            return True
        if MULTI_EPISODE.search(self.original_title):
            return True
        return bool(self.episode_ranges)


class ReleaseParser:
    """Parses anime release titles into the subset of metadata used by the proxy."""

    def parse(self, title: str) -> ParsedRelease:
        """Parse an anime release title."""
        try:
            parsed = aniparse.parse(title) or {}
        except Exception as exc:
            logger.warning("aniparse failed for title '%s': %s", title, exc)
            parsed = {}

        release = ParsedRelease(
            original_title=title,
            release_group=self._first_text(parsed.get("release_group")),
            parser_confidence=float(parsed.get("_confidence") or 0.0),
        )

        series = self._first_dict(parsed.get("series"))
        if series:
            release.series_title = self._first_title(series.get("title"))
            release.season_numbers = self._episode_numbers(series.get("season"))
            release.episode_numbers = self._episode_numbers(series.get("episode"))
            release.episode_ranges = self._episode_ranges(series.get("episode"))
            release.year = self._number_from_any(series.get("year"))
            if release.year and str(release.year) not in PICTURE_SIZE.sub(" ", title):
                release.year = None

        # In "Final Season - 08", aniparse treats 08 as both season and
        # episode. Keep any actual season marker elsewhere in the name.
        if not release.season_numbers or (
            release.series_title
            and "season" in title.casefold()
            and re.search(
                rf"{re.escape(release.series_title)}\s+Season\s+-\s*\d",
                title,
                re.IGNORECASE,
            )
        ):
            release.season_numbers = self._season_numbers_from_text(title)

        release.resolution = self._resolution(parsed.get("video_resolution"))
        release.source = self._first_text(parsed.get("source"))
        release.release_version = self._release_version(parsed, series)
        release.metadata_suffix = self._metadata_suffix(title)

        if release.year is None:
            release.year = self._year_from_text(title)
        if not release.episode_numbers:
            release.episode_numbers = self._episode_numbers_from_text(
                title, release.year
            )
        release.episode_numbers = self._explicit_episode_numbers(
            title, release.episode_numbers
        )
        if release.release_group is None:
            release.release_group = self._leading_group(title)

        return release

    def _first_dict(self, value: Any) -> Optional[dict[str, Any]]:
        if isinstance(value, list):
            return next((item for item in value if isinstance(item, dict)), None)
        if isinstance(value, dict):
            return value
        return None

    def _first_text(self, value: Any) -> Optional[str]:
        if isinstance(value, list):
            for item in value:
                text = self._first_text(item)
                if text:
                    return text
            return None
        if isinstance(value, dict):
            return self._first_text(value.get("name") or value.get("value"))
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    def _first_title(self, value: Any) -> Optional[str]:
        text = self._first_text(value)
        return re.sub(r"\s+", " ", text).strip() if text else None

    def _number_from_any(self, value: Any) -> Optional[int]:
        if isinstance(value, list):
            for item in value:
                number = self._number_from_any(item)
                if number is not None:
                    return number
            return None
        if isinstance(value, dict):
            return self._number_from_any(value.get("number"))
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
        return None

    def _episode_numbers(self, value: Any) -> list[int]:
        numbers: list[int] = []
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, dict) and "number" in item:
                number = self._number_from_any(item.get("number"))
                if number is not None:
                    numbers.append(number)
            elif isinstance(item, int):
                numbers.append(item)
        return sorted(dict.fromkeys(numbers))

    def _explicit_episode_numbers(self, title: str, numbers: list[int]) -> list[int]:
        """Drop numbers that contradict the only SxxEyy marker in a title.

        aniparse also reads "DDP2 0" and "2nd Season" as episodes. A long absolute
        number next to the marker is kept.
        """
        markers = list(SEASON_EPISODE.finditer(title))
        if len({(int(m.group(1)), int(m.group(2))) for m in markers}) != 1:
            return numbers
        if MULTI_EPISODE.search(title):
            return numbers
        explicit = {int(markers[0].group(2))}
        for marker in markers:
            for match in (
                ABSOLUTE_AFTER.match(title, marker.end()),
                ABSOLUTE_BEFORE.search(title[: marker.start()]),
            ):
                number = int(match.group(1)) if match else 0
                if number >= MIN_LONG_ABSOLUTE and number in numbers:
                    explicit.add(number)
        return sorted(explicit)

    def _episode_ranges(self, value: Any) -> list[tuple[int, int]]:
        ranges: list[tuple[int, int]] = []
        for item in value if isinstance(value, list) else [value]:
            if not isinstance(item, dict):
                continue
            start = self._number_from_any(item.get("start"))
            end = self._number_from_any(item.get("end"))
            if start is not None and end is not None and end > start:
                ranges.append((start, end))
        return ranges

    def _episode_numbers_from_text(
        self, title: str, release_year: Optional[int] = None
    ) -> list[int]:
        patterns = [
            (r"\bS0*\d{1,2}E0*(\d{1,3})(?:v\d+)?\b", False, False),
            (r"(?<![A-Za-z0-9])EP\s*0*(\d{1,5})(?:v\d+)?(?![A-Za-z0-9])", False, False),
            (r"(?<![A-Za-z0-9])-?\s0*(\d{1,5})(?:v\d+)?(?:\s|\[|\(|$)", True, False),
            (r"(?<=[A-Za-z])-0*(\d{1,4})(?:v\d+)?(?=[-.\s\[\]()]|$)", False, True),
        ]
        numbers: list[int] = []
        for pattern, skip_year_metadata, skip_media_numbers in patterns:
            for match in re.finditer(
                pattern,
                self._compact_episode_title(title) if skip_media_numbers else title,
                re.IGNORECASE,
            ):
                number = int(match.group(1))
                if (
                    skip_year_metadata
                    and release_year == number
                    and self._is_dash_delimited_year_metadata(title, match)
                ):
                    continue
                if skip_media_numbers and self._is_media_number(number):
                    continue
                if number > 0 and number not in numbers:
                    numbers.append(number)
        return numbers

    def _compact_episode_title(self, title: str) -> str:
        """Restrict compact episode tokens to the title before media metadata."""
        title = re.sub(r"^\[[^\]]+\]\s*", "", title)
        return re.split(
            r"[\[(]|\b(?:\d{3,4}[pi]|(?:19|20)\d{2}|AAC|FLAC|DDP?|DTS|"
            r"AC3|EAC3|TrueHD|BluRay|BDRip|WEB[ .-]?DL|WEBRip|HDTV|"
            r"[xh][ .-]?26[45]|HEVC|AVC)\b",
            title,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0]

    def _is_media_number(self, number: int) -> bool:
        if number in {480, 540, 576, 720, 1080, 1440, 2160}:
            return True
        return 1900 <= number <= 2099

    def _is_dash_delimited_year_metadata(
        self, title: str, match: re.Match[str]
    ) -> bool:
        number = int(match.group(1))
        if number < 1900 or number > 2099:
            return False

        start, end = match.span(1)
        prefix = title[max(0, start - 4) : start]
        suffix = title[end:]
        return bool(re.search(r"(?:^|\s)-\s*$", prefix)) and bool(
            re.match(r"\s*(?:\[|\(|$)", suffix)
        )

    def _season_numbers_from_text(self, title: str) -> list[int]:
        numbers: list[int] = []
        patterns = [
            r"\bS0*(\d{1,2})E0*\d{1,3}\b",
            r"\bS0*(\d{1,2})(?=\s*[-_.]\s*\d{1,5}\b)",
            r"\b0*(\d{1,2})(?:st|nd|rd|th)\s+Season\b",
            r"\bSeason\s+0*(\d{1,2})\b",
        ]
        for pattern in patterns:
            for match in re.finditer(pattern, title, re.IGNORECASE):
                number = int(match.group(1))
                if number not in numbers:
                    numbers.append(number)
        return numbers

    def _year_from_text(self, title: str) -> Optional[int]:
        without_size = PICTURE_SIZE.sub(" ", title)
        match = re.search(r"(?<!\d)((?:19|20)\d{2})(?!\d)", without_size)
        return int(match.group(1)) if match else None

    def _resolution(self, value: Any) -> Optional[str]:
        if isinstance(value, list):
            return next((self._resolution(item) for item in value if item), None)
        if isinstance(value, dict):
            height = value.get("video_height")
            scan = value.get("scan_method") or "p"
            return f"{height}{scan}" if height else None
        return self._first_text(value)

    def _release_version(
        self, parsed: dict[str, Any], series: Optional[dict[str, Any]]
    ) -> Optional[str]:
        version = self._first_text(parsed.get("release_version"))
        if version:
            return f"v{version.lstrip('v')}"

        episodes = series.get("episode") if series else None
        for item in episodes if isinstance(episodes, list) else [episodes]:
            if isinstance(item, dict) and item.get("release_version"):
                return f"v{str(item['release_version']).lstrip('v')}"

        match = re.search(
            r"(?<![A-Za-z0-9])(v\d+)(?![A-Za-z0-9])",
            parsed.get("file_name", ""),
            re.IGNORECASE,
        )
        return match.group(1).lower() if match else None

    def _leading_group(self, title: str) -> Optional[str]:
        match = re.match(r"^\[([^\]]+)]", title)
        return match.group(1).strip() if match else None

    def _metadata_suffix(self, title: str) -> str:
        without_group = re.sub(r"^\[[^\]]+]\s*", "", title).strip()
        markers = [
            r"\bS\d{1,2}E\d{1,3}(?:v\d+)?\b",
            r"\bEP\s*\d{1,5}(?:v\d+)?\b",
            r"\s-\s0*\d{1,5}(?:v\d+)?\b",
            r"\((?:19|20)\d{2}\)(?=\s|\[|$)",
            r"\b(?!19\d{2}\b|20\d{2}\b)0*\d{1,5}"
            r"(?:\.\d{1,2}(?:\+\d\.\d{1,2})?(?!\w)|(?:v\d+)?\b)",
            r"\)(?=\s|\[|$)",
        ]
        for marker in markers:
            match = re.search(marker, without_group, re.IGNORECASE)
            if not match:
                continue
            suffix = without_group[match.end() :].strip()
            suffix = re.sub(r"^(?:[-_.]\s*)+", "", suffix).strip()
            if suffix:
                return suffix

        bracketed = re.findall(r"(\[[^\]]+])", without_group)
        return " ".join(bracketed).strip()


release_parser = ReleaseParser()
