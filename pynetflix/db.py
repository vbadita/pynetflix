"""SQLite storage. One file, no server."""

import json
import sqlite3
from collections.abc import Callable
from datetime import date, datetime, timezone, tzinfo
from pathlib import Path

from .parsing import ParsedTitle, ascii_normalize, fold, normalize, parse_title, season_number_from_label

SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    guid        TEXT
);

CREATE TABLE IF NOT EXISTS titles (
    id                  INTEGER PRIMARY KEY,
    name                TEXT NOT NULL,
    normalized_name     TEXT NOT NULL,
    kind                TEXT NOT NULL,           -- movie | series
    netflix_id          INTEGER,
    -- enrichment (TMDB)
    tmdb_id             INTEGER,
    year                INTEGER,
    genres              TEXT,                    -- JSON list
    cast_members        TEXT,                    -- JSON list
    runtime_minutes     INTEGER,
    overview            TEXT,
    poster_url          TEXT,
    total_seasons       INTEGER,
    total_episodes      INTEGER,
    last_air_date       TEXT,
    series_status       TEXT,                    -- e.g. "Returning Series", "Ended"
    enriched_at         TEXT,
    -- Netflix availability tracking
    netflix_status              TEXT NOT NULL DEFAULT 'unknown',  -- available | removed | unknown
    netflix_last_seen_available TEXT,            -- last date we know it was on Netflix
    netflix_removed_detected_at TEXT,            -- first check where it was gone
    netflix_removed_on          TEXT,            -- exact removal date, when a source provides it
    netflix_leaving_on          TEXT,            -- announced "last day to watch"
    availability_checked_at     TEXT,
    availability_country        TEXT,
    UNIQUE (normalized_name, kind)
);

CREATE TABLE IF NOT EXISTS viewings (
    id               INTEGER PRIMARY KEY,
    profile_id       INTEGER NOT NULL REFERENCES profiles(id),
    title_id         INTEGER NOT NULL REFERENCES titles(id),
    watched_on       TEXT NOT NULL,              -- YYYY-MM-DD
    watched_at       TEXT,                       -- full timestamp (UTC) when known
    duration_seconds INTEGER,
    season_label     TEXT,
    season_number    INTEGER,
    episode_title    TEXT,
    episode_number   INTEGER,
    device           TEXT,
    country          TEXT,
    source           TEXT NOT NULL,              -- csv | export | sync
    raw_title        TEXT NOT NULL,
    dedup_key        TEXT NOT NULL,
    UNIQUE (profile_id, dedup_key)
);

CREATE INDEX IF NOT EXISTS viewings_by_date ON viewings (profile_id, watched_on);
CREATE INDEX IF NOT EXISTS viewings_by_title ON viewings (title_id);

CREATE TABLE IF NOT EXISTS ratings (
    profile_id  INTEGER NOT NULL REFERENCES profiles(id),
    title_id    INTEGER NOT NULL REFERENCES titles(id),
    rating      INTEGER NOT NULL,                -- -1 thumbs down, 1 thumbs up, 2 love this
    rated_at    TEXT,
    PRIMARY KEY (profile_id, title_id)
);

-- Netflix "My List" (MyList.csv in the data export).
CREATE TABLE IF NOT EXISTS my_list (
    profile_id  INTEGER NOT NULL REFERENCES profiles(id),
    title_id    INTEGER NOT NULL REFERENCES titles(id),
    added_at    TEXT,
    PRIMARY KEY (profile_id, title_id)
);

-- Titles first guessed wrong ("Show: Episode" parsed as a movie) and later corrected.
CREATE TABLE IF NOT EXISTS title_aliases (
    normalized_name TEXT PRIMARY KEY,
    title_id        INTEGER NOT NULL REFERENCES titles(id)
);

CREATE TABLE IF NOT EXISTS availability_log (
    title_id    INTEGER NOT NULL REFERENCES titles(id),
    checked_on  TEXT NOT NULL,
    country     TEXT NOT NULL,
    available   INTEGER NOT NULL,
    PRIMARY KEY (title_id, checked_on, country)
);

-- Convenience view: one row per title with a single "removed from Netflix" column.
DROP VIEW IF EXISTS titles_view;
CREATE VIEW titles_view AS
SELECT
    t.*,
    COALESCE(t.netflix_removed_on, t.netflix_removed_detected_at) AS removed_from_netflix,
    CASE
        WHEN t.netflix_removed_on IS NOT NULL THEN 'exact'
        WHEN t.netflix_removed_detected_at IS NOT NULL THEN 'between ' ||
             COALESCE(t.netflix_last_seen_available, '?') || ' and ' || t.netflix_removed_detected_at
    END AS removed_precision,
    (SELECT MAX(v.watched_on) FROM viewings v WHERE v.title_id = t.id) AS last_watched_on,
    (SELECT COUNT(*) FROM viewings v WHERE v.title_id = t.id) AS view_count
FROM titles t;
"""


def connect(path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # For searches: SQLite's LIKE only ignores case for a-z, and never ignores accents.
    conn.create_function("fold", 1, lambda text: fold(text or ""), deterministic=True)
    conn.create_function("fold_list", 1, _fold_list, deterministic=True)
    conn.executescript(SCHEMA)
    if conn.execute("PRAGMA user_version").fetchone()[0] < 1:
        with conn:
            _migrate_to_local_dates(conn)
            conn.execute("PRAGMA user_version = 1")
    if conn.execute("PRAGMA user_version").fetchone()[0] < 2:
        with conn:
            _migrate_to_unicode_keys(conn)
            conn.execute("PRAGMA user_version = 2")
    if conn.execute("PRAGMA user_version").fetchone()[0] < 3:
        with conn:
            # Older versions turned an unknown duration into 0 whenever a viewing was merged
            # (a CSV re-import, a daily sync), so exports showed "0 seconds" for those rows.
            conn.execute("UPDATE viewings SET duration_seconds = NULL WHERE duration_seconds = 0")
            conn.execute("PRAGMA user_version = 3")
    if conn.execute("PRAGMA user_version").fetchone()[0] < 4:
        with conn:
            _migrate_season_labels(conn)
            conn.execute("PRAGMA user_version = 4")
    return conn


def _fold_list(value: str | None) -> str:
    """Searchable text of a JSON list column. The raw JSON won't do: it spells "é" as "\\u00e9"."""
    return fold("\n".join(json.loads(value or "[]")))


def local_date(utc: datetime, tz: tzinfo | None = None) -> str:
    """Calendar day a UTC timestamp falls on in local time (tz=None: the machine's timezone).

    Netflix's Viewing Activity page and CSV list days in your local time, while the data export
    and sync give UTC timestamps. Using the UTC day would put a 00:30 episode in Bucharest
    (22:30 UTC) on the previous day, so it would no longer merge with the CSV's row for it.
    """
    if utc.tzinfo is None:
        utc = utc.replace(tzinfo=timezone.utc)
    return utc.astimezone(tz).date().isoformat()


def _migrate_to_local_dates(conn: sqlite3.Connection) -> None:
    """Older versions stored the UTC day for export/sync viewings; move them to the local day."""
    moving = []
    for v in conn.execute("SELECT * FROM viewings WHERE source IN ('export', 'sync') "
                          "AND watched_at IS NOT NULL").fetchall():
        day = local_date(datetime.fromisoformat(v["watched_at"].rstrip("Z")))
        if day != v["watched_on"]:
            moving.append((v, day))
    # Free the old keys first, so a viewing can move onto a day another one is leaving.
    for v, _ in moving:
        conn.execute("UPDATE viewings SET dedup_key = ? WHERE id = ?", (f"migrating|{v['id']}", v["id"]))
    for v, day in moving:
        key = v["dedup_key"][: -len(v["watched_on"])] + day
        clash = conn.execute("SELECT id FROM viewings WHERE profile_id = ? AND dedup_key = ?",
                             (v["profile_id"], key)).fetchone()
        if clash is None:
            conn.execute("UPDATE viewings SET watched_on = ?, dedup_key = ? WHERE id = ?",
                         (day, key, v["id"]))
            continue
        # Same episode on the same local day (e.g. already imported from the CSV): merge.
        _merge_viewing(conn, v, clash["id"])


def _merge_viewing(conn: sqlite3.Connection, v: sqlite3.Row, into_id: int) -> None:
    """Fold viewing `v` into the viewing `into_id` (the same watch) and delete it."""
    conn.execute(
        """UPDATE viewings SET
               watched_at = COALESCE(MIN(watched_at, ?), watched_at, ?),
               duration_seconds = COALESCE(MAX(duration_seconds, ?), duration_seconds, ?),
               episode_number = COALESCE(episode_number, ?),
               device = COALESCE(device, ?), country = COALESCE(country, ?)
           WHERE id = ?""",
        (v["watched_at"], v["watched_at"], v["duration_seconds"], v["duration_seconds"], v["episode_number"],
         v["device"], v["country"], into_id))
    conn.execute("DELETE FROM viewings WHERE id = ?", (v["id"],))


def _migrate_to_unicode_keys(conn: sqlite3.Connection) -> None:
    """Older versions kept only a-z/0-9 in match keys; recompute them with normalize().

    Without this, a title stored as "am lie" would no longer match "Amélie" on the next import
    and every viewing with an accented episode title would be imported a second time.
    """
    titles = conn.execute("SELECT id, name, kind, normalized_name FROM titles").fetchall()
    for t in titles:
        key = normalize(t["name"])
        if key == t["normalized_name"]:
            continue
        # "Amélie" and "Amelie" may already be two rows; leave the second on its old key.
        if conn.execute("SELECT 1 FROM titles WHERE normalized_name = ? AND kind = ?",
                        (key, t["kind"])).fetchone() is None:
            conn.execute("UPDATE titles SET normalized_name = ? WHERE id = ?", (key, t["id"]))

    # Names written entirely in another script ("鬼滅の刃", "오징어 게임") all had the key "",
    # so every one of them was stored as a single title. Give each viewing its own title back,
    # from the exact title text the CSV or data export gave it.
    for t in titles:
        if t["normalized_name"]:
            continue
        for v in conn.execute("SELECT * FROM viewings WHERE title_id = ? AND source IN ('csv', 'export')",
                              (t["id"],)).fetchall():
            parsed = parse_title(v["raw_title"])
            title_id = get_or_create_title(conn, parsed)
            if title_id == t["id"]:
                continue
            key = dedup_key(title_id, parsed, v["watched_on"])
            clash = conn.execute("SELECT id FROM viewings WHERE profile_id = ? AND dedup_key = ?",
                                 (v["profile_id"], key)).fetchone()
            if clash is None:
                conn.execute("UPDATE viewings SET title_id = ?, dedup_key = ? WHERE id = ?",
                             (title_id, key, v["id"]))
            else:
                _merge_viewing(conn, v, clash["id"])

    # An alias is the old key of a "Show: Episode" movie merged into the series "Show".
    for a in conn.execute("SELECT a.normalized_name, a.title_id, t.name FROM title_aliases a "
                          "JOIN titles t ON t.id = a.title_id").fetchall():
        for (episode,) in conn.execute("SELECT DISTINCT episode_title FROM viewings "
                                       "WHERE title_id = ? AND episode_title IS NOT NULL", (a["title_id"],)):
            full = f"{a['name']}: {episode}"
            if ascii_normalize(full) == a["normalized_name"]:
                conn.execute("INSERT OR IGNORE INTO title_aliases (normalized_name, title_id) VALUES (?, ?)",
                             (normalize(full), a["title_id"]))

    moving = []
    for v in conn.execute("SELECT * FROM viewings").fetchall():
        parsed = ParsedTitle(name="", kind="", season_label=v["season_label"],
                             season_number=v["season_number"], episode_title=v["episode_title"])
        if v["dedup_key"] != dedup_key(v["title_id"], parsed, v["watched_on"], norm=ascii_normalize):
            continue  # not a key this function knows how to rebuild
        key = dedup_key(v["title_id"], parsed, v["watched_on"])
        if key != v["dedup_key"]:
            moving.append((v, key))
    for v, _ in moving:
        conn.execute("UPDATE viewings SET dedup_key = ? WHERE id = ?", (f"migrating|{v['id']}", v["id"]))
    for v, key in moving:
        clash = conn.execute("SELECT id FROM viewings WHERE profile_id = ? AND dedup_key = ?",
                             (v["profile_id"], key)).fetchone()
        if clash is None:
            conn.execute("UPDATE viewings SET dedup_key = ? WHERE id = ?", (key, v["id"]))
        else:
            _merge_viewing(conn, v, clash["id"])


def _migrate_season_labels(conn: sqlite3.Connection) -> None:
    """Older versions didn't know season labels like "Stagione 1" or "Parte 2".

    Those viewings have no season number, and "Star Trek: Discovery: Stagione 1: ..." was filed
    under "Star Trek". Parse them again, or the next import would add each of them a second time.
    """
    left: set[int] = set()
    for v in conn.execute("SELECT * FROM viewings WHERE season_label IS NOT NULL "
                          "AND season_number IS NULL").fetchall():
        number = season_number_from_label(v["season_label"])
        if number is not None:
            title_id = v["title_id"]
            parsed = ParsedTitle(name="", kind="series", season_label=v["season_label"],
                                 season_number=number, episode_title=v["episode_title"])
        elif v["source"] in ("csv", "export"):  # sync gets the show's name from Netflix itself
            parsed = parse_title(v["raw_title"])
            if parsed.season_number is None:
                continue
            title_id = get_or_create_title(conn, parsed)
            left.add(v["title_id"])
        else:
            continue
        key = dedup_key(title_id, parsed, v["watched_on"])
        clash = conn.execute("SELECT id FROM viewings WHERE profile_id = ? AND dedup_key = ? AND id != ?",
                             (v["profile_id"], key, v["id"])).fetchone()
        if clash:
            _merge_viewing(conn, v, clash["id"])
        else:
            conn.execute("UPDATE viewings SET title_id = ?, season_label = ?, season_number = ?, "
                         "episode_title = ?, dedup_key = ? WHERE id = ?",
                         (title_id, parsed.season_label, parsed.season_number, parsed.episode_title,
                          key, v["id"]))
    # Drop a made-up show ("Star Trek") once nothing refers to it any more.
    for title_id in left:
        if not any(conn.execute(f"SELECT 1 FROM {table} WHERE title_id = ? LIMIT 1", (title_id,)).fetchone()
                   for table in ("viewings", "ratings", "my_list", "title_aliases")):
            conn.execute("DELETE FROM availability_log WHERE title_id = ?", (title_id,))
            conn.execute("DELETE FROM titles WHERE id = ?", (title_id,))


def get_or_create_profile(conn: sqlite3.Connection, name: str, guid: str | None = None) -> int:
    row = conn.execute("SELECT id, guid FROM profiles WHERE name = ?", (name,)).fetchone()
    if row:
        if guid and not row["guid"]:
            conn.execute("UPDATE profiles SET guid = ? WHERE id = ?", (guid, row["id"]))
        return row["id"]
    return conn.execute("INSERT INTO profiles (name, guid) VALUES (?, ?)", (name, guid)).lastrowid


def get_or_create_title(conn: sqlite3.Connection, parsed: ParsedTitle,
                        netflix_id: int | None = None) -> int:
    key = normalize(parsed.name)
    if parsed.kind == "movie":
        alias = conn.execute("SELECT title_id FROM title_aliases WHERE normalized_name = ?",
                             (key,)).fetchone()
        if alias:
            show, _, episode = parsed.name.partition(": ")
            parsed.name, parsed.kind, parsed.episode_title = show, "series", episode
            return alias["title_id"]
    row = conn.execute(
        "SELECT id, netflix_id FROM titles WHERE normalized_name = ? AND kind = ?",
        (key, parsed.kind),
    ).fetchone()
    if row:
        if netflix_id and not row["netflix_id"]:
            conn.execute("UPDATE titles SET netflix_id = ? WHERE id = ?", (netflix_id, row["id"]))
        return row["id"]
    return conn.execute(
        "INSERT INTO titles (name, normalized_name, kind, netflix_id) VALUES (?, ?, ?, ?)",
        (parsed.name, key, parsed.kind, netflix_id),
    ).lastrowid


def find_title(conn: sqlite3.Connection, name: str, kind: str) -> int | None:
    """Id of the stored title with this name (matched like imports do), or None."""
    row = conn.execute("SELECT id FROM titles WHERE normalized_name = ? AND kind = ?",
                       (normalize(name), kind)).fetchone()
    return row["id"] if row else None


def title_for_bare_name(conn: sqlite3.Connection, name: str) -> int:
    """Title for a name that comes without season or episode, as in Ratings.csv and MyList.csv.

    Those files call a series just "Dark", which parse_title can only read as a movie. When your
    history has a series with that name (and you never watched a movie called the same), use the
    series. A movie row an earlier import made up for it is folded into the series.
    """
    series_id = find_title(conn, name, "series")
    if series_id is None:
        return get_or_create_title(conn, parse_title(name))
    movie_id = find_title(conn, name, "movie")
    if movie_id is None:
        return series_id
    if conn.execute("SELECT 1 FROM viewings WHERE title_id = ?", (movie_id,)).fetchone():
        return movie_id  # both were watched: nothing tells which one is meant
    _move_ratings_and_my_list(conn, movie_id, series_id)
    conn.execute("DELETE FROM availability_log WHERE title_id = ?", (movie_id,))
    conn.execute("DELETE FROM titles WHERE id = ?", (movie_id,))
    return series_id


def _move_ratings_and_my_list(conn: sqlite3.Connection, from_id: int, to_id: int) -> None:
    """Re-attach ratings and My List entries to another title; entries it already has win."""
    for table in ("ratings", "my_list"):
        conn.execute(f"UPDATE OR IGNORE {table} SET title_id = ? WHERE title_id = ?", (to_id, from_id))
        conn.execute(f"DELETE FROM {table} WHERE title_id = ?", (from_id,))


def merge_movie_into_series(conn: sqlite3.Connection, title_id: int) -> int | None:
    """Turn a wrongly parsed "Show: Episode" movie into an episode of the series "Show"."""
    row = conn.execute("SELECT name, normalized_name FROM titles WHERE id = ?", (title_id,)).fetchone()
    show, sep, episode = row["name"].partition(": ")
    if not sep:
        return None
    series = ParsedTitle(name=show, kind="series", episode_title=episode)
    series_id = get_or_create_title(conn, series)
    for v in conn.execute("SELECT * FROM viewings WHERE title_id = ?", (title_id,)).fetchall():
        key = dedup_key(series_id, series, v["watched_on"])
        clash = conn.execute("SELECT id FROM viewings WHERE profile_id = ? AND dedup_key = ?",
                             (v["profile_id"], key)).fetchone()
        if clash:
            # The same watch is already on the series (e.g. from sync): keep the richer details
            # (start time, duration, device) this copy may carry instead of just dropping it.
            _merge_viewing(conn, v, clash["id"])
        else:
            conn.execute("UPDATE viewings SET title_id = ?, episode_title = ?, dedup_key = ? WHERE id = ?",
                         (series_id, episode, key, v["id"]))
    conn.execute("DELETE FROM availability_log WHERE title_id = ?", (title_id,))
    _move_ratings_and_my_list(conn, title_id, series_id)
    conn.execute("UPDATE title_aliases SET title_id = ? WHERE title_id = ?", (series_id, title_id))
    conn.execute("DELETE FROM titles WHERE id = ?", (title_id,))
    conn.execute("INSERT OR REPLACE INTO title_aliases (normalized_name, title_id) VALUES (?, ?)",
                 (row["normalized_name"], series_id))
    return series_id


def dedup_key(title_id: int, parsed: ParsedTitle, watched_on: str,
              norm: Callable[[str], str] | None = None) -> str:
    norm = norm or normalize
    episode = norm(parsed.episode_title or "")
    season = parsed.season_number if parsed.season_number is not None else norm(parsed.season_label or "")
    return f"{title_id}|{season}|{episode}|{watched_on}"


def upsert_viewing(conn: sqlite3.Connection, *, profile_id: int, title_id: int,
                   parsed: ParsedTitle, raw_title: str, watched_on: str, source: str,
                   watched_at: str | None = None, duration_seconds: int | None = None,
                   device: str | None = None, country: str | None = None) -> bool:
    """Insert a viewing, or merge richer details into an existing one. Returns True if new."""
    key = dedup_key(title_id, parsed, watched_on)
    existed = conn.execute(
        "SELECT 1 FROM viewings WHERE profile_id = ? AND dedup_key = ?", (profile_id, key)
    ).fetchone()
    conn.execute(
        """
        INSERT INTO viewings (profile_id, title_id, watched_on, watched_at, duration_seconds,
                              season_label, season_number, episode_title, episode_number,
                              device, country, source, raw_title, dedup_key)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (profile_id, dedup_key) DO UPDATE SET
            watched_at       = COALESCE(MIN(viewings.watched_at, excluded.watched_at),
                                        viewings.watched_at, excluded.watched_at),
            -- MAX() is NULL if either side is: keep "unknown" as NULL, not 0 seconds.
            duration_seconds = COALESCE(MAX(viewings.duration_seconds, excluded.duration_seconds),
                                        viewings.duration_seconds, excluded.duration_seconds),
            episode_number   = COALESCE(viewings.episode_number, excluded.episode_number),
            device           = COALESCE(viewings.device, excluded.device),
            country          = COALESCE(viewings.country, excluded.country)
        """,
        (profile_id, title_id, watched_on, watched_at, duration_seconds,
         parsed.season_label, parsed.season_number, parsed.episode_title, parsed.episode_number,
         device, country, source, raw_title, key),
    )
    return existed is None


def row_to_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    for field in ("genres", "cast_members"):
        if d.get(field):
            d[field] = json.loads(d[field])
    return d


def today() -> str:
    return date.today().isoformat()
