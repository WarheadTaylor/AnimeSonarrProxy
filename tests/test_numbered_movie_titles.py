"""Regression coverage for movies whose titles contain a number."""

from datetime import datetime, timezone
from typing import Optional

import pytest

from app.models import SearchResult
from app.services.metadata import MovieSearchContext
from app.services.release_matcher import release_matcher


def match(titles: list[str], year: Optional[int], release: str) -> Optional[str]:
    """Return the title sent to Radarr, or None when the release is rejected."""
    result = SearchResult(
        title=release,
        original_title=release,
        guid="https://nyaa.si/view/1",
        link="https://nyaa.si/download/1.torrent",
        info_url="https://nyaa.si/view/1",
        pub_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
        size=1024,
        seeders=1,
        peers=1,
        indexer="nyaa",
        categories=[5070],
    )
    context = MovieSearchContext(
        search_titles=titles, returned_title=titles[0], year=year
    )
    matched = release_matcher.match_movie(result, context)
    return matched.title if matched else None


@pytest.mark.parametrize(
    ("titles", "year", "release", "expected"),
    [
        # Start, middle, and end of the title.
        (
            ["5 Centimeters per Second"],
            2007,
            "[Grp] 5 Centimeters per Second (2007) [1080p]",
            "5 Centimeters per Second (2007) [1080p] -Grp",
        ),
        (
            ["009 Re:Cyborg"],
            2012,
            "[Grp] 009 RE:CYBORG 2012 1080p Bluray AVC",
            "009 Re:Cyborg (2012) 1080p Bluray AVC -Grp",
        ),
        (
            ["Mobile Suit Gundam 00 the Movie: A Wakening of the Trailblazer"],
            2010,
            "[Grp] Mobile Suit Gundam 00 The Movie - A Wakening of the Trailblazer "
            "(1280x720 Hi10P BD FLAC) [07532D54].mkv",
            "Mobile Suit Gundam 00 the Movie: A Wakening of the Trailblazer (2010) "
            "(1280x720 Hi10P BD FLAC) [07532D54].mkv -Grp",
        ),
        (
            ["Jujutsu Kaisen 0"],
            2021,
            "[Grp] Jujutsu Kaisen 0 (2021) [BD 1080p]",
            "Jujutsu Kaisen 0 (2021) [BD 1080p] -Grp",
        ),
        (
            ["Jujutsu Kaisen 0", "Jujutsu Kaisen 0 Movie"],
            2021,
            "[Grp] Jujutsu Kaisen 0 (Movie) [JPBD Remux 1080p FLAC]",
            "Jujutsu Kaisen 0 (2021) [JPBD Remux 1080p FLAC] -Grp",
        ),
        (
            ["Jujutsu Kaisen 0"],
            2021,
            "Jujutsu.Kaisen.0.2021.1080p.BluRay.x264-GRP",
            "Jujutsu Kaisen 0 (2021) 1080p.BluRay.x264-GRP -GRP",
        ),
        (
            ["Jujutsu Kaisen 0"],
            2021,
            "[Grp] Jujutsu Kaisen 0 - 2021 [1080p]",
            "Jujutsu Kaisen 0 (2021) [1080p] -Grp",
        ),
        # Decimals.
        (
            ["Evangelion: 2.0 You Can (Not) Advance"],
            2009,
            "[Grp] Evangelion 2.0 You Can (Not) Advance - Movie [1080p]",
            "Evangelion: 2.0 You Can (Not) Advance (2009) Movie [1080p] -Grp",
        ),
        (
            ["Evangelion: 3.0+1.0 Thrice Upon a Time"],
            2021,
            "[Grp] Evangelion 3.0+1.0 Thrice Upon a Time [BD 1080p]",
            "Evangelion: 3.0+1.0 Thrice Upon a Time (2021) [BD 1080p] -Grp",
        ),
        (
            ["Evangelion 3.33"],
            2012,
            "[Grp] Evangelion 3.33 (2012) [1080p]",
            "Evangelion 3.33 (2012) [1080p] -Grp",
        ),
        # Numbers that look like a year.
        (
            ["Space Battleship Yamato 2199"],
            2014,
            "[Grp] Space Battleship Yamato 2199 (2014) [1080p]",
            "Space Battleship Yamato 2199 (2014) [1080p] -Grp",
        ),
        (
            ["Blade Runner Black Out 2022"],
            2017,
            "[Grp] Blade Runner Black Out 2022 [1080p]",
            "Blade Runner Black Out 2022 (2017) [1080p] -Grp",
        ),
        # Numbered movies and parts, including roman numerals.
        (
            ["Detective Conan Movie 14"],
            2010,
            "[Grp] Detective Conan [Movie 14] (2010) [1080p]",
            "Detective Conan Movie 14 (2010) [1080p] -Grp",
        ),
        (
            ["Detective Conan Movie 4"],
            2000,
            "[Grp] Detective Conan Movie 04 [1080p]",
            "Detective Conan Movie 4 (2000) [1080p] -Grp",
        ),
        (
            ["Kizumonogatari Part 1"],
            2016,
            "[Grp] Kizumonogatari (Part 1) [1080p]",
            "Kizumonogatari Part 1 (2016) [1080p] -Grp",
        ),
        (
            ["Kizumonogatari Part I"],
            2016,
            "[Grp] Kizumonogatari [Part 1] [1080p]",
            "Kizumonogatari Part I (2016) [1080p] -Grp",
        ),
        (
            ["Mobile Suit Gundam III"],
            1982,
            "[Grp] Mobile Suit Gundam 3 (1982) [1080p]",
            "Mobile Suit Gundam III (1982) [1080p] -Grp",
        ),
        # Only an alias carries the number.
        (
            ["5 Centimeters per Second"],
            2007,
            "[Grp] Byousoku (5 Centimeters per Second) [BD 1080p]",
            "5 Centimeters per Second (2007) [BD 1080p] -Grp",
        ),
        (
            ["5 Centimeters per Second"],
            2007,
            "[Grp] Byousoku (BD Remux 1080p) [Dual-Audio] | 5 Centimeters per Second",
            "5 Centimeters per Second (2007) (BD Remux 1080p) [Dual-Audio] -Grp",
        ),
    ],
)
def test_numbered_movie_is_matched_with_clean_title(
    titles: list[str], year: int, release: str, expected: str
) -> None:
    """A number from the requested title neither rejects nor mangles a movie."""
    assert match(titles, year, release) == expected


@pytest.mark.parametrize(
    ("titles", "release"),
    [
        # Episodes of a related series.
        (["Jujutsu Kaisen 0"], "[Grp] Jujutsu Kaisen - 05 [1080p]"),
        (["Jujutsu Kaisen 0"], "[Grp] Jujutsu Kaisen - 0 [1080p]"),
        (["Jujutsu Kaisen 0"], "[Grp] Jujutsu Kaisen - 00 [1080p]"),
        (["Jujutsu Kaisen 0"], "[Grp] Jujutsu Kaisen S02E05 [1080p]"),
        (["Detective Conan Movie 14"], "[Grp] Detective Conan - 14 [1080p]"),
        (["Mobile Suit Gundam III"], "[Grp] Mobile Suit Gundam - 03 [1080p]"),
        (["Mazinkaiser X"], "[Grp] Mazinkaiser 10 [1080p]"),
        # Episodes of a series that shares the numbered title.
        (["Jujutsu Kaisen 0"], "[Grp] Jujutsu Kaisen 0 - 05 [1080p]"),
        (["Jujutsu Kaisen 0"], "[Grp] Jujutsu Kaisen 0 05 [1080p]"),
        (["Jujutsu Kaisen 0"], "[Grp] Jujutsu Kaisen 0 S01E05 [1080p]"),
        (["Jujutsu Kaisen 0"], "[Grp][Jujutsu Kaisen 0][05][1080p]"),
        (["Galaxy Express 999"], "[Grp] Galaxy Express 999 - 043 [DVD]"),
        (["Space Battleship Yamato 2199"], "[Grp] Space Battleship Yamato 2199 - 05"),
        # The episode number equals the title number.
        (["5 Centimeters per Second"], "[Grp] 5 Centimeters per Second - 05 [1080p]"),
        (["5 Centimeters per Second"], "[Grp] 5 Centimeters per Second - 5 [1080p]"),
        # A number that the title does not explain.
        (["Evangelion 3.0"], "[Grp] Evangelion 3.0 (-120min) You Can (Not) Redo [BD]"),
        (["Detective Conan Movie 14"], "[Grp] Detective Conan [Movie 15] [1080p]"),
        (["Galaxy Express 999"], "[Grp] Galaxy Express 999 - Movie 1 [BD][1080p]"),
        # Batches and movie packs.
        (["Jujutsu Kaisen 0"], "[Grp] Jujutsu Kaisen 01-24 [1080p]"),
        (["Jujutsu Kaisen 0"], "[Grp] Jujutsu Kaisen 0 01-24 [1080p]"),
        (["Jujutsu Kaisen 0"], "[Grp] Jujutsu Kaisen 0 ~ 12 [1080p]"),
        (["Jujutsu Kaisen 0"], "[Grp] Jujutsu Kaisen 0 [1080p] (Batch)"),
        (["Galaxy Express 999"], "[Grp] Galaxy Express 999 - Movies [BDRip][1080p]"),
        (
            ["5 Centimeters per Second"],
            "[Grp] Makoto Shinkai Movie Collection [BD1080p] "
            "(5 Centimeters per Second+The Garden of Words+Your Name.)",
        ),
        # Titles that are only digits once non-Latin text is ignored.
        (["Haikyuu", "ハイキュー 2", "劇場版 0"], "[Grp] Haikyuu - 02 [1080p]"),
        (["Haikyuu", "ハイキュー 2", "劇場版 0"], "[Grp] Haikyuu 2 [1080p]"),
        (["Eighty Six", "86"], "[Grp] Eighty Six - 86 [1080p]"),
    ],
)
def test_unexplained_number_still_rejects_movie(
    titles: list[str], release: str
) -> None:
    """Episodes and packs are not movies because the title has a number."""
    assert match(titles, None, release) is None


def test_year_after_a_year_like_title_number_is_still_checked() -> None:
    """The release year decides, not the number in the title."""
    titles = ["Blade Runner Black Out 2022"]

    assert match(titles, 2017, "[Grp] Blade Runner Black Out 2022 (2017) [1080p]")
    assert not match(titles, 2017, "[Grp] Blade Runner Black Out 2022 (2019) [1080p]")


def test_metadata_noise_does_not_reject_a_numbered_movie_that_parsed_cleanly() -> None:
    """Parsing without the title must not invent episodes for an accepted movie."""
    release = (
        "[Grp] Evangelion 3.0+1.0 Thrice Upon a Time (BDRip 1080p HEVC EAC3) [24DC52FF]"
    )

    assert match(["Evangelion: 3.0+1.0 Thrice Upon a Time"], 2021, release)


def test_word_of_the_title_is_not_returned_as_release_group() -> None:
    """The "(Not)" in a title is not the release group."""
    release = "Evangelion 2.0 You Can (Not) Advance (1080p) [@Home]"

    assert (
        match(["Evangelion: 2.0 You Can (Not) Advance"], 2009, release)
        == "Evangelion: 2.0 You Can (Not) Advance (2009) (1080p) [@Home] -@Home"
    )


def test_unnumbered_movie_with_number_is_still_rejected() -> None:
    """A title without a number explains no numbers."""
    assert match(["Suzume"], 2022, "[Grp] Suzume (2022) [1080p]")
    assert match(["Suzume"], 2022, "[Grp] Suzume - 05 [1080p]") is None
