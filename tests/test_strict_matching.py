"""Coverage for the strict matching rules and their modes."""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from pydantic import ValidationError

from app.config import Settings, settings
from app.models import SearchResult
from app.services.metadata import MovieSearchContext, TvSearchContext
from app.services.release_matcher import release_matcher

# Real Nyaa release titles. "correct" is a hand judgement. A wrong release with no
# "rejected_by" is a known limit: both the current and the strict rules accept it.
CASES: List[Dict[str, Any]] = json.loads(
    (Path(__file__).parent / "fixtures" / "strict_matching_cases.json").read_text(
        encoding="utf-8"
    )
)


RULE_SETTINGS = {
    "title": "STRICT_TITLE_MATCHING",
    "episode": "STRICT_EPISODE_MATCHING",
    "special": "STRICT_SPECIAL_MATCHING",
}


def set_modes(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """Set every strict matching rule to one mode."""
    for name in RULE_SETTINGS.values():
        monkeypatch.setattr(settings, name, mode)


def make_result(title: str) -> SearchResult:
    """Create a search result carrying only a release title."""
    return SearchResult(
        title=title,
        guid="https://nyaa.si/view/1",
        link="https://nyaa.si/download/1.torrent",
        pub_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
        size=1,
    )


def make_context(case: Dict[str, Any]) -> TvSearchContext:
    """Create the search context described by a fixture case."""
    return TvSearchContext(
        tvdb_id=1,
        season=case["season"],
        episode=case["episode"],
        absolute_episode=case["absolute"],
        search_titles=case["titles"],
        returned_title=case["titles"][0],
        episode_title=case["episode_title"],
        is_special=case["season"] == 0,
    )


def match(
    monkeypatch: pytest.MonkeyPatch, mode: str, case: Dict[str, Any]
) -> Optional[SearchResult]:
    """Match a fixture case in the given strict matching mode."""
    set_modes(monkeypatch, mode)
    return release_matcher.match_tv(make_result(case["release"]), make_context(case))


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["release"][:60])
def test_corpus_case_in_every_mode(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    case: Dict[str, Any],
) -> None:
    """Shadow mode returns today's result; only "on" drops what the rules reject."""
    caplog.set_level(logging.INFO, logger="app.services.release_matcher")
    rule = case["rejected_by"]
    assert not (case["correct"] and rule)

    current = match(monkeypatch, "off", case)
    assert current is not None
    assert not caplog.records

    assert match(monkeypatch, "shadow", case) == current
    logged = [record.getMessage() for record in caplog.records]
    if rule:
        # A release can break several rules; each one is logged.
        assert any(f"would reject: {rule}:" in message for message in logged)
        assert all(case["release"][:20] in message for message in logged)
    else:
        assert logged == []

    assert match(monkeypatch, "on", case) == (None if rule else current)


@pytest.mark.parametrize(
    "titles,season,episode,absolute,release,kept",
    [
        # Synthetic scene-style names: no Newznab provider was available to sample.
        (["Show Name"], 2, 1, 13, "Show.Name.S02E01.1080p.WEB.H264-GRP", True),
        (["Show Name"], 9, 1, 156, "Show.Name.S01E156.1080p.WEB.H264-GRP", True),
        (["Show Name"], 9, 1, 156, "Show.Name.S08E156.1080p.WEB.H264-GRP", True),
        (["Show Name"], 1, 5, 5, "Show.Name.2024.S01E05.1080p.WEB.H264-GRP", True),
        (["The Show Name"], 1, 5, 5, "Show.Name.S01E05.1080p.WEB.H264-GRP", True),
        (["Haikyū!!"], 1, 5, 5, "Haikyuu.S01E05.1080p.BluRay.x264-GRP", True),
        (["Show Name"], 1, 5, 5, "Show.Name.S02E05.1080p.WEB.H264-GRP", False),
        (["Show Name"], 2, 1, 13, "Show.Name.S03E13.1080p.WEB.H264-GRP", False),
        (["Air"], 1, 5, 5, "Fairy.Tail.S01E05.1080p.WEB.H264-GRP", False),
    ],
)
def test_synthetic_scene_names(
    monkeypatch: pytest.MonkeyPatch,
    titles: List[str],
    season: int,
    episode: int,
    absolute: int,
    release: str,
    kept: bool,
) -> None:
    """Dotted names follow the same rules."""
    case = {
        "titles": titles,
        "season": season,
        "episode": episode,
        "absolute": absolute,
        "episode_title": None,
        "release": release,
    }
    assert match(monkeypatch, "off", case) is not None
    assert (match(monkeypatch, "on", case) is not None) == kept


@pytest.mark.parametrize(
    "release,kept",
    [
        ("Akira 1988 (BD 1080p FLAC x265)", True),
        (
            "[KOTEX] Ansatsusha de Aru Ore no Status ga Yuusha yori mo Akiraka ni "
            "Tsuyoi no da ga Subs+Fonts for ReinForce [BD].zip",
            False,
        ),
    ],
)
def test_strict_title_rule_covers_movies(
    monkeypatch: pytest.MonkeyPatch, release: str, kept: bool
) -> None:
    """Movie matches use the title rule only."""
    context = MovieSearchContext(["Akira"], "Akira", 1988)
    result = make_result(release)
    set_modes(monkeypatch, "shadow")
    assert release_matcher.match_movie(result, context) is not None
    set_modes(monkeypatch, "on")
    assert (release_matcher.match_movie(result, context) is not None) == kept


@pytest.mark.parametrize(
    "title,year,release",
    [
        (
            "Jujutsu Kaisen 0",
            2021,
            "[AkihitoSubs] Gekijouban Jujutsu Kaisen 0 Movie [Dual-Audio][BD 1080p]",
        ),
        ("Koe no Katachi", 2016, "Eiga Koe no Katachi | Honorifics | Signs | Lyrics"),
        ("Spirited Away", 2001, "cor.movie.spirited.away"),
        (
            "5 Centimeters Per Second",
            2007,
            "[DBD-Raws][秒速5厘米/5 Centimeters Per Second/秒速5センチメートル][1080P]",
        ),
    ],
)
def test_strict_title_rule_keeps_labelled_movies(
    monkeypatch: pytest.MonkeyPatch, title: str, year: int, release: str
) -> None:
    """Real releases with a film label or CJK aliases around the title are kept."""
    set_modes(monkeypatch, "on")
    context = MovieSearchContext([title], title, year)
    assert release_matcher.match_movie(make_result(release), context) is not None


def test_slash_in_a_title_does_not_split_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """A shared word before a slash must not match a different series."""
    case = {
        "titles": ["Fate/Zero"],
        "season": 1,
        "episode": 5,
        "absolute": 5,
        "episode_title": None,
        "release": "[Grp] Fate/stay night - 05 (1080p)",
    }
    assert match(monkeypatch, "on", case) is None


@pytest.mark.parametrize("enforced", RULE_SETTINGS)
def test_rules_are_switched_separately(
    monkeypatch: pytest.MonkeyPatch, enforced: str
) -> None:
    """Enforcing one rule does not enforce the others."""
    cases = {
        "title": (["Air"], 1, 5, 5, "[Grp] Fairy Tail - 05 (1080p)"),
        "episode": (["Show Name"], 1, 5, 5, "[Grp] Show Name S23E05 (1080p)"),
        "special": (["Casanova"], 0, 5, 5, "[Grp] Casanova - 03 (1080p)"),
    }
    for other in ("off", "shadow"):
        for rule, (titles, season, episode, absolute, release) in cases.items():
            case = {
                "titles": titles,
                "season": season,
                "episode": episode,
                "absolute": absolute,
                "episode_title": None,
                "release": release,
            }
            set_modes(monkeypatch, other)
            monkeypatch.setattr(settings, RULE_SETTINGS[enforced], "on")
            result = release_matcher.match_tv(make_result(release), make_context(case))
            assert (result is None) == (rule == enforced)


@pytest.mark.parametrize("name", RULE_SETTINGS.values())
def test_strict_matching_settings(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """The rules are on by default and unknown modes fail at startup."""
    monkeypatch.delenv(name, raising=False)
    assert getattr(Settings(_env_file=None), name) == "on"
    monkeypatch.setenv(name, "shadow")
    assert getattr(Settings(_env_file=None), name) == "shadow"
    monkeypatch.setenv(name, "maybe")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
