"""Release matching and manager-specific title normalization."""

import logging
import re
from dataclasses import replace
from typing import Dict, Optional

from app.config import settings
from app.models import SearchResult
from app.services.metadata import MovieSearchContext, TvSearchContext
from app.services.release_parser import ParsedRelease, release_parser
from app.services.strict_matching import title_rejection, tv_rejections

logger = logging.getLogger(__name__)

# Stands in for a requested title while the rest of a release name is parsed.
TITLE_PLACEHOLDER = "Requestedtitle"

ROMAN_NUMERALS = {
    "i": 1,
    "ii": 2,
    "iii": 3,
    "iv": 4,
    "v": 5,
    "vi": 6,
    "vii": 7,
    "viii": 8,
    "ix": 9,
    "x": 10,
    "xi": 11,
    "xii": 12,
    "xiii": 13,
}
PART_WORDS = {"movie", "film", "part", "chapter", "gekijouban"}

# Packs name each movie, so a title number in one does not make it that movie.
MOVIE_PACK_PATTERN = re.compile(
    r"\b(?:collection|movies|films|trilogy|box\s?set)\b", re.IGNORECASE
)


class ReleaseMatcher:
    """Filters release results to confident Sonarr/Radarr matches."""

    def match_tv(
        self, result: SearchResult, context: TvSearchContext
    ) -> Optional[SearchResult]:
        """Return a normalized TV result when the release title confidently matches."""
        parsed = release_parser.parse(result.original_title or result.title)
        if parsed.is_batch:
            return None
        matched_title = self._matched_title(parsed, context.search_titles)
        if not matched_title:
            return None

        if context.is_special:
            if not self._is_special_release(parsed, context.episode_title):
                return None
        elif context.is_live_action:
            if not self._matches_live_action_episode(parsed, context):
                return None
        elif not self._matches_tv_episode(parsed, context):
            return None

        if self._strictly_rejected(
            tv_rejections(parsed, context),
            parsed,
            f"{context.returned_title} S{context.season:02d}E{context.episode:02d}"
            f" (absolute {context.absolute_episode})",
        ):
            return None

        return result.model_copy(
            update={
                "title": self._tv_title(parsed, context, matched_title),
                "original_title": result.original_title or result.title,
            }
        )

    def match_tv_absolute(
        self, result: SearchResult, series_title: str, absolute_episode: int
    ) -> Optional[SearchResult]:
        """Return a normalized TV result matched on absolute numbering alone."""
        parsed = release_parser.parse(result.original_title or result.title)
        # Seasonal episode numbers need a mapping supplied through match_tv.
        if parsed.is_batch or parsed.season_numbers:
            return None
        if not self._matched_title(parsed, [series_title]):
            return None
        if absolute_episode not in parsed.episode_numbers:
            return None
        return result.model_copy(
            update={
                "title": self._absolute_tv_title(
                    parsed, series_title, absolute_episode
                ),
                "original_title": result.original_title or result.title,
            }
        )

    def match_movie(
        self, result: SearchResult, context: MovieSearchContext
    ) -> Optional[SearchResult]:
        """Return a normalized movie result when the release title confidently matches."""
        parsed = release_parser.parse(result.original_title or result.title)
        if parsed.is_batch:
            return None
        if not self._matched_title(parsed, context.search_titles):
            return None
        parsed = self._without_title_numbers(parsed, context)
        if parsed.episode_numbers:
            return None
        if context.year and parsed.year and parsed.year != context.year:
            return None
        if self._strictly_rejected(
            {"title": title_rejection(parsed, context.search_titles)},
            parsed,
            f"{context.returned_title} ({context.year})",
        ):
            return None
        return result.model_copy(
            update={
                "title": self._movie_title(parsed, context),
                "original_title": result.original_title or result.title,
                "categories": [2000, 2060],
            }
        )

    def _without_title_numbers(
        self, parsed: ParsedRelease, context: MovieSearchContext
    ) -> ParsedRelease:
        """Drop numbers explained by a requested title from a parsed release.

        The requested titles are blanked out by position and the rest is parsed
        again, so the 5 in "5 Centimeters per Second - 05" is still an episode.
        """
        remainder = parsed.original_title
        title_numbers: set[int] = set()
        for title in sorted(context.search_titles, key=len, reverse=True):
            pattern = self._numbered_title_pattern(title)
            if not pattern:
                continue
            remainder, count = pattern.subn(TITLE_PLACEHOLDER, remainder)
            if count:
                title_numbers.update(self._title_numbers(title))
        if not title_numbers:
            return parsed

        reparsed = release_parser.parse(remainder)
        episode_numbers = parsed.episode_numbers
        if (
            title_numbers.issuperset(episode_numbers)
            and not reparsed.episode_numbers
            and not reparsed.is_batch
            and not MOVIE_PACK_PATTERN.search(remainder)
        ):
            episode_numbers = []

        group = reparsed.release_group
        if not group or TITLE_PLACEHOLDER in group:
            # A word of the blanked title, such as "(Not)", is not a group.
            group = parsed.release_group
            group = group if group and group in remainder else None
        return replace(
            parsed,
            release_group=group,
            episode_numbers=episode_numbers,
            year=reparsed.year,
            metadata_suffix=self._movie_metadata_suffix(remainder, context.year),
        )

    def _title_numbers(self, title: str) -> set[int]:
        """Return the numbers written as digits or roman numerals in a title."""
        tokens = re.findall(r"\d+|[^\W\d_]+", title.casefold())
        return {
            int(token) if token.isdigit() else ROMAN_NUMERALS[token]
            for token in tokens
            if token.isdigit() or token in ROMAN_NUMERALS
        }

    def _numbered_title_pattern(self, title: str) -> Optional[re.Pattern[str]]:
        """Build a pattern for a title with a number, or None for other titles."""
        tokens = list(re.finditer(r"\d+|[^\W\d_]+", title))
        numbers = [self._title_number(tokens, index) for index in range(len(tokens))]
        # A bare number cannot show that it is a title and not an episode.
        if not any(numbers) or all(token.group().isdigit() for token in tokens):
            return None

        pattern = r"(?<![^\W_])"
        for index, (token, number) in enumerate(zip(tokens, numbers)):
            if index:
                gap = title[tokens[index - 1].end() : token.start()]
                pattern += self._title_gap_pattern(
                    gap,
                    before_number=number is not None,
                    after_number=tokens[index - 1].group().isdigit(),
                )
            pattern += number or re.escape(token.group())
        pattern += r"(?![^\W_])"
        if numbers[-1]:
            # "Title 3" is not the title in "Title 3.0" or "Title 3 ~ 12".
            pattern += r"(?!\.\d{1,2}(?!\d)|\s*[~&+,]\s*\d)"
        return re.compile(pattern, re.IGNORECASE)

    def _title_number(self, tokens: list[re.Match[str]], index: int) -> Optional[str]:
        """Return a pattern for a numeric title token, or None for a word."""
        token = tokens[index].group().casefold()
        after_part_word = (
            index > 0 and tokens[index - 1].group().casefold() in PART_WORDS
        )
        if token.isdigit():
            return f"0*{int(token)}" if after_part_word else token
        # Single letters such as X are usually words unless they number a part.
        if token in ROMAN_NUMERALS and (len(token) > 1 or after_part_word):
            zeros = "0*" if after_part_word else ""
            return f"(?:{token}|{zeros}{ROMAN_NUMERALS[token]})"
        return None

    def _title_gap_pattern(
        self, gap: str, *, before_number: bool, after_number: bool
    ) -> str:
        """Return the separators allowed between two title tokens."""
        if not before_number:
            return r"[\W_]*"
        # "Title - 2" and "[Title][2]" are episode notation, unlike "Title 2".
        repeat = "+" if after_number else "*"
        allowed = rf"[\s._:+/]{repeat}"
        literal = r"\s*".join(re.escape(char) for char in gap if not char.isspace())
        return rf"(?:{allowed}|\s*{literal}\s*)" if literal else allowed

    def _movie_metadata_suffix(self, remainder: str, year: Optional[int]) -> str:
        """Return what a release name says besides its group, title, and year."""
        text = re.sub(
            rf"[\[(]\s*{TITLE_PLACEHOLDER}\s*[\])]", TITLE_PLACEHOLDER, remainder
        )
        text = re.sub(rf"^\[(?![^\]]*{TITLE_PLACEHOLDER})[^\]]+]\s*", "", text)
        before, _, after = text.partition(TITLE_PLACEHOLDER)
        # Text before the title is another title unless it is bracketed metadata.
        bracket = re.search(r"[\[(]", before)
        text = f"{before[bracket.start() :] if bracket else ''} {after}"
        text = text.replace(TITLE_PLACEHOLDER, "")
        if year:
            text = re.sub(
                rf"\[{year}]|\({year}\)|(?<![\w(\[]){year}(?![\w)\]])",
                "",
                text,
                count=1,
            )
        return " ".join(text.split()).lstrip(" -_.:|/,)]").rstrip(" -_|/")

    def _strictly_rejected(
        self, reasons: Dict[str, Optional[str]], parsed: ParsedRelease, wanted: str
    ) -> bool:
        """Log each strict rule that objects; return whether one in "on" mode did."""
        modes = {
            "title": settings.STRICT_TITLE_MATCHING,
            "episode": settings.STRICT_EPISODE_MATCHING,
            "special": settings.STRICT_SPECIAL_MATCHING,
        }
        rejected = False
        for rule, reason in reasons.items():
            if reason is None or modes[rule] == "off":
                continue
            enforced = modes[rule] == "on"
            rejected = rejected or enforced
            logger.info(
                "Strict matching %s: %s: %s | wanted %s | release %r",
                "rejected" if enforced else "would reject",
                rule,
                reason,
                wanted,
                parsed.original_title,
            )
        return rejected

    def _matched_title(
        self, parsed: ParsedRelease, search_titles: list[str]
    ) -> Optional[str]:
        haystacks = [
            haystack
            for haystack in (
                self._normalize_title(parsed.series_title or ""),
                self._normalize_title(parsed.original_title),
            )
            if haystack
        ]
        compact_haystacks = [haystack.replace(" ", "") for haystack in haystacks]
        for title in search_titles:
            needle = self._normalize_title(title)
            if not needle:
                continue
            if any(needle in haystack or haystack in needle for haystack in haystacks):
                return title
            compact_needle = needle.replace(" ", "")
            if len(compact_needle) >= 5 and any(
                compact_needle in haystack or haystack in compact_needle
                for haystack in compact_haystacks
            ):
                return title
        return None

    def _is_special_release(
        self, parsed: ParsedRelease, episode_title: Optional[str] = None
    ) -> bool:
        lowered = parsed.original_title.lower()
        if any(term in lowered for term in ("ova", "oad", "special")):
            return True

        normalized_episode_title = self._normalize_title(episode_title or "")
        if not normalized_episode_title:
            return False

        normalized_release_title = self._normalize_title(parsed.original_title)
        return normalized_episode_title in normalized_release_title

    def _matches_tv_episode(
        self, parsed: ParsedRelease, context: TvSearchContext
    ) -> bool:
        seasonal_match = (
            context.season in parsed.season_numbers
            and context.episode in parsed.episode_numbers
        )
        absolute_match = (
            context.absolute_episode is not None
            and context.absolute_episode in parsed.episode_numbers
        )
        if context.absolute_episode is None:
            return seasonal_match
        return absolute_match or seasonal_match

    def _matches_live_action_episode(
        self, parsed: ParsedRelease, context: TvSearchContext
    ) -> bool:
        if context.year and parsed.year and parsed.year != context.year:
            return False
        if parsed.season_numbers:
            return (
                context.season in parsed.season_numbers
                and context.episode in parsed.episode_numbers
            )
        if parsed.episode_numbers:
            return context.episode in parsed.episode_numbers
        return False

    def _tv_title(
        self, parsed: ParsedRelease, context: TvSearchContext, matched_title: str
    ) -> str:
        group = f"[{parsed.release_group}] " if parsed.release_group else ""
        version = parsed.release_version or ""
        episode_part = f"S{context.season:02d}E{context.episode:02d}{version}"
        returned_key = self._normalize_title(context.returned_title)
        matched_key = self._normalize_title(matched_title)
        display_title = context.returned_title
        if context.is_live_action and matched_key and matched_key != returned_key:
            display_title = f"{context.returned_title} | {matched_title}"

        parts = [display_title, episode_part]
        if context.absolute_episode and not context.is_live_action:
            parts.append(str(context.absolute_episode))
        title = f"{group}{' - '.join(parts)}"
        metadata = self._metadata(parsed)
        if metadata and context.absolute_episode is None:
            return f"{title} - {metadata}".strip()
        return f"{title} {metadata}".strip()

    def _absolute_tv_title(
        self, parsed: ParsedRelease, series_title: str, absolute_episode: int
    ) -> str:
        group = f"[{parsed.release_group}] " if parsed.release_group else ""
        version = parsed.release_version or ""
        title = f"{group}{series_title} - {absolute_episode:02d}{version}"
        metadata = self._metadata(parsed)
        return f"{title} {metadata}".strip()

    def _movie_title(self, parsed: ParsedRelease, context: MovieSearchContext) -> str:
        title = context.returned_title
        if context.year:
            title = f"{title} ({context.year})"
        metadata = self._metadata(parsed)
        if metadata:
            title = f"{title} {metadata}"
        if parsed.release_group:
            title = f"{title} -{parsed.release_group}"
        return title.strip()

    def _metadata(self, parsed: ParsedRelease) -> str:
        if parsed.metadata_suffix:
            return parsed.metadata_suffix

        parts = []
        if parsed.resolution:
            parts.append(parsed.resolution)
        if parsed.source:
            parts.append(parsed.source)
        return f"({' '.join(parts)})" if parts else ""

    def _normalize_title(self, title: str) -> str:
        normalized = re.sub(r"[^a-z0-9]+", " ", title.casefold())
        return " ".join(normalized.split())


release_matcher = ReleaseMatcher()
