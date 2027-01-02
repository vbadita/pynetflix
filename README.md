# pynetflix

[![CI](https://github.com/vbadita/pynetflix/actions/workflows/ci.yml/badge.svg)](https://github.com/vbadita/pynetflix/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/pynetflix.svg)](https://pypi.org/project/pynetflix/)
[![Python](https://img.shields.io/pypi/pyversions/pynetflix.svg)](https://pypi.org/project/pynetflix/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](pyproject.toml)

**Your own Netflix account as a local API.** Netflix has no public API for your viewing history.
pynetflix pulls it into a local SQLite database for every profile. It adds genres, cast and
runtimes, tracks **when titles you watched were removed from Netflix**, and serves it all as a
CLI, a REST API and an MCP server for Claude and other assistants.

Everything runs on your machine. Your password and your history never leave it.

## Install

```bash
pip install -e ".[all]"            # from a clone of this repo
playwright install chromium        # only needed for automatic sync
```

Get a free TMDB API key at https://www.themoviedb.org/settings/api, then:

```bash
export TMDB_API_KEY=...            # v3 key or v4 read token
export NETFLIX_COUNTRY=RO          # optional: defaults to the country in your data export (else US)
```

## Quick start

```bash
# 1. Load your history (pick one or more)
pynetflix import NetflixViewingHistory.csv --profile "Valentin"   # netflix.com/viewingactivity → Download all
pynetflix import netflix-report.zip                               # Account → Download your personal information
pynetflix import netflix-report/                                  # ...or the folder it unzipped to
pynetflix login && pynetflix sync                                 # automatic, all profiles

# 2. Add metadata + Netflix availability
pynetflix enrich

# 3. Use it
pynetflix removed                    # what you watched that's no longer on Netflix
pynetflix export history.csv         # full history incl. the removed_from_netflix column
pynetflix export history.json        # same, as JSON (or pass --format json)
pynetflix export 2025.csv --since 2025-01-01 --until 2025-12-31 --kind movie   # just a slice
pynetflix wrapped --year 2026 --html wrapped.html
pynetflix serve                      # REST API on http://127.0.0.1:8000 (docs at /docs)
```

Importing the same data twice is safe. Viewings are matched across sources, so the CSV, the
data export and sync can all be combined. The data export gives the richest data: exact
timestamps, watch time, device and episode numbers. Its timestamps are UTC; viewings are
dated by the local day (your machine's timezone, or `TZ`), the same way Netflix's Viewing
Activity page dates them, so a 00:30 episode lands on the day you actually watched it.
Season labels are understood in English, Spanish, Portuguese, German, French, Italian, Romanian, Dutch,
Swedish, Danish, Norwegian, Polish, Turkish and Finnish ("Stagione 2", "Seizoen 2", "2. Sezon", ...);
viewings an older version stored without their season number are corrected on first open.
Titles are matched ignoring case, accents and punctuation ("Élite" and "Elite" are one show),
and names in any script (Japanese, Korean, ...) are kept apart. Databases from older versions,
which folded all non-Latin titles into one, are repaired on first open; re-import the data export
afterwards to get back viewings that were lost to that.

## "Removed from Netflix" column

Every title gets these fields (in `titles`, `titles_view`, the API and `export`):

| column | meaning |
|---|---|
| `netflix_status` | `available`, `removed` or `unknown` (not checked yet) |
| `removed_from_netflix` | the date it left Netflix: exact when known, otherwise the day it was first seen gone |
| `removed_precision` | `exact`, or `between <last seen> and <detected>` |
| `netflix_last_seen_available` | last date it was known to be on Netflix (your own last watch counts) |
| `netflix_leaving_on` | announced "Last day to watch", when captured |

Netflix doesn't publish removal dates, so pynetflix works them out:

1. **Your history is evidence.** If you watched something on 2024-02-01, it was on Netflix that day.
   If you watch a title again after it was marked removed, the old removal date is dropped at the
   next check and, if it is gone again, a new one is recorded.
2. **Availability checks.** `enrich` and `check-availability` ask TMDB (JustWatch data) whether each
   title is on Netflix in `NETFLIX_COUNTRY`. The first check that finds it gone sets the removal date.
3. **Exact dates.** `pynetflix sync --check-leaving 50` reads Netflix's own "Last day to watch"
   notice on your 50 most recently watched titles (US-style "March 14" or day-first "14 March"
   pages both work). If a title disappears after that date, the
   notice becomes the exact removal date. If Netflix renews a title and the notice goes away
   before that date, the date is dropped again. A title page that times out is skipped (and
   reported) instead of ending the sync, so the rest of the titles and the session refresh still happen.

Run `check-availability` daily and the removal window shrinks to a single day:

```bash
# crontab -e
0 9 * * * TMDB_API_KEY=... NETFLIX_COUNTRY=RO pynetflix check-availability
```

`pynetflix watch` does the whole daily routine in one command: it syncs (if you ran `login`),
re-checks availability, then prints what newly left Netflix, what came back and what is leaving
soon. Use it in cron instead of `check-availability`:

```bash
0 9 * * * TMDB_API_KEY=... NETFLIX_COUNTRY=RO pynetflix watch   # cron mails the output to you
```

When TMDB rate-limits pynetflix, it waits as long as TMDB's `Retry-After` header asks (at most a
minute) and retries. If TMDB fails for a title (a timeout, a server error, an entry TMDB has deleted), that title
keeps its previous status and is retried on the next run. The rest of the check still runs, and
the number of skipped titles is printed to stderr. `enrich` works the same way: a title whose
lookup fails is left unenriched and picked up by the next `enrich`.

On the first run, titles removed long ago get a wide window, from your last watch to today.
Availability differs by country. Unless `NETFLIX_COUNTRY` is set, pynetflix uses the country most common in
your imported data-export viewings (falling back to `US` when there are none).

## Features

| command | what it does |
|---|---|
| `status` | What's loaded, what's been removed, and what to run next |
| `import FILE` | Viewing Activity CSV (`--profile` needed) or the personal-data export (the ZIP, or the folder it unzips to). From an unzipped export, `ViewingActivity.csv`, `Ratings.csv` and `MyList.csv` can also be imported one at a time; they are recognised by their columns, so a renamed download like `ViewingActivity (1).csv` works too |
| `login` / `sync` | Log in once in a real browser window, then pull history for all profiles |
| `enrich` | TMDB genres, cast, runtime, season/episode counts, episode numbers, availability. Re-run after new imports: it also fills episode numbers for new episodes of already-enriched shows. Episodes are matched by name; one Netflix only calls "Episode 3" (or "Episodio 3", "Episodul 3", "Folge 3") gets number 3 if TMDB's season has that episode. A "Name: Subtitle" entry is turned into an episode only if TMDB or your history has a show called "Name"; otherwise it stays a movie. `--limit N` enriches at most N titles |
| `check-availability` | Re-check which watched titles are still on Netflix, and refresh the season and episode counts of series |
| `watch` | Daily routine: sync (if logged in) + check availability, then report what newly left / is leaving soon |
| `removed` / `leaving` | Titles you watched that left Netflix / titles that have an announced last day. My List titles you never watched are under `my-list --removed` instead |
| `search` | Find titles by name, cast member or genre (`pynetflix search crime scorsese`), ignoring case and accents (`penelope` finds "Penélope Cruz"), as does `history --search`; API: `/search?q=`; MCP: `search_titles` |
| `history` / `export` | Query or dump your history (`export` writes CSV or JSON and takes the same `--profile`/`--since`/`--until`/`--kind` filters as `history`, with dates as `YYYY-MM-DD` (anything else is rejected rather than silently matching the wrong days); the API serves CSV at `/export.csv`). If the output file can't be written (a folder that doesn't exist, a directory, no permission), `export`, `letterboxd` and `wrapped --html` stop with a one-line error instead of a traceback. `--limit` (on `history`, `search` and `enrich`) must be 1 or more and `sync --check-leaving` 0 or more: a negative count is an error, not "everything" |
| `ratings` | Your thumbs down / up / "love this" ratings, imported from the data export. Ratings and My List entries name a series without its season, so they are attached to the series in your history when there is one; import your history first, or re-import the export to fix entries an older version filed as a movie |
| `my-list` | Your Netflix "My List" (imported from the data export's `MyList.csv`), flagging titles that left Netflix (`--removed` for only those); re-importing a newer export replaces each profile's list; API: `/my-list` |
| `wrapped` | Spotify-Wrapped-style recap per year or month, with a shareable HTML page |
| `abandoned` | Shows you stopped watching, flagging those with a new season out. Season counts are refreshed by `check-availability` and `watch`, so run either one regularly to hear about new seasons |
| `shared` | Overlap between profiles and "watch together" suggestions |
| `letterboxd OUT.csv` | Letterboxd import file (movies; one diary entry per watch, rewatches flagged; use `--profile` for one person's diary) |
| `trakt login` / `trakt push` | Sync history to Trakt (needs `TRAKT_CLIENT_ID` / `TRAKT_CLIENT_SECRET`). `push` can be run as often as you like: it reads your Trakt history first and only sends plays Trakt doesn't have for that day yet (two profiles watching the same thing on one day count as one play). It refreshes an expiring Trakt token by itself, so `login` is only needed once; if Trakt rejects the token early (e.g. you revoked the app on trakt.tv) it refreshes once and re-sends, and only asks for `login` if that fails too. Network errors end with a one-line message, not a traceback. `login` stops with a clear message if the code is denied or expires, and backs off if Trakt asks it to poll more slowly. `push` waits out Trakt's rate limit (HTTP 429, honouring `Retry-After`) so long histories go through |
| `serve` | REST API (FastAPI): `/profiles`, `/history`, `/titles`, `/titles/removed`, `/ratings`, `/wrapped`, `/wrapped.html` (with previous/next month and year links), ... Paged endpoints (`/history`, `/profiles/{name}/history`, `/titles`) return the total number of matches in an `X-Total-Count` header, so `limit`/`offset` clients know when to stop. |
| `mcp` | MCP server for assistants |

Profile names are matched ignoring case (`--profile valentin` finds "Valentin"). A name that isn't in
your database is an error listing the real ones (a 404 from the API), not an empty result.

### Use it from Claude

```bash
claude mcp add pynetflix -- pynetflix mcp
```

Then ask things like "what did I watch last weekend?", "which shows did I abandon that have a new
season?" or "what did I watch that's no longer on Netflix?". If the assistant passes something
invalid (a date like "last week", month 13, a profile or kind that doesn't exist), it is told what
was wrong so it can correct itself, rather than getting an empty result.

### Python

```python
from pynetflix import db, stats
conn = db.connect("~/.pynetflix/pynetflix.db")
stats.history(conn, profile="Valentin", since="2026-01-01")
stats.wrapped(conn, year=2026)
```

## About sync

`pynetflix login` opens a normal browser window and you log in yourself. pynetflix only saves the
session cookies to `~/.pynetflix/session.json`, readable only by you. `sync` then reads each
profile's viewing-activity page in a headless browser.

Netflix changes its website without notice, so all of that logic lives in
`pynetflix/sync.py`. If sync breaks, that is the file to fix, and the file imports keep working
in the meantime. If a profile is PIN-locked, `sync` finishes the other profiles first, then opens
a visible browser window so you can type the PIN yourself (pynetflix never sees or stores it).
`watch` run from cron (no terminal) skips PIN-locked profiles instead of waiting for a PIN, and
so does `sync` when no window can be opened (e.g. over SSH); the other profiles are still synced.
A profile whose activity can't be read, such as a new one with no history yet, is skipped and
reported too; `sync` only fails if no profile could be read (usually an expired session).
`sync --profile NAME` (repeatable) limits it to those profiles; names match case-insensitively,
and a name that isn't on the account stops with the list of real profile names.

Netflix's terms of use don't allow automated access. Use sync only on your own account, and
don't run it as a service for others. The import commands use files Netflix gives you and don't
have this issue.

## Development

```bash
pip install -e ".[dev,sync]"
pytest
```

Data lives in `~/.pynetflix/` (override with `PYNETFLIX_HOME`). pynetflix creates that folder readable
only by you, and the Netflix session and Trakt token files inside it are private (`0600`) from the
moment they are written; a session file left world-readable by an older version is tightened on the next `sync`.
