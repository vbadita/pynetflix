"""Import viewing history from files Netflix gives you.

* Viewing Activity CSV  - netflix.com/viewingactivity -> "Download all" (one profile, dates only)
* Personal data export  - Account -> "Download your personal information" (ZIP, all profiles,
                          timestamps, durations, devices)
"""

import csv
import io
import sqlite3
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from pathlib import Path

from . import db
from .parsing import parse_duration, parse_title

_CSV_DATE_FORMATS = ("%m/%d/%y", "%d/%m/%y", "%m/%d/%Y", "%d/%m/%Y", "%Y-%m-%d", "%d.%m.%y", "%d.%m.%Y")


@dataclass
class ImportResult:
    added: int = 0
    merged: int = 0
    skipped: int = 0
    profiles: set[str] = field(default_factory=set)

    def __str__(self) -> str:
        return (f"{self.added} new viewings, {self.merged} merged with existing, "
                f"{self.skipped} skipped, profiles: {', '.join(sorted(self.profiles)) or '-'}")


def _parses(value: str, fmt: str) -> bool:
    try:
        datetime.strptime(value, fmt)
    except ValueError:
        return False
    return True


def detect_date_format(values: list[str]) -> str:
    """Pick the first format that parses every value (US m/d/y wins ties, like Netflix US).

    Values no known format can read (blank cells, stray junk) are ignored so that one bad row
    doesn't hide the format of all the others."""
    values = [v for v in values if any(_parses(v, f) for f in _CSV_DATE_FORMATS)] or values
    for fmt in _CSV_DATE_FORMATS:
        try:
            for v in values:
                datetime.strptime(v, fmt)
            return fmt
        except ValueError:
            continue
    raise ValueError(f"Could not recognise date format in values like {values[:3]!r}; "
                     "pass date_format explicitly (--date-format on the command line)")


def import_viewing_activity_csv(conn: sqlite3.Connection, path: Path | str, profile: str,
                                date_format: str | None = None) -> ImportResult:
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = [r for r in csv.DictReader(f) if r.get("Title")]
    result = ImportResult(profiles={profile})
    if not rows:
        return result
    dates = [(r.get("Date") or "").strip() for r in rows]
    fmt = date_format or detect_date_format(dates)
    profile_id = db.get_or_create_profile(conn, profile)
    with conn:
        for r, raw_date in zip(rows, dates, strict=True):
            try:
                watched_on = datetime.strptime(raw_date, fmt).date().isoformat()
            except ValueError:
                result.skipped += 1  # blank or malformed date: don't abort the whole import
                continue
            parsed = parse_title(r["Title"])
            title_id = db.get_or_create_title(conn, parsed)
            new = db.upsert_viewing(conn, profile_id=profile_id, title_id=title_id, parsed=parsed,
                                    raw_title=r["Title"], watched_on=watched_on, source="csv")
            if new:
                result.added += 1
            else:
                result.merged += 1
    return result


# A column only that file of the data export has. Browsers rename a second download to
# "ViewingActivity (1).csv", so a lone file is recognised by its header, not only its name.
_EXPORT_FILE_COLUMNS = {"ViewingActivity.csv": "Start Time", "Ratings.csv": "Thumbs Value",
                        "MyList.csv": "Utc Title Add Date"}


def export_file_name(path: Path | str) -> str | None:
    """Which data-export file a single CSV is ("ViewingActivity.csv", "Ratings.csv" or
    "MyList.csv"), by its name or, if it was renamed, by its header. None for anything else,
    e.g. a Viewing Activity CSV from netflix.com/viewingactivity."""
    path = Path(path)
    if path.name in _EXPORT_FILE_COLUMNS:
        return path.name
    if path.suffix.lower() != ".csv" or not path.is_file():
        return None
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            header = {h.strip() for h in next(csv.reader(f), [])}
    except (OSError, UnicodeDecodeError, csv.Error):
        return None
    return next((name for name, column in _EXPORT_FILE_COLUMNS.items() if column in header), None)


def _open_export_csv(path: Path, filename: str = "ViewingActivity.csv") -> io.TextIOBase | None:
    """Open ``filename`` from the export: a ZIP, the folder it unzips to, or the file itself."""
    if path.is_dir():
        # Unzipped, the export keeps its layout (CONTENT_INTERACTION/ViewingActivity.csv, ...).
        found = sorted(path.rglob(filename))
        return open(found[0], newline="", encoding="utf-8-sig") if found else None
    if zipfile.is_zipfile(path):
        zf = zipfile.ZipFile(path)
        name = next((n for n in zf.namelist() if n.endswith(filename)), None)
        if not name:
            return None
        return io.TextIOWrapper(zf.open(name), encoding="utf-8-sig", newline="")
    if export_file_name(path) != filename:
        return None
    return open(path, newline="", encoding="utf-8-sig")


# Netflix's "Thumbs Value": 1 = thumbs down, 2 = thumbs up, 3 = two thumbs up ("love this").
THUMBS = {"1": -1, "2": 1, "3": 2}


def import_ratings(conn: sqlite3.Connection, path: Path | str) -> int:
    """Import thumbs ratings from the export's Ratings.csv. Returns how many were stored."""
    f = _open_export_csv(Path(path), "Ratings.csv")
    if f is None:
        return 0
    stored = 0
    with f, conn:
        for r in csv.DictReader(f):
            rating = THUMBS.get((r.get("Thumbs Value") or "").strip())
            name = (r.get("Title Name") or "").strip()
            profile = (r.get("Profile Name") or "").strip()
            if rating is None or not name or not profile:
                continue  # star ratings, or rows with no title or profile to attach them to
            parsed = parse_title(name)
            title_id = db.get_or_create_title(conn, parsed)
            profile_id = db.get_or_create_profile(conn, profile)
            rated_at = (r.get("Event Utc Ts") or "").strip() or None
            conn.execute(
                "INSERT INTO ratings (profile_id, title_id, rating, rated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (profile_id, title_id) DO UPDATE SET rating = excluded.rating, "
                "rated_at = excluded.rated_at WHERE excluded.rated_at >= COALESCE(ratings.rated_at, '')",
                (profile_id, title_id, rating, rated_at),
            )
            stored += 1
    return stored


def import_my_list(conn: sqlite3.Connection, path: Path | str) -> int:
    """Import "My List" from the export's MyList.csv. Returns how many entries were stored.

    The export holds each profile's whole current list, so a profile's list is replaced, not
    merged: titles taken off My List since an earlier import drop out. Profiles missing from
    the file (e.g. one whose list is empty) are left alone."""
    f = _open_export_csv(Path(path), "MyList.csv")
    if f is None:
        return 0
    stored = 0
    cleared: set[int] = set()
    with f, conn:
        for r in csv.DictReader(f):
            name = (r.get("Title Name") or "").strip()
            profile = (r.get("Profile Name") or "").strip()
            if not name or not profile:
                continue
            parsed = parse_title(name)
            title_id = db.get_or_create_title(conn, parsed)
            profile_id = db.get_or_create_profile(conn, profile)
            if profile_id not in cleared:
                conn.execute("DELETE FROM my_list WHERE profile_id = ?", (profile_id,))
                cleared.add(profile_id)
            added_at = (r.get("Utc Title Add Date") or "").strip() or None
            conn.execute(
                "INSERT INTO my_list (profile_id, title_id, added_at) VALUES (?, ?, ?) "
                "ON CONFLICT (profile_id, title_id) DO UPDATE SET added_at = excluded.added_at",
                (profile_id, title_id, added_at),
            )
            stored += 1
    return stored


def import_data_export(conn: sqlite3.Connection, path: Path | str,
                       min_seconds: int = 60, tz: tzinfo | None = None) -> ImportResult:
    """Import the personal-data export (ZIP, the folder it unzips to, or its ViewingActivity.csv).

    Start times in the export are UTC; viewings are dated by the local day they started on
    (``tz``, default: the machine's timezone), like Netflix's own Viewing Activity page."""
    result = ImportResult()
    # Netflix logs one row per playback session; fold sessions of the same episode on the
    # same day into one viewing so it lines up with the CSV and sync sources.
    grouped: dict[tuple, dict] = {}
    f = _open_export_csv(Path(path))
    if f is None:
        raise ValueError("No ViewingActivity.csv found in the export")
    with f:
        for r in csv.DictReader(f):
            if (r.get("Supplemental Video Type") or "").strip():
                result.skipped += 1  # trailers, hooks, teasers
                continue
            seconds = parse_duration(r.get("Duration")) or 0
            try:
                started = datetime.strptime((r.get("Start Time") or "").strip(), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                result.skipped += 1  # blank or malformed timestamp: don't abort the whole import
                continue
            if not (r.get("Profile Name") and r.get("Title")):
                result.skipped += 1
                continue
            key = (r["Profile Name"], r["Title"], db.local_date(started, tz))
            session = {"start": started, "device": r.get("Device Type") or None,
                       "country": (r.get("Country") or "").split(" ")[0] or None}
            g = grouped.get(key)
            if g is None:
                grouped[key] = {**session, "seconds": seconds}
            else:
                g["seconds"] += seconds
                if started < g["start"]:
                    # The export lists newest sessions first; the viewing is timed by its first
                    # session, so take that session's device and country too, not the last one's.
                    g.update(session)

    with conn:
        profile_ids: dict[str, int] = {}
        for (profile, raw_title, watched_on), g in grouped.items():
            if g["seconds"] < min_seconds:
                result.skipped += 1  # autoplay previews and accidental clicks
                continue
            if profile not in profile_ids:
                profile_ids[profile] = db.get_or_create_profile(conn, profile)
                result.profiles.add(profile)
            parsed = parse_title(raw_title)
            title_id = db.get_or_create_title(conn, parsed)
            new = db.upsert_viewing(
                conn, profile_id=profile_ids[profile], title_id=title_id, parsed=parsed,
                raw_title=raw_title, watched_on=watched_on, source="export",
                watched_at=g["start"].isoformat() + "Z", duration_seconds=g["seconds"],
                device=g["device"], country=g["country"],
            )
            if new:
                result.added += 1
            else:
                result.merged += 1
    return result
