"""Optional stricter checks for releases the release matcher already accepted.

The rules only ever remove results. Each one is narrower than it could be, because
losing a correct release is worse than letting a wrong one through.
"""

import re
import unicodedata
from typing import Dict, List, Optional, Set, Tuple

from app.services.metadata import MAX_SEASONAL_EPISODE, TvSearchContext
from app.services.release_parser import PICTURE_SIZE, ParsedRelease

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
_LABEL_GROUP = r"^\s*\[(?!(?:OVA|OAD|(?:TV\s*)?Special)s?\])[^\]]*\]"
_YEAR = r"(?:19|20)\d{2}\b"
# A year after a dash is not an episode number.
_NUMBER_MARKER = rf"\s-\s*(?!{_YEAR})\d|\bS\d+\s?E\d+|\bEP?\s?\d+"
_BARE_NUMBER = rf"\s(?!{_YEAR})\d{{1,4}}(?:v\d+)?(?=\s|$)"
_EXTRA = r"(?:(?<![a-z])|(?<=\de))(?:tv\s?)?{}s?(?![a-z])"
_OVA_LABEL = re.compile(_EXTRA.format("(?:ova|oad)"))
_EXTRA_LABEL = re.compile(_EXTRA.format("(?:ova|oad|special)"))
# After the episode number, "Special" can also start or end an episode title.
_SPECIAL_AFTER_NUMBER = re.compile(
    r"^[\s\d-]*(?:v\d+)?[\s-]*(?:tv\s?)?specials?\s*-?\s*"
    r"(?=$|[\[(]|\d|web|bd|blu)"
    r"|[\[(][^\])]*(?<![a-z])specials?(?![a-z]|\s+edition)[^\])]*[\])]"
)
_SPECIAL_SEASON = re.compile(r"\bs0+\s?e\d")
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
# Releases write "4th Stage" for "Fourth Stage".
_ORDINALS = {
    "first": "1st",
    "second": "2nd",
    "third": "3rd",
    "fourth": "4th",
    "fifth": "5th",
    "sixth": "6th",
    "seventh": "7th",
    "eighth": "8th",
    "ninth": "9th",
    "tenth": "10th",
}
# A season with its own episode number, as in "S02E13", "S2 - 13" or
# "2nd Season - 13".
_SEASON_NUMBER = re.compile(
    r"(?:\bS(\d{1,2})|\b(\d{1,2})(?:st|nd|rd|th)\s+Season|\bSeason\s+(\d{1,2}))"
    r"\s*(?:-\s*)?(?:E|EP|Episode)?\s*0*(\d{1,4})(?:v\d+)?(?!\w)",
    re.IGNORECASE,
)
# Larger numbers, as in "Mob Psycho 100", are part of a name.
MAX_SEQUEL_NUMBER = 13
_SEQUEL = re.compile(r"(.*\S)\s+(\d{1,2}|[ivx]+)\s*", re.IGNORECASE)
_LATER_SEASON = re.compile(
    r"(.+?)[\s:-]+(?:the\s+)?(?:"
    r"(?:second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|"
    r"eleventh|twelfth|final)\s+season"
    r"|season\s+(?:two|three|four|five|six|seven|eight|nine|ten|eleven|twelve))"
    r"(?:[\s:-]+(?:part|cour)\s+(?:\d+|[ivx]+))?",
    re.IGNORECASE,
)
_SPECIAL_NUMBER = re.compile(r"\bS00E(\d{1,3})", re.IGNORECASE)
# "Title II + OVA" is a season pack that only includes the special.
_EXTRA_IN_PACK = re.compile(
    r"[+&]\s*(?:tv\s*)?(?:ova|oad|special)s?(?![a-z])", re.IGNORECASE
)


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
    seasons = _named_seasons(parsed.original_title)
    if not seasons or seasons & {1, context.season}:
        return None
    # TVDB can count "Title 2nd Season" as the second cour of season 1.
    seasons = _named_seasons(
        _outside_titles(parsed.original_title, context.entry_titles)
    )
    if not seasons:
        return None
    return f"release names season {min(seasons)}"


def special_rejection(parsed: ParsedRelease, context: TvSearchContext) -> Optional[str]:
    """Return why a release is not the requested special, or None if it may be.

    Only explicit S00 numbers are compared. Release groups number OVAs their own way.
    """
    if not context.is_special:
        return None
    if _names_extra_in_pack(parsed.original_title) and not any(
        _names_extra_in_pack(title) for title in context.known_titles
    ):
        return "release is a pack that includes extras"
    episode_title = "".join(_words(context.episode_title or ""))
    if episode_title and episode_title in "".join(_words(parsed.original_title)):
        return None
    if not names_special(parsed):
        return "keyword is only part of another word"
    numbers = {int(n) for n in _SPECIAL_NUMBER.findall(parsed.original_title)}
    if numbers and context.season == 0 and context.episode not in numbers:
        return f"release names S00E{min(numbers):02d}"
    sequel = _sequel_of_first_run_special(parsed, context)
    return f"release names sequel {sequel}" if sequel else None


def _names_extra_in_pack(text: str) -> bool:
    return bool(_EXTRA_IN_PACK.search(re.sub(r"[._]", " ", text)))


def _sequel_of_first_run_special(
    parsed: ParsedRelease, context: TvSearchContext
) -> Optional[int]:
    """Return the sequel number of a release if the special precedes all sequels.

    Only an entry named like "Title OVA" proves that. Any other special can belong
    to a sequel, so "Title II OVA" may be correct.
    """
    series = [*context.series_titles, context.returned_title]
    first_run = {
        _key([*_words(title), label])
        for title in series
        for label in ("ova", "oad", "special")
    }
    if not any(_key(_words(title)) in first_run for title in context.entry_titles):
        return None
    text = re.sub(_LABEL_GROUP, "", parsed.original_title, flags=re.IGNORECASE)
    text = re.sub(r"[._]", " ", text)
    return next(
        (
            number
            for alias in _ALIAS_SEPARATOR.split(text)
            if (number := _sequel_after_title(alias, series)) and number > 1
        ),
        None,
    )


def conflicts_with_first_season(
    parsed: ParsedRelease, years: List[int], titles: List[str]
) -> bool:
    """Return whether a release names a year outside the first season.

    Years inside a requested title, such as "Maou 2099", are ignored. After the
    episode number only a bracketed year counts, not CRCs or episode titles.

    Args:
        parsed: Parsed release
        years: Years in which the first season aired
        titles: Titles of the requested series
    """
    if not years:
        return False
    text = _outside_titles(PICTURE_SIZE.sub(" ", parsed.original_title), titles)
    marker = re.search(_NUMBER_MARKER, text, re.IGNORECASE)
    name = text[: marker.start()] if marker else text
    details = text[marker.start() :] if marker else ""
    named = re.findall(rf"\b({_YEAR})", name)
    named += re.findall(rf"[\[(]\s*({_YEAR})\s*[\])]", details)
    return any(int(year) not in years for year in named)


def names_extra(parsed: ParsedRelease, titles: List[str]) -> bool:
    """Return whether a release is labeled as an OVA, OAD or special.

    Labels inside a requested title, such as "Special A", are ignored.
    """
    text = _outside_titles(parsed.original_title, titles)
    if _SPECIAL_SEASON.search(text) or _OVA_LABEL.search(text):
        return True
    marker = re.search(f"{_NUMBER_MARKER}|{_BARE_NUMBER}", text, re.IGNORECASE)
    if not marker:
        return bool(_EXTRA_LABEL.search(text))
    return bool(
        _EXTRA_LABEL.search(text[: marker.start()])
        or _SPECIAL_AFTER_NUMBER.search(text[marker.end() :])
    )


def names_later_sequel(parsed: ParsedRelease, titles: List[str], season: int) -> bool:
    """Return whether a sequel number after the title is above the season.

    "One Punch Man 3 - 05" is not season 1, although it names no season.
    """
    text, marker = _numbered_name(parsed)
    if marker:
        return is_later_sequel(text[: marker.start()], titles, season)
    # Without a marker, a plain number after the title can be the episode.
    return any(
        (_sequel_after_title(alias, titles) or 0) > season
        for alias in _ALIAS_SEPARATOR.split(text)
    )


def names_other_season(
    parsed: ParsedRelease, other_titles: List[str], known_titles: List[str]
) -> bool:
    """Return whether a release has the title of a different season.

    Sequels such as "Kakegurui XX - 11" restart their numbers but name no season.

    Args:
        parsed: Parsed release
        other_titles: Titles that only name other seasons
        known_titles: Titles of the requested series, season, and cour
    """
    text, marker = _numbered_name(parsed)
    if not marker or not other_titles:
        return False
    aliases = [
        alias
        for alias in _ALIAS_SEPARATOR.split(text[: marker.start()])
        if not has_exact_title(alias, known_titles)
    ]
    return any(has_exact_title(alias, other_titles) for alias in aliases)


def names_known_episode(parsed: ParsedRelease, context: TvSearchContext) -> bool:
    """Return whether the matched absolute number is another episode's own number.

    "S02E13" is not S02E01 with absolute number 13 if season 2 has an episode 13.
    """
    text = re.sub(r"[._]", " ", parsed.original_title)
    named = {
        (int(first or second or third), int(number))
        for first, second, third, number in _SEASON_NUMBER.findall(text)
    }
    if len(named) != 1:
        return False
    season, number = named.pop()
    return (
        number == context.absolute_episode
        and (season, number) != (context.season, context.episode)
        and (season, number) in context.known_episodes
    )


def _numbered_name(parsed: ParsedRelease) -> Tuple[str, Optional["re.Match[str]"]]:
    """Return release text without its group, and where its number starts."""
    text = re.sub(_LABEL_GROUP, "", parsed.original_title, flags=re.IGNORECASE)
    text = re.sub(r"[._]", " ", text)
    numbers = "|".join(str(number) for number in parsed.episode_numbers) or "0"
    number = rf"0*(?:{numbers})(?:v\d+)?"
    marker = re.search(
        rf"{_NUMBER_MARKER}|\bS\d+\b|\s{number}(?=\s*(?:[\[(]|$))"
        # "Title III-04v2", "Title III – 04", "Title III #04" and "[Title III][04]".
        # A dash after a digit can be a range, as in "02-12".
        rf"|(?:(?<=[^\W\d_])-|\s[\u2013\u2014#]\s*){number}(?!\w)"
        rf"|[\[(]\s*{number}\s*[\])]",
        text,
        re.IGNORECASE,
    )
    return text, marker


def is_later_sequel(name: str, titles: List[str], season: int) -> bool:
    """Check a candidate name before accepting it as a series alias."""
    if has_exact_title(name, titles):
        return False
    for alias in _ALIAS_SEPARATOR.split(name):
        if has_exact_title(alias, titles):
            continue
        if (_sequel_after_title(alias, titles, digits=True) or 0) > season:
            return True
        later = _LATER_SEASON.fullmatch(alias.strip())
        if season == 1 and later and has_exact_title(later[1], titles):
            return True
        match = _SEQUEL.fullmatch(alias.strip())
        if not match:
            continue
        token = match.group(2).casefold()
        number = int(token) if token.isdigit() else ROMAN_NUMERALS.get(token, 0)
        # A group may insert a subtitle before the season, as in
        # "Dungeon ...: Familia Myth V - 08". Keep confirmed numeric names.
        base = match.group(1)
        if re.search(r"\b(?:part|cour|arc)$", base, re.IGNORECASE):
            continue
        if season < number <= MAX_SEQUEL_NUMBER and (
            has_exact_title(base, titles)
            or has_exact_title(_SUBTITLE_SEPARATOR.split(base, maxsplit=1)[0], titles)
        ):
            return True
    return False


def _sequel_after_title(
    alias: str, titles: List[str], *, digits: bool = False
) -> Optional[int]:
    """Return the sequel number that directly follows a requested title.

    The longest requested title counts, so a numeral inside it is not a sequel
    marker. A subtitle can follow the number, as in "Title IV: Some Arc".

    Args:
        alias: One name from a release title
        titles: Titles of the requested series
        digits: Whether "Title 3" counts besides "Title III"
    """
    text = _plain(alias)
    words = list(re.finditer(r"[a-z0-9]+", text))
    if len(words) > 1 and words[0].group() in {"a", "an", "the"}:
        words = words[1:]
    known = {_key(_words(title)) for title in titles} - {""}
    end = len(words)
    while end and _key([word.group() for word in words[:end]]) not in known:
        end -= 1
    if end in (0, len(words)) or re.search(
        r"[+~/]", text[words[end - 1].end() : words[end].start()]
    ):
        return None
    token = words[end].group()
    rest = text[words[end].end() :]
    subtitle = not rest.strip() or re.match(r"\s*(?::|-\s|\s-)", rest)
    if token.isdigit():
        number = int(token) if digits and subtitle else 0
    elif token == "x" and not subtitle:
        # "Title x Other Title" is a crossover.
        number = 0
    else:
        number = ROMAN_NUMERALS.get(token, 0)
    return number if 0 < number <= MAX_SEQUEL_NUMBER else None


def names_special(parsed: ParsedRelease) -> bool:
    """Recognize explicit OVA, OAD and special labels, including OVA05."""
    return bool(_SPECIAL_KEYWORD.search(parsed.original_title.replace("_", " ")))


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
    if any(season > 1 for season in _named_seasons(parsed.original_title)):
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
    name = text[: marker.start()]
    if has_exact_title(name, titles):
        return True
    # A series may have an optional release year. Named entries below must
    # retain it because two different seasons can share the rest of the title.
    without_year = re.sub(r"[\[(](?:19|20)\d{2}[\])]", " ", name)
    return without_year != name and has_exact_title(without_year, titles)


def names_fallback_series(parsed: ParsedRelease, title: str) -> bool:
    """Recognize a raw absolute release by its parsed name or a full alias."""
    wanted = _key(_words(title))
    if not wanted:
        return False
    if _key(_words(parsed.series_title or "")) == wanted:
        return True
    name = re.sub(r"^\s*\[[^\]]*\]", "", parsed.original_title)
    name = re.split(r"\s-\s*\d", name, maxsplit=1)[0]
    return any(_key(_words(alias)) == wanted for alias in name.split("|"))


def names_exact_entry(parsed: ParsedRelease, titles: List[str], episode: int) -> bool:
    """Require the mapped season or cour name immediately before its own number."""
    if parsed.episode_numbers != [episode]:
        return False
    text = re.sub(r"^\s*\[[^\]]*\]", "", parsed.original_title)
    text = re.sub(r"[._]", " ", text)
    marker = re.search(
        rf"(?:\s-\s*|(?<=[^\W\d_])-|\bS0?1E)0*{episode}(?:v\d+)?\b",
        text,
        re.IGNORECASE,
    )
    return bool(marker and has_exact_title(text[: marker.start()], titles))


def has_exact_title(name: str, titles: List[str]) -> bool:
    """Check a complete name or a list of aliases against the requested titles."""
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


def _named_seasons(text: str) -> Set[int]:
    """Return seasons a release names. aniparse also counts "Cour 2" as season 2."""
    return {
        int(number)
        for match in _NAMED_SEASON.findall(re.sub(r"[._]", " ", text))
        for number in match
        if number
    }


def _plain(text: str) -> str:
    """Casefold text and remove accents."""
    decomposed = unicodedata.normalize("NFKD", text.casefold().replace("&", " and "))
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def _outside_titles(name: str, titles: List[str]) -> str:
    """Return plain release text without its group and the requested titles."""
    text = re.sub(_LABEL_GROUP, "", name, flags=re.IGNORECASE)
    text = re.sub(r"[._]", " ", _plain(text))
    wanted = set(titles)
    for title in titles:
        # A release can use the subtitle alone, but one word could be a label.
        parts = re.split(r":\s|\s-\s", title)
        wanted.update(part for part in parts if len(_words(part)) > 1)
    for title in sorted(wanted, key=len, reverse=True):
        pattern, words = _title_pattern(title)
        if words:
            text = re.sub(pattern, " ", text, count=1 if words == 1 else 0)
    return text


def _title_pattern(title: str) -> Tuple[str, int]:
    """Build a pattern for a title in plain text and count its words."""
    tokens = list(re.finditer(r"[^\W_]+", _plain(title)))
    pattern = r"(?<![^\W_])"
    for index, token in enumerate(tokens):
        if index:
            gap = token.string[tokens[index - 1].end() : token.start()]
            # Do not join a title to a word in the next bracket.
            pattern += r"[\W_]*" if re.search(r"[\[\]()]", gap) else r"[^\w\[\]()]*"
        # Long vowels can be written in several ways, as in _key.
        word = re.sub(r"uu|ou|oo", lambda match: match.group()[0], token.group())
        word = word.replace("u", "uu?").replace("o", "o[uo]?")
        if index == 0 and len(tokens) > 1 and token.group() in {"a", "an", "the"}:
            word = f"(?:{word})?"
        pattern += word
    return pattern + r"(?![^\W_])", len(tokens)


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
    words = re.sub(r"[^a-z0-9]+", " ", _plain(title)).split()
    return words[1:] if len(words) > 1 and words[0] in {"a", "an", "the"} else words


def _key(words: List[str]) -> str:
    """Join words and fold spellings, so Haikyuu equals Haikyu."""
    joined = "".join(_ORDINALS.get(word, word) for word in words)
    return re.sub(r"uu|ou|oo", lambda match: match.group()[0], joined)
