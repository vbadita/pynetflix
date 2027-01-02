"""Turn Netflix's flat title strings into show / season / episode parts.

Netflix exports titles like "Dark: Season 1: Secrets" or
"Stranger Things: Stranger Things 4: Chapter One" or just "The Irishman".
There is no explicit movie/series flag, so we use the season marker.
"""

import re
import unicodedata
from dataclasses import dataclass

_WORD_NUMBERS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}

# Labels are matched after normalize(), so these are lower case and without accents ("Säsong" -> "sasong").
# English, Spanish/Portuguese, German, French, Romanian, Italian, Dutch, Swedish, Danish,
# Norwegian, Polish/Turkish, Finnish.
_SEASON_WORDS = ("season|series|temporada|staffel|saison|sezonul|stagione|seizoen|sasong|sæson|sesong|"
                 "sezon|kausi")
_PART_WORDS = "part|volume|vol|book|chapter|collection|parte|partea|partie|teil|deel|libro|livro|livre|buch"
_NUMBER = r"(\d+|" + "|".join(_WORD_NUMBERS) + ")"
_SEASON_RE = re.compile(rf"(?:{_SEASON_WORDS}|{_PART_WORDS}) {_NUMBER}")
_NUMBER_FIRST_SEASON_RE = re.compile(r"(\d+) sezon")  # Turkish: "1. Sezon"
_SINGLE_SEASON_RE = re.compile(r"limited series|mini ?series?|serie limitada")
# Labels that count real seasons. "Part 2" or "Volume 3" may be half of one, so they're not here.
_TRUE_SEASON_RE = re.compile(
    rf"(?:{_SEASON_WORDS}) \w+|{_NUMBER_FIRST_SEASON_RE.pattern}|{_SINGLE_SEASON_RE.pattern}")
# Whole episode titles that are only a number. "Chapter 9" isn't here: The Mandalorian (and House
# of Cards) keep counting chapters across seasons, so it isn't the number within the season.
_GENERIC_EPISODE_RE = re.compile(
    r"(?:episode|episodio|episodul|folge|aflevering|avsnitt|afsnit|odcinek|jakso) (\d+)|(\d+) bolum")
_EPISODE_NUM_RE = re.compile(r"\s*\((?:episode|ep\.?)\s*(\d+)\)\s*$", re.IGNORECASE)


@dataclass
class ParsedTitle:
    name: str                       # show or movie name
    kind: str                       # "movie" or "series"
    season_label: str | None = None
    season_number: int | None = None
    episode_title: str | None = None
    episode_number: int | None = None


def season_number_from_label(label: str) -> int | None:
    """The number in a season label in any of the supported languages ("Stagione 2" -> 2), else None."""
    label = normalize(label)
    m = _SEASON_RE.fullmatch(label) or _NUMBER_FIRST_SEASON_RE.fullmatch(label)
    if m:
        value = m.group(1)
        return _WORD_NUMBERS[value] if value in _WORD_NUMBERS else int(value)
    if _SINGLE_SEASON_RE.fullmatch(label):
        return 1
    return None


def generic_episode_number(season_label: str | None, episode_title: str | None) -> int | None:
    """The number in a title that is nothing but one ("Season 1", "Episode 3" -> 3), else None.

    None too when the label isn't a plain season, as the number may then not be the season's own."""
    if not _TRUE_SEASON_RE.fullmatch(normalize(season_label or "")):
        return None
    m = _GENERIC_EPISODE_RE.fullmatch(normalize(episode_title or ""))
    return int(m.group(1) or m.group(2)) if m else None


def _is_season_marker(segment: str, show: str) -> bool:
    segment = segment.strip()
    if season_number_from_label(segment) is not None:
        return True
    # "Stranger Things: Stranger Things 4: ..." style.
    return bool(re.fullmatch(re.escape(show) + r"\s+\d+", segment, re.IGNORECASE))


def parse_title(raw: str) -> ParsedTitle:
    raw = raw.strip()
    episode_number = None
    m = _EPISODE_NUM_RE.search(raw)
    if m:
        episode_number = int(m.group(1))
        raw = raw[: m.start()].strip()

    parts = [p.strip() for p in raw.split(": ")]
    for i in range(1, len(parts) - 1):
        show = ": ".join(parts[:i])
        if _is_season_marker(parts[i], show):
            label = parts[i]
            number = season_number_from_label(label)
            if number is None:  # "Show 4" form
                number = int(label.rsplit(" ", 1)[1])
            return ParsedTitle(
                name=show,
                kind="series",
                season_label=label,
                season_number=number,
                episode_title=": ".join(parts[i + 1:]),
                episode_number=episode_number,
            )

    if len(parts) >= 3:
        # No recognisable season marker, but three segments is almost always a series.
        return ParsedTitle(
            name=parts[0],
            kind="series",
            season_label=parts[1],
            episode_title=": ".join(parts[2:]),
            episode_number=episode_number,
        )
    if episode_number is not None and len(parts) == 2:
        return ParsedTitle(name=parts[0], kind="series", episode_title=parts[1],
                           episode_number=episode_number)
    # Treat "Mission: Impossible" style titles as movies; enrichment can fix it later.
    return ParsedTitle(name=raw, kind="movie")


def fold(text: str) -> str:
    """``text`` without case or accents, for searching: "Élite" and "elite" fold to the same string."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return unicodedata.normalize("NFC", "".join(c for c in decomposed if not unicodedata.combining(c)))


def normalize(name: str) -> str:
    """Key used to match the same title across sources.

    Case, accents and punctuation are ignored ("Amélie" == "Amelie"), but letters from any
    script are kept: dropping non-ASCII would give every Japanese or Korean title the same
    empty key and fold them all into one.
    """
    return re.sub(r"[\W_]+", " ", fold(name)).strip()


def ascii_normalize(name: str) -> str:
    """The ASCII-only key older versions stored (only a-z and 0-9 survive). Used to migrate them."""
    return re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()


def parse_duration(value: str | None) -> int | None:
    """'01:02:03' -> 3723 seconds."""
    if not value:
        return None
    parts = value.strip().split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    seconds = 0
    for n in nums:
        seconds = seconds * 60 + n
    return seconds
