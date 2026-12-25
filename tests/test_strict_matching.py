"""Coverage for the optional strict matching rules and their shadow mode."""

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
    monkeypatch.setattr(settings, "STRICT_MATCHING", mode)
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
        assert len(logged) == 1
        assert f"would reject: {rule}:" in logged[0]
        assert case["release"][:20] in logged[0]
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
    monkeypatch.setattr(settings, "STRICT_MATCHING", "shadow")
    assert release_matcher.match_movie(result, context) is not None
    monkeypatch.setattr(settings, "STRICT_MATCHING", "on")
    assert (release_matcher.match_movie(result, context) is not None) == kept


def test_strict_matching_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """The rules are off by default and unknown modes fail at startup."""
    monkeypatch.delenv("STRICT_MATCHING", raising=False)
    assert Settings(_env_file=None).STRICT_MATCHING == "off"
    monkeypatch.setenv("STRICT_MATCHING", "shadow")
    assert Settings(_env_file=None).STRICT_MATCHING == "shadow"
    monkeypatch.setenv("STRICT_MATCHING", "maybe")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
