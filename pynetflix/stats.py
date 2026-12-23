"""Queries and insights over the local database."""

import calendar
import json
import sqlite3
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone, tzinfo

from . import db
from .parsing import fold


def profiles(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute(
        """SELECT p.id, p.name, COUNT(v.id) AS viewings, MIN(v.watched_on) AS first_watched,
                  MAX(v.watched_on) AS last_watched
           FROM profiles p LEFT JOIN viewings v ON v.profile_id = p.id
           GROUP BY p.id ORDER BY p.name""")]


class UnknownProfile(ValueError):
    """A profile name that isn't in the database (the message lists the ones that are)."""


def resolve_profile(conn: sqlite3.Connection, name: str | None) -> str | None:
    """The stored spelling of a profile name typed by a person or an assistant ("valentin" ->
    "Valentin"), matched like ``sync --profile``: ignoring case, an exact match first.

    The queries below compare names exactly, so a typo would look like "nothing watched".
    Raises UnknownProfile instead. None or "" (no profile filter) gives None.
    """
    if not name:
        return None
    names = [r[0] for r in conn.execute("SELECT name FROM profiles ORDER BY name")]
    if name in names:
        return name
    matches = [n for n in names if n.casefold() == name.casefold()]
    if len(matches) == 1:
        return matches[0]
    raise UnknownProfile(f"No profile named {name!r}. Profiles: {', '.join(names) or 'none imported yet'}")


def status(conn: sqlite3.Connection) -> dict:
    """Overview of what's in the database and what still needs doing."""
    one = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731
    return {
        "profiles": one("SELECT COUNT(*) FROM profiles"),
        "viewings": one("SELECT COUNT(*) FROM viewings"),
        "first_watched": one("SELECT MIN(watched_on) FROM viewings"),
        "last_watched": one("SELECT MAX(watched_on) FROM viewings"),
        "titles": one("SELECT COUNT(*) FROM titles"),
        "not_enriched": one("SELECT COUNT(*) FROM titles WHERE enriched_at IS NULL"),
        "not_found_on_tmdb": one("SELECT COUNT(*) FROM titles WHERE enriched_at IS NOT NULL AND tmdb_id IS NULL"),
        "on_netflix": one("SELECT COUNT(*) FROM titles WHERE netflix_status = 'available'"),
        "removed_from_netflix": one("SELECT COUNT(*) FROM titles WHERE netflix_status = 'removed'"),
        "last_availability_check": one("SELECT MAX(availability_checked_at) FROM titles"),
        "ratings": one("SELECT COUNT(*) FROM ratings"),
        "sources": {r[0]: r[1] for r in conn.execute("SELECT source, COUNT(*) FROM viewings GROUP BY source")},
    }


def iso_day(value: "str | date | None", name: str = "date") -> str | None:
    """``value`` as a YYYY-MM-DD string, so it compares correctly with the stored watched_on.

    Dates are stored as text and compared as text: an unpadded "2024-3-1" or a bare "2024-03"
    would silently match the wrong days, so anything that isn't a real calendar day is rejected.
    Raises ValueError with a readable message.
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return value.isoformat()
    try:
        return date.fromisoformat(str(value).strip()).isoformat()
    except ValueError:
        raise ValueError(f"{name} must be a date like 2025-01-31, not {value!r}") from None


def _history_filter(profile, since, until, kind, search) -> tuple[str, list]:
    since, until = iso_day(since, "since"), iso_day(until, "until")
    where, params = [], []
    if profile:
        where.append("p.name = ?"); params.append(profile)
    if since:
        where.append("v.watched_on >= ?"); params.append(since)
    if until:
        where.append("v.watched_on <= ?"); params.append(until)
    if kind:
        where.append("t.kind = ?"); params.append(kind)
    if search:
        where.append("(instr(fold(t.name), ?) OR instr(fold(v.episode_title), ?))")
        params += [fold(search)] * 2
    return ("WHERE " + " AND ".join(where) if where else ""), params


def history_count(conn: sqlite3.Connection, profile: str | None = None, since: str | date | None = None,
                  until: str | date | None = None, kind: str | None = None, search: str | None = None) -> int:
    """Total number of viewings matching the same filters as history(), ignoring limit/offset."""
    where, params = _history_filter(profile, since, until, kind, search)
    return conn.execute(
        "SELECT COUNT(*) FROM viewings v JOIN profiles p ON p.id = v.profile_id "
        f"JOIN titles t ON t.id = v.title_id {where}", params).fetchone()[0]


def history(conn: sqlite3.Connection, profile: str | None = None, since: str | date | None = None,
            until: str | date | None = None, kind: str | None = None, search: str | None = None,
            limit: int = 100, offset: int = 0) -> list[dict]:
    where, params = _history_filter(profile, since, until, kind, search)
    sql = f"""
        SELECT v.id, p.name AS profile, v.watched_on, v.watched_at, v.duration_seconds,
               t.id AS title_id, t.name AS title, t.kind, v.season_number, v.season_label,
               v.episode_title, v.episode_number, v.device, t.genres, t.year,
               t.netflix_status, COALESCE(t.netflix_removed_on, t.netflix_removed_detected_at)
                   AS removed_from_netflix, t.netflix_leaving_on, r.rating
        FROM viewings v JOIN profiles p ON p.id = v.profile_id JOIN titles t ON t.id = v.title_id
        LEFT JOIN ratings r ON r.profile_id = v.profile_id AND r.title_id = v.title_id
        {where}
        ORDER BY v.watched_on DESC, v.watched_at DESC, v.id DESC
        LIMIT ? OFFSET ?"""
    return [db.row_to_dict(r) for r in conn.execute(sql, params + [limit, offset])]


def ratings(conn: sqlite3.Connection, profile: str | None = None, rating: int | None = None) -> list[dict]:
    where, params = [], []
    if profile:
        where.append("p.name = ?"); params.append(profile)
    if rating is not None:
        where.append("r.rating = ?"); params.append(rating)
    sql = f"""SELECT p.name AS profile, t.id AS title_id, t.name AS title, t.kind, r.rating, r.rated_at,
                     t.netflix_status
              FROM ratings r JOIN profiles p ON p.id = r.profile_id JOIN titles t ON t.id = r.title_id
              {"WHERE " + " AND ".join(where) if where else ""}
              ORDER BY r.rated_at DESC"""
    return [dict(r) for r in conn.execute(sql, params)]


def my_list(conn: sqlite3.Connection, profile: str | None = None, removed_only: bool = False) -> list[dict]:
    """Titles on your Netflix "My List", flagged with whether they are still on Netflix."""
    where, params = [], []
    if profile:
        where.append("p.name = ?"); params.append(profile)
    if removed_only:
        where.append("t.netflix_status = 'removed'")
    sql = f"""SELECT p.name AS profile, t.id AS title_id, t.name AS title, t.kind, m.added_at,
                     t.netflix_status, t.removed_from_netflix, t.netflix_leaving_on
              FROM my_list m JOIN profiles p ON p.id = m.profile_id
              JOIN titles_view t ON t.id = m.title_id
              {"WHERE " + " AND ".join(where) if where else ""}
              ORDER BY t.netflix_status = 'removed' DESC, m.added_at DESC"""
    return [dict(r) for r in conn.execute(sql, params)]


def title(conn: sqlite3.Connection, title_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM titles_view WHERE id = ?", (title_id,)).fetchone()
    if not row:
        return None
    d = db.row_to_dict(row)
    d["availability_log"] = [dict(r) for r in conn.execute(
        "SELECT checked_on, country, available FROM availability_log WHERE title_id = ? ORDER BY checked_on",
        (title_id,))]
    return d


def _titles_filter(status, kind) -> tuple[str, list]:
    where, params = [], []
    if status:
        where.append("netflix_status = ?"); params.append(status)
    if kind:
        where.append("kind = ?"); params.append(kind)
    return ("WHERE " + " AND ".join(where) if where else ""), params


def titles_count(conn: sqlite3.Connection, status: str | None = None, kind: str | None = None) -> int:
    """Total number of titles matching the same filters as titles(), ignoring limit/offset."""
    where, params = _titles_filter(status, kind)
    return conn.execute(f"SELECT COUNT(*) FROM titles_view {where}", params).fetchone()[0]


def titles(conn: sqlite3.Connection, status: str | None = None, kind: str | None = None,
           limit: int = 200, offset: int = 0) -> list[dict]:
    where, params = _titles_filter(status, kind)
    sql = (f"SELECT * FROM titles_view {where} "
           "ORDER BY last_watched_on DESC LIMIT ? OFFSET ?")
    return [db.row_to_dict(r) for r in conn.execute(sql, params + [limit, offset])]


def search(conn: sqlite3.Connection, query: str, limit: int = 50) -> list[dict]:
    """Titles whose name, cast or genres contain every word of the query, ignoring case and accents."""
    words = query.split()
    if not words:
        return []
    where, params = [], []
    for w in words:
        where.append("(instr(fold(name), ?) OR instr(fold_list(cast_members), ?) "
                     "OR instr(fold_list(genres), ?))")
        params += [fold(w)] * 3
    sql = (f"SELECT * FROM titles_view WHERE {' AND '.join(where)} "
           "ORDER BY last_watched_on DESC LIMIT ?")
    return [db.row_to_dict(r) for r in conn.execute(sql, params + [limit])]


def _estimated_seconds(row: sqlite3.Row) -> int:
    """Real duration when we have it, otherwise the TMDB runtime, otherwise a guess."""
    if row["duration_seconds"]:
        return row["duration_seconds"]
    if row["runtime_minutes"]:
        return row["runtime_minutes"] * 60
    return 45 * 60 if row["kind"] == "series" else 100 * 60


def _local_hour(watched_at: str, tz: tzinfo | None = None) -> int:
    """Hour of day a viewing started, in local time.

    watched_at is stored in UTC ("...Z"). Without converting it, a 23:30 episode in
    Bucharest (21:30 UTC) would not count towards the night-owl share.
    tz=None uses the machine's local timezone.
    """
    ts = datetime.fromisoformat(watched_at.rstrip("Z"))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(tz).hour


def wrapped(conn: sqlite3.Connection, profile: str | None = None, year: int | None = None,
            month: int | None = None) -> dict:
    """Spotify-Wrapped style recap for a year (or a single month).

    Raises ValueError for a year outside 1-9999 or a month outside 1-12.
    """
    if year is None:
        year = date.today().year
    if not 1 <= year <= 9999:
        raise ValueError(f"year must be between 1 and 9999, not {year}")
    if month is not None and not 1 <= month <= 12:
        raise ValueError(f"month must be between 1 and 12, not {month}")
    start = date(year, month or 1, 1)
    # Last day of the period, without stepping into the next year (date(10000, 1, 1) doesn't exist).
    end = date(year, month, calendar.monthrange(year, month)[1]) if month else date(year, 12, 31)
    params: list = [start.isoformat(), end.isoformat()]
    profile_sql = ""
    if profile:
        profile_sql = " AND p.name = ?"
        params.append(profile)
    rows = conn.execute(
        f"""SELECT v.*, t.name AS title, t.kind, t.genres, t.runtime_minutes, t.netflix_status
            FROM viewings v JOIN titles t ON t.id = v.title_id JOIN profiles p ON p.id = v.profile_id
            WHERE v.watched_on BETWEEN ? AND ?{profile_sql}""", params).fetchall()

    # Keyed by title id, not name: a movie and a series can share a name ("Death Note").
    seconds_by_title: Counter = Counter()
    info_by_title: dict[int, tuple[str, str]] = {}
    genres: Counter = Counter()
    days: Counter = Counter()
    weekdays: Counter = Counter()
    hours: Counter = Counter()
    # (day, title id) -> distinct episodes. Two profiles watching the same episode that day
    # (or the "Everyone" view adding them up) is still one episode of the binge.
    episodes_per_day: defaultdict[tuple[str, int], set[str]] = defaultdict(set)
    total = 0
    for r in rows:
        secs = _estimated_seconds(r)
        total += secs
        seconds_by_title[r["title_id"]] += secs
        info_by_title[r["title_id"]] = (r["title"], r["kind"])
        for g in json.loads(r["genres"] or "[]"):
            genres[g] += secs
        days[r["watched_on"]] += secs
        weekdays[date.fromisoformat(r["watched_on"]).strftime("%A")] += secs
        if r["watched_at"]:
            hours[_local_hour(r["watched_at"])] += 1
        if r["kind"] == "series":
            # dedup_key is "title|season|episode|YYYY-MM-DD": the part before the date names the episode.
            episodes_per_day[(r["watched_on"], r["title_id"])].add(r["dedup_key"][:-11])

    # Longest run of consecutive days with something watched.
    streak = best = 0
    prev = None
    for d in sorted(days):
        cur = date.fromisoformat(d)
        streak = streak + 1 if prev and cur - prev == timedelta(days=1) else 1
        best = max(best, streak)
        prev = cur

    biggest_binge = max(((day, info_by_title[tid][0], len(eps)) for (day, tid), eps in episodes_per_day.items()),
                        key=lambda b: b[2], default=None)
    late_night = sum(c for h, c in hours.items() if h >= 23 or h < 4)
    return {
        "period": {"from": start.isoformat(), "to": end.isoformat()},
        "year": year,
        "month": month,
        "profile": profile,
        "total_hours": round(total / 3600, 1),
        "viewings": len(rows),
        "titles": len(seconds_by_title),
        "movies": sum(1 for _, k in info_by_title.values() if k == "movie"),
        "series": sum(1 for _, k in info_by_title.values() if k == "series"),
        "top_titles": [{"title": info_by_title[t][0], "hours": round(s / 3600, 1),
                        "kind": info_by_title[t][1]}
                       for t, s in seconds_by_title.most_common(10)],
        "top_genres": [{"genre": g, "hours": round(s / 3600, 1)} for g, s in genres.most_common(5)],
        "busiest_day": ({"date": days.most_common(1)[0][0],
                         "hours": round(days.most_common(1)[0][1] / 3600, 1)} if days else None),
        "favourite_weekday": weekdays.most_common(1)[0][0] if weekdays else None,
        "longest_streak_days": best,
        "biggest_binge": ({"date": biggest_binge[0], "title": biggest_binge[1],
                           "episodes": biggest_binge[2]} if biggest_binge else None),
        "night_owl_share": round(late_night / sum(hours.values()), 2) if hours else None,
        "watched_then_removed": sorted({r["title"] for r in rows if r["netflix_status"] == "removed"}),
        "duration_is_estimated": any(not r["duration_seconds"] for r in rows),
    }


def abandoned(conn: sqlite3.Connection, profile: str | None = None, idle_days: int = 60) -> list[dict]:
    """Series you started but stopped, plus whether there's more to watch now.

    Raises ValueError for a negative idle_days.
    """
    if idle_days < 0:
        raise ValueError(f"idle_days must be 0 or more, not {idle_days}")
    try:
        cutoff = (date.today() - timedelta(days=idle_days)).isoformat()
    except OverflowError:  # further back than the calendar goes: everything counts as recent
        cutoff = date.min.isoformat()
    params: list = []
    profile_sql = ""
    if profile:
        profile_sql = "AND p.name = ?"
        params.append(profile)
    rows = conn.execute(
        f"""SELECT t.id, t.name, p.name AS profile, t.total_seasons, t.total_episodes, t.series_status,
                   t.last_air_date, t.netflix_status,
                   -- dedup_key is "title|season|episode|YYYY-MM-DD": drop the date so an episode
                   -- rewatched, or finished the next day, still counts once.
                   COUNT(DISTINCT substr(v.dedup_key, 1, length(v.dedup_key) - 11)) AS episodes_watched,
                   MAX(v.season_number) AS last_season_watched, MAX(v.watched_on) AS last_watched_on
            FROM viewings v JOIN titles t ON t.id = v.title_id JOIN profiles p ON p.id = v.profile_id
            WHERE t.kind = 'series' {profile_sql}
            GROUP BY t.id, p.id""", params).fetchall()
    out = []
    for r in rows:
        if r["last_watched_on"] >= cutoff:
            continue  # still watching
        total = r["total_episodes"]
        if total and r["episodes_watched"] >= total:
            continue  # finished
        new_season = bool(r["total_seasons"] and r["last_season_watched"]
                          and r["total_seasons"] > r["last_season_watched"])
        new_since = bool(r["last_air_date"] and r["last_air_date"] > r["last_watched_on"])
        out.append({
            "title_id": r["id"], "title": r["name"], "profile": r["profile"],
            "episodes_watched": r["episodes_watched"], "total_episodes": total,
            "last_season_watched": r["last_season_watched"], "total_seasons": r["total_seasons"],
            "last_watched_on": r["last_watched_on"], "series_status": r["series_status"],
            "new_season_available": new_season,
            "new_episodes_since_you_stopped": new_since,
            "still_on_netflix": r["netflix_status"] != "removed",
        })
    # Shows with a new season first, then the most recently dropped.
    out.sort(key=lambda d: d["last_watched_on"], reverse=True)
    out.sort(key=lambda d: not d["new_season_available"])
    return out


def shared(conn: sqlite3.Connection) -> dict:
    """What profiles on the account have in common, and what to watch together."""
    rows = conn.execute(
        """SELECT p.name AS profile, t.id, t.name, t.genres, t.netflix_status
           FROM viewings v JOIN titles t ON t.id = v.title_id JOIN profiles p ON p.id = v.profile_id
           GROUP BY p.id, t.id""").fetchall()
    seen: dict[str, set[int]] = defaultdict(set)
    taste: dict[str, Counter] = defaultdict(Counter)
    info: dict[int, sqlite3.Row] = {}
    for r in rows:
        seen[r["profile"]].add(r["id"])
        info[r["id"]] = r
        for g in json.loads(r["genres"] or "[]"):
            taste[r["profile"]][g] += 1
    names = sorted(seen)
    overlap = []
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            common = seen[a] & seen[b]
            union = seen[a] | seen[b]
            overlap.append({"profiles": [a, b], "titles_in_common": len(common),
                            "similarity": round(len(common) / len(union), 2) if union else 0,
                            "examples": sorted(info[t]["name"] for t in common)[:10]})

    # Watch-together suggestions: titles one profile watched that fit everyone else's taste.
    suggestions = []
    if len(names) > 1:
        def norm(c: Counter) -> dict:
            total = sum(c.values()) or 1
            return {g: n / total for g, n in c.items()}
        tastes = {p: norm(taste[p]) for p in names}
        for tid, r in info.items():
            if r["netflix_status"] == "removed":
                continue
            watchers = [p for p in names if tid in seen[p]]
            others = [p for p in names if tid not in seen[p]]
            if not others:
                continue
            genres = json.loads(r["genres"] or "[]")
            score = sum(tastes[p].get(g, 0) for p in others for g in genres) / len(others)
            if score > 0:
                suggestions.append({"title": r["name"], "watched_by": watchers, "not_yet": others,
                                    "score": round(score, 3)})
        suggestions.sort(key=lambda s: (-len(s["not_yet"]), -s["score"]))
    return {"profiles": names, "overlap": overlap, "watch_together": suggestions[:15]}
