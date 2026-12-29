"""Automatic sync from netflix.com with a real browser (Playwright).

You log in yourself in a visible browser window, once. pynetflix never sees your password;
it only saves the session cookies to ~/.pynetflix/session.json (readable by you only).

Netflix has no public API and changes its website without notice, so everything that
depends on its pages lives in this module. If sync breaks, this is the file to fix. The
rest of pynetflix (imports, stats, API) keeps working from the files Netflix lets you export.

Install the extra first:  pip install "pynetflix[sync]" && playwright install chromium
"""

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

from . import db
from .availability import record_leaving_notice
from .config import private_file
from .parsing import ParsedTitle, parse_title, season_number_from_label

NETFLIX = "https://www.netflix.com"
# Profile GUIDs show up in account-page links such as /settings/viewed/<GUID>.
_GUID_RE = re.compile(r"/(?:settings/[a-z]+|account/profiles?|profiles/manage)/([A-Z0-9]{16,})")
# What Netflix shows instead of the viewing activity when a profile is PIN-locked.
_PIN_SELECTOR = '[data-uia*="pin"], input[name="pin"], input[autocomplete="one-time-code"]'
_PIN_TEXT_RE = re.compile(r"profile lock|enter your pin", re.I)
PIN_WAIT_MINUTES = 5
FIRST_ROWS_TIMEOUT_MS = 30_000
MORE_ENABLE_WAIT_MS = 4_000
# US pages say "March 14" / "March 14, 2027"; UK and other English pages put the day first:
# "14 March" / "14 March 2027".
_LEAVING_RE = re.compile(
    r"Last day to watch(?: on Netflix)?:?\s*((?:[A-Z][a-z]+ \d{1,2}|\d{1,2} [A-Z][a-z]+)(?:,? \d{4})?)")


def _playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:  # pragma: no cover
        raise SystemExit('Sync needs Playwright: pip install "pynetflix[sync]" && playwright install chromium') from e
    return sync_playwright()


def login(session_path: Path, timeout_minutes: int = 10) -> None:
    """Open a browser window, let the user log in, and save the session."""
    with _playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()
        page.goto(f"{NETFLIX}/login")
        print("Log in to Netflix in the browser window (pick any profile when asked)...")
        page.wait_for_url(re.compile(r"netflix\.com/(browse|profiles|account)"), timeout=timeout_minutes * 60_000)
        private_file(session_path)  # Playwright then writes the cookies into a file only you can read
        context.storage_state(path=str(session_path))
        browser.close()
    print(f"Session saved to {session_path}")


class PinRequired(Exception):
    """The profile is PIN-locked and nobody was there to type the PIN."""


@dataclass
class SyncResult:
    added: int = 0
    merged: int = 0
    profiles: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)  # profile name -> why it couldn't be read
    leaving_notices: int = 0
    leaving_failed: int = 0  # title pages that didn't load during the leaving-notice check


def item_to_parsed(item: dict) -> tuple[ParsedTitle, int | None]:
    """Map one entry of Netflix's viewing-activity JSON to our parsed title."""
    if item.get("seriesTitle") or item.get("series"):
        label = item.get("seasonDescriptor")
        parsed = ParsedTitle(
            name=item.get("seriesTitle") or item.get("title", "").split(": ")[0],
            kind="series",
            season_label=label,
            season_number=season_number_from_label(label) if label else None,
            episode_title=item.get("episodeTitle") or item.get("videoTitle"),
        )
        return parsed, item.get("series")
    if item.get("title"):
        parsed = parse_title(item["title"])
        return parsed, item.get("movieID") if parsed.kind == "movie" else None
    raise ValueError(f"Unrecognised viewing item: {sorted(item)}")


def _store_items(conn: sqlite3.Connection, profile_id: int, items: list[dict], result: SyncResult) -> None:
    with conn:
        for item in items:
            parsed, netflix_id = item_to_parsed(item)
            title_id = db.get_or_create_title(conn, parsed, netflix_id=netflix_id)
            ts = datetime.fromtimestamp(item["date"] / 1000, tz=timezone.utc) if item.get("date") else None
            raw = item.get("title") or parsed.name
            new = db.upsert_viewing(
                conn, profile_id=profile_id, title_id=title_id, parsed=parsed, raw_title=raw,
                watched_on=db.local_date(ts) if ts else item["dateStr"], source="sync",
                watched_at=ts.strftime("%Y-%m-%dT%H:%M:%SZ") if ts else None,
                duration_seconds=item.get("duration"),
                device=item.get("deviceType") and str(item["deviceType"]),
                country=item.get("country"),
            )
            if new:
                result.added += 1
            else:
                result.merged += 1


def _discover_profiles(page) -> list[tuple[str, str | None]]:
    page.goto(f"{NETFLIX}/account/profiles")
    page.wait_for_load_state("networkidle")
    found: dict[str, str] = {}
    for link in page.locator("a[href]").all():
        m = _GUID_RE.search(link.get_attribute("href") or "")
        if m and m.group(1) not in found:
            name = (link.inner_text() or "").strip().split("\n")[0].strip()
            found[m.group(1)] = name or m.group(1)
    return [(name, guid) for guid, name in found.items()]


def _is_pin_prompt(page) -> bool:
    if "/pin" in page.url.lower() or page.locator(_PIN_SELECTOR).count():
        return True
    return bool(_PIN_TEXT_RE.search(page.content()))


_ROW_SELECTOR = 'li[data-uia="activity-row"], li.retableRow'
_MORE_SELECTOR = "button.btn-blue.btn-small"
_MORE_TEXT_RE = re.compile(r"show more|afișează mai multe|afiseaza mai multe|mehr|plus|más|più|mais", re.I)
_DATE_RE = re.compile(r"^(\d{1,4})[./\-](\d{1,2})[./\-](\d{1,4})$")
_ROWS_JS = """rows => rows.map(r => {
    const a = r.querySelector('.title a');
    const d = r.querySelector('.date');
    return {date: d ? d.innerText.trim() : '', title: a ? a.innerText.trim() : '',
            href: a ? (a.getAttribute('href') || '') : ''};
})"""


class SyncError(RuntimeError):
    """Netflix's page didn't look the way sync expects."""


def parse_activity_dates(texts: list[str], lang: str = "") -> list[str]:
    """Turn the page's localised dates ('21.10.26', '3/14/2026', '2026-03-14') into ISO dates.

    Netflix formats dates for the account's language. Day-first or month-first is worked out
    from the whole list (any value above 12 settles it); `lang` is only the tiebreaker.
    """
    parts = []
    for t in texts:
        m = _DATE_RE.match(t.strip())
        if not m:
            raise SyncError(f"Unrecognised date on the viewing-activity page: {t!r}")
        parts.append(tuple(int(g) for g in m.groups()))
    if all(len(str(a)) == 4 or a > 31 for a, _, _ in parts):  # year first
        order = "ymd"
    elif any(a > 12 for a, _, _ in parts):
        order = "dmy"
    elif any(b > 12 for _, b, _ in parts):
        order = "mdy"
    else:
        order = "mdy" if lang.lower() in ("en", "en-us") else "dmy"
    out = []
    for a, b, c in parts:
        y, mo, d = {"ymd": (a, b, c), "dmy": (c, b, a), "mdy": (c, a, b)}[order]
        y = y + 2000 if y < 100 else y
        out.append(f"{y:04d}-{mo:02d}-{d:02d}")
    return out


def _read_rows(page) -> list[dict]:
    return page.eval_on_selector_all(_ROW_SELECTOR, _ROWS_JS)


def _more_button(page):
    """The "show more" button if there is more to load, else None.

    Netflix greys the button out (disabled) once the history is complete, and may also do it
    briefly while loading. So a disabled button gets a few seconds to come back before we stop.
    """
    for loc in (page.locator(_MORE_SELECTOR), page.get_by_role("button", name=_MORE_TEXT_RE)):
        if not (loc.count() and loc.first.is_visible()):
            continue
        button = loc.first
        if button.is_enabled():
            return button
        try:
            page.wait_for_function("el => !el.disabled", arg=button.element_handle(), timeout=MORE_ENABLE_WAIT_MS)
            return button
        except Exception:
            return None
    return None


def _collect_viewing_activity(page, url: str, max_pages: int, pin_wait_ms: int | None = None) -> list[dict]:
    """Open the viewing-activity page, click "show more" until done, and read the rows.

    Netflix renders the history into the page (`li[data-uia=activity-row]`), so we read the
    HTML instead of intercepting JSON. Without `pin_wait_ms` a PIN prompt raises PinRequired.
    With it, we wait that long for the user to type the PIN into the (visible) browser window.
    """
    try:
        page.goto(url)
        page.wait_for_selector(_ROW_SELECTOR, timeout=FIRST_ROWS_TIMEOUT_MS)
    except Exception as e:
        if not _is_pin_prompt(page):
            raise SyncError(
                f"No viewing activity found at {page.url} (page title: {page.title()!r}). "
                "The profile may have no history yet, the saved session may have expired "
                "(run: pynetflix login), or Netflix changed its page.") from e
        if pin_wait_ms is None:
            raise PinRequired(url) from None
        print("This profile is PIN-locked: type the PIN in the browser window...")
        page.wait_for_selector(_ROW_SELECTOR, timeout=pin_wait_ms)

    for _ in range(max_pages):
        more = _more_button(page)
        if more is None:
            break
        before = len(_read_rows(page))
        try:
            more.click(timeout=10_000)
        except Exception:
            break
        try:  # wait for the new rows, so a slow page is never cut short or mixed with the next profile
            page.wait_for_function(
                "([sel, n]) => document.querySelectorAll(sel).length > n",
                arg=[_ROW_SELECTOR, before], timeout=30_000)
        except Exception:
            break

    rows = [r for r in _read_rows(page) if r["title"] and r["date"]]
    lang = page.evaluate("document.documentElement.lang") or ""
    dates = parse_activity_dates([r["date"] for r in rows], lang)
    items = []
    for r, day in zip(rows, dates, strict=True):
        item = {"title": r["title"], "dateStr": day}
        m = re.search(r"/title/(\d+)", r["href"])
        if m:  # an episode id for series, the title id for movies (only used for movies)
            item["movieID"] = int(m.group(1))
        items.append(item)
    return items


def _month(name: str) -> int:
    """"March" or "Mar" -> 3 (ValueError for anything else)."""
    for fmt in ("%B", "%b"):
        try:
            return datetime.strptime(name, fmt).month
        except ValueError:
            continue
    raise ValueError(f"not a month: {name!r}")


def parse_leaving_date(text: str, today: date | None = None) -> date | None:
    """Read the date from a "Last day to watch" notice: "March 14", "March 14, 2027",
    or the day-first "14 March" / "14 March 2027" that UK and other English pages use.

    Without a year, the notice is about the next such date: a month earlier than this one
    means next year. The year is put in before building the date, because ``strptime`` would
    otherwise assume 1900 and reject February 29. Returns None for text that isn't a real date,
    so one odd notice doesn't abort the whole sync."""
    words = text.replace(",", " ").split()
    try:
        if len(words) not in (2, 3):
            return None
        first, second = words[:2]
        month_name, day = (second, first) if first.isdigit() else (first, second)
        month = _month(month_name)
        if len(words) == 3:
            year = int(words[2])
        else:
            today = today or datetime.now().date()
            year = today.year + (month < today.month)
        return date(year, month, int(day))
    except ValueError:
        return None


def _check_leaving(conn: sqlite3.Connection, page, limit: int, result: SyncResult | None = None) -> int:
    """Read Netflix's "Last day to watch" notice from title pages of available titles.

    When a title page that loaded fine no longer shows a notice for a date that hasn't come yet,
    Netflix renewed the title: the old date is dropped so it stops showing up as leaving soon
    (and can't later be taken for the day it was removed).

    A title page that times out or fails to load is skipped (and counted in
    ``result.leaving_failed``): one slow page must not abort the sync before the session is saved."""
    rows = conn.execute(
        "SELECT id, netflix_id, netflix_leaving_on FROM titles "
        "WHERE netflix_id IS NOT NULL AND netflix_status != 'removed' "
        "ORDER BY (SELECT MAX(watched_on) FROM viewings v WHERE v.title_id = titles.id) DESC LIMIT ?",
        (limit,)).fetchall()
    found = 0
    today = db.today()
    for r in rows:
        try:
            resp = page.goto(f"{NETFLIX}/title/{r['netflix_id']}")
            page.wait_for_load_state("domcontentloaded")
            content = page.content()
        except Exception:  # Playwright timeout, network error, page closed mid-navigation
            if result is not None:
                result.leaving_failed += 1
            continue
        m = _LEAVING_RE.search(content)
        if not m:
            if resp is not None and resp.ok and (r["netflix_leaving_on"] or "") >= today:
                with conn:
                    record_leaving_notice(conn, r["id"], None)
            continue
        leaving = parse_leaving_date(m.group(1))
        if leaving is None:
            continue
        with conn:
            record_leaving_notice(conn, r["id"], leaving.isoformat())
        found += 1
    return found


def _sync_profile(conn, page, name, guid, max_pages, result, pin_wait_ms=None) -> None:
    url = f"{NETFLIX}/settings/viewed/{guid}" if guid else f"{NETFLIX}/viewingactivity"
    items = _collect_viewing_activity(page, url, max_pages, pin_wait_ms)
    profile_id = db.get_or_create_profile(conn, name, guid)
    _store_items(conn, profile_id, items, result)
    result.profiles.append(f"{name} ({len(items)} items)")


def sync(conn: sqlite3.Connection, session_path: Path, profiles: list[str] | None = None,
         max_pages: int = 200, check_leaving: int = 0, headless: bool = True,
         pin_headless: bool = False, pin_prompt: bool = True) -> SyncResult:
    """Sync every profile. PIN-locked ones are retried at the end in a visible window
    (`pin_headless` exists for tests only), where you type the PIN yourself.

    With ``pin_prompt=False`` (unattended runs such as cron) PIN-locked profiles are skipped
    instead: nobody is there to type the PIN, and waiting minutes for it would hold up the rest.
    They are also skipped when no window can be opened (no display), rather than failing the
    whole sync and losing the session refresh and leaving-notice check.

    A profile whose activity can't be read (typically a new one with no history yet) is reported
    in ``result.failed`` and the others are still synced. SyncError is raised only when no
    profile could be read, which points at an expired session or a changed page."""
    if check_leaving < 0:  # LIMIT -1 would open the page of every title ever watched
        raise ValueError(f"check_leaving must be 0 or more, not {check_leaving}")
    if not session_path.exists():
        raise SystemExit("No saved session. Run: pynetflix login")
    result = SyncResult()
    with _playwright() as p:
        browser = p.chromium.launch(headless=headless)
        context = browser.new_context(storage_state=str(session_path))
        page = context.new_page()

        targets = _discover_profiles(page)
        if profiles and targets:
            wanted = {p.casefold() for p in profiles}
            matched = [t for t in targets if t[0].casefold() in wanted]
            if not matched:
                # Don't fall back to the active profile: that would file its history under a
                # name it doesn't have (a typo, or "kids" for "Kids") as a brand-new profile.
                browser.close()
                raise SyncError(f"No profile named {', '.join(map(repr, profiles))} on this account. "
                                f"Profiles: {', '.join(n for n, _ in targets)}")
            targets = matched
        if not targets:
            # Couldn't read the profile list; fall back to whichever profile is active.
            targets = [((profiles or ["default"])[0], None)]

        locked: list[tuple[str, str | None]] = []
        synced = 0
        first_error: SyncError | None = None
        for name, guid in targets:
            try:
                _sync_profile(conn, page, name, guid, max_pages, result)
                synced += 1
            except PinRequired:
                locked.append((name, guid))
            except SyncError as e:
                first_error = first_error or e
                result.failed[name] = str(e)
                result.profiles.append(f"{name} (skipped: no viewing activity read)")

        pin_browser = None
        if locked and pin_prompt:
            print(f"PIN-locked profiles: {', '.join(n for n, _ in locked)}. Opening a browser window...")
            try:
                pin_browser = p.chromium.launch(headless=pin_headless)
            except Exception as e:  # no display (cron, ssh): there is no window to type the PIN in
                print(f"Could not open a browser window ({type(e).__name__}); skipping PIN-locked profiles.")
        if pin_browser is not None:
            pin_page = pin_browser.new_context(storage_state=str(session_path)).new_page()
            for name, guid in locked:
                try:
                    _sync_profile(conn, pin_page, name, guid, max_pages, result, PIN_WAIT_MINUTES * 60_000)
                    synced += 1
                except Exception as e:
                    result.profiles.append(f"{name} (skipped: PIN not entered, {type(e).__name__})")
            pin_browser.close()
        else:
            result.profiles += [f"{name} (skipped: PIN-locked)" for name, _ in locked]

        if first_error and not synced:
            browser.close()
            raise first_error

        if check_leaving:
            result.leaving_notices = _check_leaving(conn, page, check_leaving, result)

        # Keep cookies fresh so the session lasts. Tighten a session file saved by an older
        # version (world-readable) first; Playwright keeps an existing file's mode.
        session_path.chmod(0o600)
        context.storage_state(path=str(session_path))
        browser.close()
    return result
