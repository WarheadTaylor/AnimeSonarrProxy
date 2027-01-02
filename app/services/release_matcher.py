"""Release matching and manager-specific title normalization."""

import logging
import re
from dataclasses import replace
from typing import Dict, Optional

from app.config import settings
from app.models import SearchResult
from app.services.metadata import (
    MAX_SEASONAL_EPISODE,
    MovieSearchContext,
    TvSearchContext,
)
from app.services.release_parser import (
    DASHED_DECIMAL,
    HOME_VERSION,
    SEASON_EPISODE,
    UNDASHED_DECIMAL,
    ParsedRelease,
    release_parser,
)
from app.services.strict_matching import (
    ROMAN_NUMERALS,
    conflicts_with_first_season,
    has_exact_title,
    names_exact_entry,
    names_exact_series,
    names_extra,
    names_fallback_series,
    names_known_episode,
    names_later_sequel,
    names_other_season,
    title_rejection,
    tv_rejections,
)

logger = logging.getLogger(__name__)

# Stands in for a requested title while the rest of a release name is parsed.
TITLE_PLACEHOLDER = "Requestedtitle"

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
        if parsed.is_batch or (not context.is_special and parsed.is_fractional_episode):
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

        return self._normalized_tv_result(result, parsed, context, matched_title)

    def match_tv_entry(
        self, result: SearchResult, context: TvSearchContext
    ) -> Optional[SearchResult]:
        """Match a release by its mapped entry, retaining Sonarr's numbering."""
        parsed = release_parser.parse(result.original_title or result.title)
        if (
            parsed.is_batch
            or parsed.is_fractional_episode
            or not context.entry_episode
            or names_extra(parsed, context.known_titles)
            or not names_exact_entry(
                parsed, context.entry_titles, context.entry_episode
            )
        ):
            return None
        return self._normalized_tv_result(
            result, parsed, context, context.returned_title
        )

    def _normalized_tv_result(
        self,
        result: SearchResult,
        parsed: ParsedRelease,
        context: TvSearchContext,
        matched_title: str,
    ) -> SearchResult:
        return result.model_copy(
            update={
                "title": self._tv_title(parsed, context, matched_title),
                "original_title": result.original_title or result.title,
            }
        )

    def matches_fallback_title(
        self, parsed: ParsedRelease, title: str, *, unknown_absolute: bool = False
    ) -> bool:
        """Apply the configured title rule to a raw Sonarr fallback result."""
        reason = title_rejection(parsed, [title])
        if unknown_absolute and not names_fallback_series(parsed, title):
            reason = "unknown absolute number under a different series name"
        return not self._strictly_rejected({"title": reason}, parsed, title)

    def match_tv_absolute(
        self, result: SearchResult, series_title: str, absolute_episode: int
    ) -> Optional[SearchResult]:
        """Return a normalized TV result matched on absolute numbering alone."""
        parsed = release_parser.parse(result.original_title or result.title)
        # Seasonal episode numbers need a mapping supplied through match_tv.
        if parsed.is_batch or parsed.is_fractional_episode or parsed.season_numbers:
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
        if len(set(HOME_VERSION.findall(parsed.original_title))) > 1:
            # "Evangelion 1.11 & 2.22" is a pack.
            return None
        if not parsed.is_fractional_episode:
            parsed = self._with_dashed_version(parsed, context)
        if parsed.is_fractional_episode:
            decimal = self._movie_decimal(parsed, context)
            if decimal is None:
                return None
            # The rest of the matching reads the requested "Title 2.0", without
            # the dash and the version number of the home release.
            parsed = release_parser.parse(
                DASHED_DECIMAL.sub(f" {decimal}", parsed.original_title, count=1)
            )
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

    def _with_dashed_version(
        self, parsed: ParsedRelease, context: MovieSearchContext
    ) -> ParsedRelease:
        """Rewrite "Title 1.11" as "Title - 1.11", so both follow the same rules.

        Decimals that do not follow a title, such as "AAC 2.0", are left alone.
        """
        title = parsed.original_title
        group = re.match(r"\s*\[[^\]]*\]\s*", title)
        start = group.end() if group else 0
        match = UNDASHED_DECIMAL.search(title, start)
        if not match:
            return parsed
        name = title[start : match.start()]
        dashed = release_parser.parse(
            f"{title[: match.start()]} - {match.group(1)} "
            f"{title[match.end() :].lstrip(' ._')}"
        )
        # "Evangelion" in "Evangelion: 1.0 You Are" and "Evangelion: You Are".
        parts = [
            re.split(r"(?<![\d.])\d+\.\d|:\s|\s-\s", requested, maxsplit=1)
            for requested in context.search_titles
        ]
        if has_exact_title(name, [part[0] for part in parts if len(part) > 1]):
            return dashed
        if match.group(1).endswith(".5") and has_exact_title(
            name, context.search_titles
        ):
            # "Show 05.5" is a recap.
            return dashed
        if not dashed.has_movie_version or self._matched_title(
            parsed, context.search_titles
        ):
            return parsed
        return dashed if self._movie_decimal(dashed, context) == "" else parsed

    def _movie_decimal(
        self, parsed: ParsedRelease, context: MovieSearchContext
    ) -> Optional[str]:
        """Return the title decimal that a decimal after a dash stands for.

        The result is empty if the requested titles have no decimal, and None if
        the release is not the requested movie.
        """
        decimal = parsed.dashed_decimal
        if decimal is None:
            return None
        title_decimals = {
            re.sub(r"\s", "", number)
            for title in context.search_titles
            for number in re.findall(
                r"(?<![\d.])\d+\.\d+(?:\s*\+\s*\d+\.\d+)*(?![\d.])", title
            )
        }
        if decimal in title_decimals:
            return decimal
        if not parsed.has_movie_version:
            return None
        if title_decimals:
            # Home releases rename 2.0 to 2.22, but keep the whole numbers.
            wanted = self._whole_numbers(decimal)
            return next(
                (n for n in sorted(title_decimals) if self._whole_numbers(n) == wanted),
                None,
            )
        if context.year and parsed.year == context.year:
            return ""
        name = re.sub(r"^\s*\[[^\]]*\]", "", parsed.original_title)
        before, after = DASHED_DECIMAL.sub("\0", name, count=1).split("\0")
        subtitle = re.split(r"\[|\((?!not\))", after, flags=re.IGNORECASE)[0]
        named = self._normalize_title(subtitle) and has_exact_title(
            f"{before} {re.sub(r'[()]', ' ', subtitle)}", context.search_titles
        )
        return "" if named else None

    def _whole_numbers(self, decimal: str) -> tuple[int, ...]:
        """Return 3 and 1 for "3.0+1.0"."""
        return tuple(int(part.split(".")[0]) for part in decimal.split("+"))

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
        if re.search(
            rf"{TITLE_PLACEHOLDER}\s+\d{{1,2}}(?:v\d+)?\s*(?:[\[(]|$)", remainder
        ):
            # aniparse misses the 05 in "Evangelion 1.0 You Are (Not) Alone 05".
            episode_numbers = episode_numbers or reparsed.episode_numbers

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
        titles = context.known_titles
        if (
            conflicts_with_first_season(parsed, context.first_season_years, titles)
            or names_extra(parsed, titles)
            or names_later_sequel(parsed, titles, context.season)
            or names_other_season(parsed, context.other_season_titles, titles)
        ):
            return False
        if context.scene_number_override:
            # A high-ranked sequel can have the same bare episode number.
            # Apply this guard to every query, including broad title fallbacks.
            if parsed.season_numbers and parsed.season_numbers != [context.season]:
                return False
            if context.entry_episode not in (None, context.episode):
                # The entry has its own numbers, which match_tv_entry checks.
                titles = [t for t in titles if t not in context.entry_titles]
            if not names_exact_series(parsed, titles, [context.episode]) and not any(
                names_fallback_series(parsed, title) for title in titles
            ):
                return False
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
        if (
            context.season == 1
            and context.absolute_episode == context.episode
            and context.episode > MAX_SEASONAL_EPISODE
            and parsed.season_numbers
        ):
            # S02E113 alone contradicts S01E113. In S03E10 - 113 the
            # parser separately confirmed an adjacent absolute number.
            markers = {
                (int(s), int(e))
                for s, e in SEASON_EPISODE.findall(parsed.original_title)
            }
            if not markers:
                return seasonal_match
            if len(markers) != 1:
                return False
            named_season, named_episode = markers.pop()
            if named_season == 1:
                return named_episode == context.episode
            return named_episode != context.episode and absolute_match
        if (
            context.season == 1
            and 1 in parsed.season_numbers
            and context.absolute_episode <= MAX_SEASONAL_EPISODE
        ):
            # S01E07 is episode 7, even if episode 5 has absolute number 7.
            return seasonal_match
        return seasonal_match or (
            absolute_match and not names_known_episode(parsed, context)
        )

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
        # Sonarr reads "S01E100 - 100" as an unscoped absolute number and
        # loses the series. Keep distinct absolutes such as S23E01 - 1156.
        duplicate_long_number = (
            context.episode >= 100
            and context.absolute_episode == context.episode
            and not context.is_special
        )
        if (
            context.absolute_episode
            and not context.is_live_action
            and not context.scene_number_override
            and not duplicate_long_number
        ):
            parts.append(str(context.absolute_episode))
        title = f"{group}{' - '.join(parts)}"
        metadata = self._metadata(parsed)
        if duplicate_long_number:
            # A source may already include the same absolute suffix.
            metadata = re.sub(
                rf"^0*{context.episode}(?=\s*(?:[\[(]|$|\d{{3,4}}[pi]\b))",
                "",
                metadata,
            ).lstrip()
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
