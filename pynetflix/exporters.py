"""Send your history elsewhere: Letterboxd (CSV import) and Trakt (API sync)."""

import csv
import io
import json
import sqlite3
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

from .config import write_private
from .db import local_date
from .stats import iso_day
from .tmdb import retry_after_seconds

TRAKT_API = "https://api.trakt.tv"
TRAKT_REDIRECT_URI = "urn:ietf:wg:oauth:2.0:oob"  # what device-flow apps use
TOKEN_REFRESH_MARGIN = 3600  # refresh this many seconds before the access token expires
DEVICE_SLOW_DOWN_SECONDS = 5  # RFC 8628: add this to the poll interval on "slow down"
# Trakt allows about one authenticated POST per second and answers 429 + Retry-After beyond that.
RATE_LIMIT_RETRIES = 5
HISTORY_PAGE_SIZE = 100  # plays per page when reading back what's already on Trakt
UNKNOWN_TIME = "20:00:00"  # sent (as UTC) for viewings known only by day, e.g. from the CSV
# Final answers from Trakt's device token endpoint (anything else unexpected is raised as-is).
DEVICE_CODE_ERRORS = {
    404: "the device code is invalid",
    409: "the code was already used",
    410: "the code expired before it was approved",
    418: "access was denied on trakt.tv",
}

EXPORT_COLUMNS = ["profile", "watched_on", "watched_at", "title", "kind", "season_number",
                  "episode_number", "episode_title", "duration_seconds", "device", "year",
                  "netflix_status", "removed_from_netflix", "netflix_leaving_on"]


def history_to_csv(rows: list[dict], fileobj) -> None:
    w = csv.DictWriter(fileobj, fieldnames=EXPORT_COLUMNS, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)


def history_csv_text(rows: list[dict]) -> str:
    buf = io.StringIO()
    history_to_csv(rows, buf)
    return buf.getvalue()


def export_letterboxd(conn: sqlite3.Connection, out: Path | str, profile: str | None = None) -> int:
    """Write a CSV in Letterboxd's import format (movies only - Letterboxd has no TV).

    Each day you watched a movie becomes its own diary entry, and every watch after the first
    is marked as a rewatch, so a film seen three times shows up three times in your diary.
    Returns the number of diary entries written."""
    params: list = []
    profile_sql = ""
    if profile:
        profile_sql = "AND p.name = ?"
        params.append(profile)
    rows = conn.execute(
        f"""SELECT DISTINCT t.id, t.name, t.year, t.tmdb_id, v.watched_on
            FROM viewings v JOIN titles t ON t.id = v.title_id JOIN profiles p ON p.id = v.profile_id
            WHERE t.kind = 'movie' {profile_sql}
            ORDER BY v.watched_on, t.id""", params).fetchall()
    seen: set[int] = set()
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Title", "Year", "tmdbID", "WatchedDate", "Rewatch"])
        for r in rows:
            rewatch = r["id"] in seen
            seen.add(r["id"])
            w.writerow([r["name"], r["year"] or "", r["tmdb_id"] or "", r["watched_on"],
                        "true" if rewatch else "false"])
    return len(rows)


class Trakt:
    """Trakt sync using the OAuth device flow (no web server needed)."""

    def __init__(self, client_id: str, client_secret: str, token_path: Path):
        self.client_id = client_id
        self.client_secret = client_secret
        self.token_path = token_path
        self._token: dict = {}
        self._refreshed = False  # refresh at most once per push, so a bad token can't loop
        self.session = requests.Session()
        self.session.headers.update({
            "Content-Type": "application/json",
            "trakt-api-version": "2",
            "trakt-api-key": client_id,
        })

    def login(self, prompt=print) -> None:
        code = self.session.post(f"{TRAKT_API}/oauth/device/code", json={"client_id": self.client_id}).json()
        prompt(f"Go to {code['verification_url']} and enter the code: {code['user_code']}")
        deadline = time.time() + code["expires_in"]
        interval = code["interval"]
        while time.time() < deadline:
            time.sleep(interval)
            resp = self.session.post(f"{TRAKT_API}/oauth/device/token", json={
                "code": code["device_code"], "client_id": self.client_id,
                "client_secret": self.client_secret})
            if resp.status_code == 200:
                self._save_token(resp.json())
                return
            if resp.status_code == 400:  # still waiting for the user to approve
                continue
            if resp.status_code == 429:  # polling too fast: back off, as the device flow asks
                interval += DEVICE_SLOW_DOWN_SECONDS
                continue
            if resp.status_code in DEVICE_CODE_ERRORS:
                raise RuntimeError(f"Trakt login failed: {DEVICE_CODE_ERRORS[resp.status_code]}. "
                                   "Run: pynetflix trakt login")
            resp.raise_for_status()
        raise TimeoutError("Trakt device code expired before it was approved. Run: pynetflix trakt login")

    def _save_token(self, token: dict) -> None:
        write_private(self.token_path, json.dumps(token))

    def _refresh(self, token: dict) -> dict:
        resp = self.session.post(f"{TRAKT_API}/oauth/token", json={
            "refresh_token": token["refresh_token"], "client_id": self.client_id,
            "client_secret": self.client_secret, "redirect_uri": TRAKT_REDIRECT_URI,
            "grant_type": "refresh_token"})
        if resp.status_code in (400, 401, 403):  # refresh token revoked or expired too
            raise RuntimeError("Trakt session expired. Run: pynetflix trakt login")
        resp.raise_for_status()
        new = resp.json()
        self._save_token(new)
        return new

    def _post_with_retry(self, url: str, payload: dict) -> requests.Response:
        return self._with_retry(lambda: self.session.post(url, json=payload))

    def _with_retry(self, send: Callable[[], requests.Response]) -> requests.Response:
        """Send a request, waiting out Trakt's rate limit (429) instead of failing a long push halfway."""
        for attempt in range(RATE_LIMIT_RETRIES):
            resp = send()
            if resp.status_code != 429:
                break
            time.sleep(retry_after_seconds(resp.headers.get("Retry-After"), 2 ** attempt))
        else:
            resp = send()
        if resp.status_code == 401:
            # The token was revoked on trakt.tv (or is older than its recorded lifetime says).
            # Refresh it once and re-send; if that's not possible, ask for a new login.
            if self._token.get("refresh_token") and not self._refreshed:
                self._use_token(self._refresh(self._token))
                self._refreshed = True
                return self._with_retry(send)
            raise RuntimeError("Trakt rejected the saved login. Run: pynetflix trakt login")
        resp.raise_for_status()
        return resp

    def _use_token(self, token: dict) -> None:
        self._token = token
        self.session.headers["Authorization"] = f"Bearer {token['access_token']}"

    def _auth(self) -> None:
        if not self.token_path.exists():
            raise RuntimeError("Not logged in to Trakt. Run: pynetflix trakt login")
        token = json.loads(self.token_path.read_text())
        self._refreshed = False
        created, lifetime = token.get("created_at"), token.get("expires_in")
        if (created is not None and lifetime is not None and token.get("refresh_token")
                and time.time() >= created + lifetime - TOKEN_REFRESH_MARGIN):
            token = self._refresh(token)
            self._refreshed = True
        self._use_token(token)

    def _plays_on_trakt(self, since: str | None = None) -> set[tuple]:
        """What's already in your Trakt history, as (tmdb id, season, episode, day) keys
        (season and episode are None for movies)."""
        params: dict = {"limit": HISTORY_PAGE_SIZE}
        if since and since > date.min.isoformat():
            # A day early: start_at is UTC, ``since`` is a local day.
            params["start_at"] = f"{date.fromisoformat(since) - timedelta(days=1)}T00:00:00Z"
        plays: set[tuple] = set()
        page = 1
        while True:
            query = {**params, "page": page}
            resp = self._with_retry(lambda query=query: self.session.get(
                f"{TRAKT_API}/sync/history", params=query, timeout=20))
            items = resp.json()
            for item in items:
                if not item.get("watched_at"):
                    continue
                if item.get("type") == "movie":
                    key = (item["movie"]["ids"].get("tmdb"), None, None)
                elif item.get("type") == "episode":
                    episode = item["episode"]
                    key = (item["show"]["ids"].get("tmdb"), episode["season"], episode["number"])
                else:
                    continue
                stamp = item["watched_at"][:19]  # "2024-03-01T21:10:00.000Z"
                plays.add((*key, local_date(datetime.fromisoformat(stamp))))
                if stamp.endswith(UNKNOWN_TIME):
                    # Our stand-in time: the date is the day itself, even where 20:00 UTC is tomorrow.
                    plays.add((*key, stamp[:10]))
            pages = resp.headers.get("X-Pagination-Page-Count")
            if not items or (pages and page >= int(pages)):
                return plays
            page += 1

    def push_history(self, conn: sqlite3.Connection, profile: str | None = None,
                     since: str | None = None, batch: int = 200) -> dict:
        """Add watched movies and episodes to Trakt history. Needs TMDB-enriched titles.

        Posting a play again can add it a second time, so what Trakt already has for the same day
        (an earlier push, a scrobbler) is left out. That also makes an interrupted push safe to re-run."""
        since = iso_day(since, "since")
        self._auth()
        where, params = ["t.tmdb_id IS NOT NULL"], []
        if profile:
            where.append("p.name = ?"); params.append(profile)
        if since:
            where.append("v.watched_on >= ?"); params.append(since)
        rows = conn.execute(
            f"""SELECT t.kind, t.tmdb_id, v.watched_on, v.watched_at, v.season_number, v.episode_number
                FROM viewings v JOIN titles t ON t.id = v.title_id JOIN profiles p ON p.id = v.profile_id
                WHERE {' AND '.join(where)} ORDER BY v.watched_on""", params).fetchall()

        on_trakt = self._plays_on_trakt(since) if rows else set()
        movies, shows, skipped, already = [], {}, 0, 0
        for r in rows:
            watched_at = r["watched_at"] or f"{r['watched_on']}T{UNKNOWN_TIME}Z"
            if r["kind"] == "movie" or (r["season_number"] and r["episode_number"]):
                episode = (None, None) if r["kind"] == "movie" else (r["season_number"], r["episode_number"])
                play = (r["tmdb_id"], *episode, r["watched_on"])
                if play in on_trakt:
                    already += 1
                    continue
                on_trakt.add(play)  # two profiles watching together is one play, as on a re-run
            if r["kind"] == "movie":
                movies.append({"ids": {"tmdb": r["tmdb_id"]}, "watched_at": watched_at})
            elif r["season_number"] and r["episode_number"]:
                show = shows.setdefault(r["tmdb_id"], {"ids": {"tmdb": r["tmdb_id"]}, "seasons": {}})
                season = show["seasons"].setdefault(r["season_number"], [])
                season.append({"number": r["episode_number"], "watched_at": watched_at})
            else:
                skipped += 1  # episode number unknown (CSV import); import the data export for these

        show_payload = [{"ids": s["ids"], "seasons": [{"number": n, "episodes": eps}
                                                      for n, eps in s["seasons"].items()]}
                        for s in shows.values()]
        added = {"movies": 0, "episodes": 0}
        for i in range(0, max(len(movies), len(show_payload)), batch):
            resp = self._post_with_retry(f"{TRAKT_API}/sync/history", {
                "movies": movies[i:i + batch], "shows": show_payload[i:i + batch]})
            body = resp.json().get("added", {})
            added["movies"] += body.get("movies", 0)
            added["episodes"] += body.get("episodes", 0)
        return {**added, "already_on_trakt": already, "skipped_without_episode_number": skipped}
