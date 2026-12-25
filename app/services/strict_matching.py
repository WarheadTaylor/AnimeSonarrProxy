"""Optional stricter checks for releases the release matcher already accepted.

The rules only ever remove results. Each one is narrower than it could be, because
losing a correct release is worse than letting a wrong one through.
"""

import re
import unicodedata
from typing import Dict, List, Optional, Set

from app.services.metadata import TvSearchContext
from app.services.release_parser import ParsedRelease

# Above this, a number next to a season is an absolute number, as in S31E1156.
MAX_SEASONAL_EPISODE = 30

_EPISODE_MARKER = re.compile(
    r"\s-\s*\d|\bS\d+|\bEP?\s?\d+|\bSeason\b|\b\d+(?:st|nd|rd|th)\s+Season\b"
    r"|\b(?:19|20)\d{2}\b",
    re.IGNORECASE,
)
# A bare slash separates aliases only next to CJK text; "Fate/Zero" is one title.
_ALIAS_SEPARATOR = re.compile(
    r"[\[\]()【】「」|,]|\s/\s|(?<=[\u3040-\u9fff])/|/(?=[\u3040-\u9fff])"
)
# "Gekijouban Title" and "grp.movie.title" put a film label before the title.
_FILM_LABEL = re.compile(r"\b(?:gekijou?ban|eiga|movie)\b[\s._:-]+", re.IGNORECASE)
_SUBTITLE_SEPARATOR = re.compile(r":\s|\s-|-\s")
_NAMED_SEASON = re.compile(
    r"\bS(\d{1,2})(?=E|\b)|\b(\d{1,2})(?:st|nd|rd|th)\s+Season\b"
    r"|\bSeason[\s.]+(\d{1,2})\b",
    re.IGNORECASE,
)
_SPECIAL_KEYWORD = re.compile(
    r"(?:(?<![a-z])|(?<=\dE))(?:TV)?(?:OVA|OAD|Special)s?(?![a-z])", re.IGNORECASE
)
_SPECIAL_NUMBER = re.compile(r"\bS00E(\d{1,3})", re.IGNORECASE)


def title_rejection(parsed: ParsedRelease, titles: List[str]) -> Optional[str]:
    """Return why no requested title names this release, or None if one does.

    A requested title must start the release name or one of its aliases, or be a
    whole subtitle. Text may follow it, so spin-offs and sequels still match.
    """
    release_names = _release_names(parsed)
    for title in titles:
        wanted = _words(title)
        if wanted and any(_names_match(wanted, name) for name in release_names):
            return None
    return "requested title is not a whole name in the release"


def episode_rejection(parsed: ParsedRelease, context: TvSearchContext) -> Optional[str]:
    """Return why an absolute-number match belongs to another season, or None.

    Season 1 numbers equal absolute numbers, so a release named S01 cannot disagree.
    """
    if context.is_special or context.is_live_action:
        return None
    absolute = context.absolute_episode
    if absolute is None or absolute > MAX_SEASONAL_EPISODE:
        return None
    if context.season in parsed.season_numbers:
        return None
    seasons = _named_seasons(parsed)
    if not seasons or seasons & {1, context.season}:
        return None
    return f"release names season {min(seasons)}"


def special_rejection(parsed: ParsedRelease, context: TvSearchContext) -> Optional[str]:
    """Return why a release is not the requested special, or None if it may be.

    Only explicit S00 numbers are compared. Release groups number OVAs their own way.
    """
    if not context.is_special:
        return None
    episode_title = "".join(_words(context.episode_title or ""))
    if episode_title and episode_title in "".join(_words(parsed.original_title)):
        return None
    if not _SPECIAL_KEYWORD.search(parsed.original_title.replace("_", " ")):
        return "keyword is only part of another word"
    numbers = {int(n) for n in _SPECIAL_NUMBER.findall(parsed.original_title)}
    if numbers and context.season == 0 and context.episode not in numbers:
        return f"release names S00E{min(numbers):02d}"
    return None


def names_exact_series(
    parsed: ParsedRelease, titles: List[str], numbers: List[int]
) -> bool:
    """Return whether a release is named exactly like the requested series.

    Arc seasons and spin-offs such as "Kimetsu no Yaiba - Yuukaku-hen - 07" restart
    their numbers, so a longer name can mean a different episode 7. A release that
    names season 2 or later does not need this check.

    Args:
        parsed: Parsed release
        titles: Titles of the requested series
        numbers: Episode numbers that can follow the series name
    """
    if any(season > 1 for season in _named_seasons(parsed)):
        return True
    text = re.sub(r"^\s*\[[^\]]*\]", "", parsed.original_title)
    text = re.sub(r"[._]", " ", text)
    choices = "|".join(str(number) for number in numbers)
    marker = re.search(
        r"\bS\d{1,2}(?=E|\b)|\b1st\s+Season\b|\bSeason\s+1\b"
        rf"|\s-\s*0*(?:{choices})(?!\d)",
        text,
        re.IGNORECASE,
    )
    if not marker:
        return False
    name = re.sub(r"[\[(](?:19|20)\d{2}[\])]", " ", text[: marker.start()])
    known = {_key(_words(title)) for title in titles} - {""}
    if _key(_words(name)) in known:
        return True
    aliases = [_key(_words(alias)) for alias in _ALIAS_SEPARATOR.split(name)]
    aliases = [alias for alias in aliases if alias]
    return bool(aliases) and all(alias in known for alias in aliases)


def tv_rejections(
    parsed: ParsedRelease, context: TvSearchContext
) -> Dict[str, Optional[str]]:
    """Return why each strict rule rejects a TV release, or None where it passes."""
    return {
        "title": title_rejection(parsed, context.search_titles),
        "episode": episode_rejection(parsed, context),
        "special": special_rejection(parsed, context),
    }


def _named_seasons(parsed: ParsedRelease) -> Set[int]:
    """Return seasons a release names. aniparse also counts "Cour 2" as season 2."""
    return {
        int(number)
        for match in _NAMED_SEASON.findall(parsed.original_title.replace("_", " "))
        for number in match
        if number
    }


def _release_names(parsed: ParsedRelease) -> List[str]:
    title = parsed.original_title.replace("_", " ")
    names = [re.sub(r"^\s*\[[^\]]*\]", "", title), title]
    names.extend(_ALIAS_SEPARATOR.split(title))
    names.extend(title[match.end() :] for match in _FILM_LABEL.finditer(title))
    if parsed.series_title:
        names.append(parsed.series_title)
    return [name for name in names if _words(name)]


def _names_match(wanted: List[str], name: str) -> bool:
    if _starts_with(_words(name), wanted):
        return True
    series = _EPISODE_MARKER.split(name.replace(".", " "))[0]
    short = _words(series)
    # The release may use a shorter form of the requested title.
    if short and _starts_with(wanted, short):
        return True
    if len(short) > 1 and f" {' '.join(short)} " in f" {' '.join(wanted)} ":
        return True
    # "Demon Slayer - Kimetsu no Yaiba" also names "Kimetsu no Yaiba".
    return any(
        _key(_words(series[match.end() :])) == _key(wanted)
        for match in _SUBTITLE_SEPARATOR.finditer(series)
    )


def _starts_with(words: List[str], prefix: List[str]) -> bool:
    """Compare whole words, ignoring where either title puts its spaces."""
    key = _key(prefix)
    return any(_key(words[:end]) == key for end in range(1, len(words) + 1))


def _words(title: str) -> List[str]:
    decomposed = unicodedata.normalize("NFKD", title.casefold().replace("&", " and "))
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    words = re.sub(r"[^a-z0-9]+", " ", plain).split()
    return words[1:] if len(words) > 1 and words[0] in {"a", "an", "the"} else words


def _key(words: List[str]) -> str:
    """Join words and fold long vowels, so Haikyuu equals Haikyu."""
    return re.sub(r"uu|ou|oo", lambda match: match.group()[0], "".join(words))
