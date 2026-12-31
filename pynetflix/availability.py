"""Track when titles you watched leave Netflix.

Nobody publishes a free, reliable "removed on" date, so we derive one:

* Every time you watched a title on Netflix proves it was available that day.
* Each availability check (TMDB / JustWatch data for your country) adds a dated observation.
* The first check that finds a title gone sets ``netflix_removed_detected_at``. The title was
  removed somewhere between ``netflix_last_seen_available`` and that date. Run checks
  regularly (e.g. a daily cron) and the window shrinks to a day.
* If a source gives an exact date (Netflix's own "Last day to watch" notice, captured
  during sync), it is stored in ``netflix_leaving_on`` and becomes ``netflix_removed_on`` once
  that date has passed and the title is gone.
"""

import sqlite3
from dataclasses import dataclass

import requests

from . import db
from .tmdb import TMDB, on_netflix


def _last_watched(conn: sqlite3.Connection, title_id: int) -> str | None:
    return conn.execute("SELECT MAX(watched_on) FROM viewings WHERE title_id = ?", (title_id,)).fetchone()[0]


def record_availability(conn: sqlite3.Connection, title_id: int, country: str, available: bool,
                        checked_on: str | None = None) -> None:
    checked_on = checked_on or db.today()
    conn.execute(
        "INSERT OR REPLACE INTO availability_log (title_id, checked_on, country, available) VALUES (?, ?, ?, ?)",
        (title_id, checked_on, country, int(available)),
    )
    row = conn.execute("SELECT * FROM titles WHERE id = ?", (title_id,)).fetchone()
    last_seen = max(filter(None, [row["netflix_last_seen_available"], _last_watched(conn, title_id)]),
                    default=None)

    if available:
        conn.execute(
            """UPDATE titles SET netflix_status = 'available', netflix_last_seen_available = ?,
                   netflix_removed_detected_at = NULL, netflix_removed_on = NULL,
                   availability_checked_at = ?, availability_country = ?
               WHERE id = ?""",
            (max(filter(None, [last_seen, checked_on])), checked_on, country, title_id),
        )
        return

    removed_on = row["netflix_removed_on"]
    detected = row["netflix_removed_detected_at"] if row["netflix_status"] == "removed" else None
    # Watched again after the recorded removal: it came back and left once more between checks,
    # so the old dates are about a previous departure.
    if last_seen and removed_on and removed_on < last_seen:
        removed_on = None
    if last_seen and detected and detected < last_seen:
        detected = None
    leaving = row["netflix_leaving_on"]
    if not removed_on and leaving and leaving <= checked_on and (not last_seen or leaving >= last_seen):
        removed_on = leaving
    conn.execute(
        """UPDATE titles SET netflix_status = 'removed', netflix_last_seen_available = ?,
               netflix_removed_detected_at = ?, netflix_removed_on = ?,
               availability_checked_at = ?, availability_country = ?
           WHERE id = ?""",
        (last_seen, detected or checked_on, removed_on, checked_on, country, title_id),
    )


def record_leaving_notice(conn: sqlite3.Connection, title_id: int, leaving_on: str | None) -> None:
    """Store an announced last day to watch, or clear it (None) when the notice is withdrawn."""
    conn.execute("UPDATE titles SET netflix_leaving_on = ? WHERE id = ?", (leaving_on, title_id))


@dataclass
class AvailabilityResult:
    checked: int = 0
    still_available: int = 0
    newly_removed: int = 0
    back_on_netflix: int = 0
    failed: int = 0  # TMDB lookups that errored; those titles keep their previous status


def resolve_country(conn: sqlite3.Connection, configured: str | None, default: str = "US") -> str:
    """Country to check availability in: NETFLIX_COUNTRY if set, otherwise the country your
    viewings were recorded in (the most common one in the data export), otherwise ``default``."""
    if configured:
        return configured.upper()
    row = conn.execute(
        "SELECT country FROM viewings WHERE country IS NOT NULL AND country != '' "
        "GROUP BY country ORDER BY COUNT(*) DESC, MAX(watched_on) DESC LIMIT 1").fetchone()
    return row["country"].upper() if row else default


def _update_season_counts(conn: sqlite3.Connection, title_id: int, details: dict) -> None:
    """Store a series' current season/episode counts; a field TMDB leaves out keeps its old value."""
    conn.execute(
        """UPDATE titles SET total_seasons = COALESCE(?, total_seasons),
               total_episodes = COALESCE(?, total_episodes),
               last_air_date = COALESCE(?, last_air_date), series_status = COALESCE(?, series_status)
           WHERE id = ?""",
        (details.get("number_of_seasons"), details.get("number_of_episodes"),
         details.get("last_air_date"), details.get("status"), title_id))


def check_availability(conn: sqlite3.Connection, tmdb: TMDB, country: str,
                       only_status: str | None = None) -> AvailabilityResult:
    """Re-check every enriched title against TMDB's Netflix listing for ``country``.

    Season and episode counts of series are refreshed along the way, so ``abandoned`` notices a
    season that came out after the show was enriched."""
    result = AvailabilityResult()
    query = "SELECT id, kind, tmdb_id, netflix_status FROM titles WHERE tmdb_id IS NOT NULL"
    params: tuple = ()
    if only_status:
        query += " AND netflix_status = ?"
        params = (only_status,)
    for row in conn.execute(query, params).fetchall():
        try:
            if row["kind"] == "series":
                # One request either way: the details carry the providers and the season counts.
                details = tmdb.details(row["tmdb_id"], "series")
                providers = details.get("watch/providers", {}).get("results", {})
            else:
                details = None
                providers = tmdb.watch_providers(row["tmdb_id"], row["kind"])
        except requests.RequestException:
            # One bad lookup (a TMDB id that was deleted, a timeout, a 5xx) shouldn't abort the
            # daily run for every other title. Leave this one as it was and retry next time.
            result.failed += 1
            continue
        available = on_netflix(providers, country)
        with conn:
            record_availability(conn, row["id"], country, available)
            if details:
                _update_season_counts(conn, row["id"], details)
        result.checked += 1
        if available:
            result.still_available += 1
            if row["netflix_status"] == "removed":
                result.back_on_netflix += 1
        elif row["netflix_status"] != "removed":
            result.newly_removed += 1
    return result


def removed_titles(conn: sqlite3.Connection, profile: str | None = None) -> list[dict]:
    """Titles you watched that are no longer on Netflix, newest removal first.

    Titles known only from Ratings.csv or MyList.csv were never watched, so they are left out;
    ``stats.my_list(removed_only=True)`` lists the My List ones."""
    watched = "SELECT v.title_id FROM viewings v JOIN profiles p ON p.id = v.profile_id"
    params: tuple = ()
    if profile:
        watched += " WHERE p.name = ?"
        params = (profile,)
    query = f"SELECT * FROM titles_view WHERE netflix_status = 'removed' AND id IN ({watched})"
    query += " ORDER BY removed_from_netflix DESC"
    return [db.row_to_dict(r) for r in conn.execute(query, params)]


def leaving_soon(conn: sqlite3.Connection, today: str | None = None) -> list[dict]:
    """Titles with an announced last day that is today or later (in local time, like every
    other date we store; SQLite's date('now') is UTC and would drop a title on its last evening)."""
    return [db.row_to_dict(r) for r in conn.execute(
        "SELECT * FROM titles_view WHERE netflix_leaving_on >= ? "
        "AND netflix_status != 'removed' ORDER BY netflix_leaving_on", (today or db.today(),))]


def watch(conn: sqlite3.Connection, tmdb: TMDB, country: str) -> dict:
    """Run an availability check and report what changed: titles that newly left Netflix,
    titles that came back, and titles with an announced last day."""
    def statuses() -> dict[int, str]:
        return {r["id"]: r["netflix_status"] for r in conn.execute("SELECT id, netflix_status FROM titles")}

    before = statuses()
    result = check_availability(conn, tmdb, country)
    after = statuses()
    left = [i for i, s in after.items() if s == "removed" and before.get(i) != "removed"]
    back = [i for i, s in after.items() if s == "available" and before.get(i) == "removed"]

    def titles(ids: list[int]) -> list[dict]:
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        return [db.row_to_dict(r) for r in conn.execute(
            f"SELECT * FROM titles_view WHERE id IN ({marks}) ORDER BY name", ids)]

    return {"checked": result.checked, "failed": result.failed, "newly_left": titles(left),
            "back_on_netflix": titles(back), "leaving_soon": leaving_soon(conn)}
