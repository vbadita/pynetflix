import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime

import pytest
import requests
from conftest import FIXTURES, FakeTMDB

from pynetflix import stats
from pynetflix.availability import (
    check_availability,
    record_availability,
    record_leaving_notice,
    removed_titles,
)
from pynetflix.enrich import enrich_titles
from pynetflix.importers import import_data_export, import_viewing_activity_csv


def test_csv_import_is_idempotent(conn):
    r = import_viewing_activity_csv(conn, FIXTURES / "NetflixViewingHistory.csv", "Valentin")
    assert r.added == 7
    r = import_viewing_activity_csv(conn, FIXTURES / "NetflixViewingHistory.csv", "Valentin")
    assert r.added == 0 and r.merged == 7


def test_reimport_keeps_unknown_duration_unknown(conn):
    # The Viewing Activity CSV has no durations. Merging a re-import (or a sync of the same
    # day) used to store 0 seconds, so exports said the episode was watched for 0 seconds.
    import_viewing_activity_csv(conn, FIXTURES / "NetflixViewingHistory.csv", "Valentin")
    import_viewing_activity_csv(conn, FIXTURES / "NetflixViewingHistory.csv", "Valentin")
    assert {h["duration_seconds"] for h in stats.history(conn)} == {None}


def test_merge_keeps_the_known_duration(conn):
    from pynetflix import db
    from pynetflix.parsing import ParsedTitle

    profile_id = db.get_or_create_profile(conn, "Valentin")
    parsed = ParsedTitle(name="Dark", kind="series", season_number=1, episode_title="Secrets")
    title_id = db.get_or_create_title(conn, parsed)
    for seconds in (None, 1500, None, 900):
        db.upsert_viewing(conn, profile_id=profile_id, title_id=title_id, parsed=parsed,
                          raw_title="Dark: Season 1: Secrets", watched_on="2024-01-01", source="sync",
                          duration_seconds=seconds)
    [v] = stats.history(conn)
    assert v["duration_seconds"] == 1500


def test_connect_clears_zero_durations_left_by_older_versions(tmp_path):
    from pynetflix import db

    path = tmp_path / "old.db"
    old = db.connect(path)
    import_viewing_activity_csv(old, FIXTURES / "NetflixViewingHistory.csv", "Valentin")
    with old:
        old.execute("UPDATE viewings SET duration_seconds = 0")
        old.execute("PRAGMA user_version = 2")
    old.close()
    conn = db.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] >= 3
    assert {h["duration_seconds"] for h in stats.history(conn)} == {None}


def test_export_merges_with_csv(conn):
    import_viewing_activity_csv(conn, FIXTURES / "NetflixViewingHistory.csv", "Valentin")
    r = import_data_export(conn, FIXTURES / "netflix-report.zip")
    # Two sessions of "Secrets" fold into one; the 40s autoplay and the trailer are skipped.
    assert r.profiles == {"Valentin", "Kids"}
    assert r.skipped == 2
    secrets = [h for h in stats.history(conn, profile="Valentin") if h["episode_title"] == "Secrets"]
    assert len(secrets) == 1
    assert secrets[0]["duration_seconds"] == 51 * 60
    assert secrets[0]["episode_number"] == 1
    assert secrets[0]["watched_at"] == "2024-03-15T20:01:00Z"


def test_enrich_and_removal_tracking(conn):
    import_viewing_activity_csv(conn, FIXTURES / "NetflixViewingHistory.csv", "Valentin")
    tmdb = FakeTMDB(available={"dark", "stranger things", "our planet", "mission impossible"})
    r = enrich_titles(conn, tmdb, "RO")
    assert r.enriched == 5 and r.not_found == 0

    # Episode numbers were filled from TMDB season data.
    dark = [h for h in stats.history(conn, search="Dark")]
    assert {h["episode_number"] for h in dark} == {1, 2, 3}

    # The Irishman wasn't on Netflix at the first check: removed, last seen when we watched it.
    removed = removed_titles(conn)
    assert [t["name"] for t in removed] == ["The Irishman"]
    assert removed[0]["netflix_last_seen_available"] == "2024-02-01"
    assert removed[0]["removed_from_netflix"] == date.today().isoformat()
    assert removed[0]["removed_precision"].startswith("between 2024-02-01 and ")

    # Dark leaves later; a leaving notice in the past gives an exact date.
    title_id = conn.execute("SELECT id FROM titles WHERE name = 'Dark'").fetchone()[0]
    conn.execute("UPDATE titles SET netflix_last_seen_available = '2024-11-20' WHERE id = ?", (title_id,))
    record_leaving_notice(conn, title_id, "2024-12-01")
    tmdb.available.discard("dark")
    a = check_availability(conn, tmdb, "RO")
    assert a.newly_removed == 1
    dark_title = stats.title(conn, title_id)
    assert dark_title["removed_from_netflix"] == "2024-12-01"
    assert dark_title["removed_precision"] == "exact"
    assert dark_title["availability_log"][-1]["available"] == 0  # one log row per day

    # Back on Netflix clears the removal.
    tmdb.available.add("dark")
    a = check_availability(conn, tmdb, "RO")
    assert a.back_on_netflix == 1
    assert stats.title(conn, title_id)["netflix_status"] == "available"


def test_wrapped_abandoned_shared(conn):
    import_data_export(conn, FIXTURES / "netflix-report.zip")
    enrich_titles(conn, FakeTMDB(), "RO")

    w = stats.wrapped(conn, profile="Valentin", year=2024)
    assert w["total_hours"] == round((51 + 44 + 209) / 60, 1)
    assert w["top_titles"][0]["title"] == "The Irishman"
    assert w["biggest_binge"] == {"date": "2024-03-15", "title": "Dark", "episodes": 2}
    assert not w["duration_is_estimated"]

    abandoned = stats.abandoned(conn, profile="Valentin")
    assert abandoned[0]["title"] == "Dark"
    assert abandoned[0]["new_season_available"] is True  # watched S1, TMDB says 3 seasons

    s = stats.shared(conn)
    assert s["overlap"][0]["titles_in_common"] == 1
    assert s["overlap"][0]["examples"] == ["The Irishman"]


def test_movie_with_colon_reclassified_as_series(conn):
    # "Show: Episode" with no season marker first lands as a movie.
    path = FIXTURES.parent / "_tmp.csv"
    path.write_text('Title,Date\n"Our Planet: One Planet","6/1/24"\n')
    try:
        import_viewing_activity_csv(conn, path, "Valentin")
        r = enrich_titles(conn, FakeTMDB(), "RO")
        assert r.reclassified == 1
        assert conn.execute("SELECT kind FROM titles").fetchall()[0][0] == "series"
        # Re-importing now goes straight to the series via the alias.
        r2 = import_viewing_activity_csv(conn, path, "Valentin")
        assert r2.merged == 1 and r2.added == 0
        assert conn.execute("SELECT COUNT(*) FROM titles").fetchone()[0] == 1
    finally:
        path.unlink()


def test_movie_with_colon_unknown_to_tmdb_stays_a_movie(conn, tmp_path):
    path = tmp_path / "history.csv"
    path.write_text('Title,Date\n"Obscure Film: The Sequel","6/1/24"\n')
    import_viewing_activity_csv(conn, path, "Valentin")
    r = enrich_titles(conn, FakeTMDB(), "RO")
    assert (r.not_found, r.reclassified) == (1, 0)
    assert [tuple(t) for t in conn.execute("SELECT name, kind FROM titles")] == [
        ("Obscure Film: The Sequel", "movie")]
    assert stats.history(conn)[0]["episode_title"] is None


def test_movie_with_colon_joins_a_series_already_in_the_history(conn, tmp_path):
    # TMDB doesn't know the show, but other episodes prove it is one.
    path = tmp_path / "history.csv"
    path.write_text('Title,Date\n"Local Show: Season 1: Pilot","6/1/24"\n"Local Show: Special","6/2/24"\n')
    import_viewing_activity_csv(conn, path, "Valentin")
    assert enrich_titles(conn, FakeTMDB(), "RO").reclassified == 1
    assert [tuple(t) for t in conn.execute("SELECT name, kind FROM titles")] == [("Local Show", "series")]
    assert {h["episode_title"] for h in stats.history(conn)} == {"Pilot", "Special"}


def test_reclassified_movie_keeps_details_of_a_duplicate_watch(conn):
    from pynetflix import db
    from pynetflix.parsing import ParsedTitle

    # The series episode is already known (e.g. from sync, no duration); the data export's copy
    # of the same watch was parsed as the movie "Our Planet: One Planet" with full details.
    profile_id = db.get_or_create_profile(conn, "Valentin")
    with conn:
        episode = ParsedTitle(name="Our Planet", kind="series", episode_title="One Planet")
        db.upsert_viewing(conn, profile_id=profile_id, title_id=db.get_or_create_title(conn, episode),
                          parsed=episode, raw_title="Our Planet: One Planet", watched_on="2024-06-01",
                          source="sync")
        movie = ParsedTitle(name="Our Planet: One Planet", kind="movie")
        db.upsert_viewing(conn, profile_id=profile_id, title_id=db.get_or_create_title(conn, movie),
                          parsed=movie, raw_title="Our Planet: One Planet", watched_on="2024-06-01",
                          source="export", watched_at="2024-06-01T21:00:00Z", duration_seconds=2900,
                          device="Smart TV", country="RO")
    r = enrich_titles(conn, FakeTMDB(), "RO")
    assert r.reclassified == 1
    [v] = stats.history(conn, profile="Valentin")
    assert v["title"] == "Our Planet" and v["kind"] == "series" and v["episode_title"] == "One Planet"
    assert v["duration_seconds"] == 2900
    assert v["watched_at"] == "2024-06-01T21:00:00Z"
    assert v["device"] == "Smart TV"


def test_csv_import_skips_bad_dates(conn, tmp_path):
    # One blank and one garbled date used to make format detection fail, or abort the import
    # half way (rolling back every good row) with a ValueError.
    path = tmp_path / "NetflixViewingHistory.csv"
    path.write_text('Title,Date\n"The Irishman","2/1/24"\n"Roma",""\n'
                    '"Dark: Season 1: Secrets","not a date"\n"Dark: Season 1: Lies","3/15/24"\n')
    r = import_viewing_activity_csv(conn, path, "Valentin")
    assert (r.added, r.skipped) == (2, 2)
    dates = sorted(row[0] for row in conn.execute("SELECT watched_on FROM viewings"))
    assert dates == ["2024-02-01", "2024-03-15"]


def test_csv_import_unrecognisable_dates_still_error(conn, tmp_path):
    path = tmp_path / "NetflixViewingHistory.csv"
    path.write_text('Title,Date\n"The Irishman","yesterday"\n')
    with pytest.raises(ValueError, match="date format"):
        import_viewing_activity_csv(conn, path, "Valentin")


def test_ratings_import(conn):
    from pynetflix.importers import import_ratings
    import_data_export(conn, FIXTURES / "netflix-report.zip")
    assert import_ratings(conn, FIXTURES / "netflix-report.zip") == 3  # star-only row skipped
    loved = stats.ratings(conn, rating=2)
    assert [(r["profile"], r["title"]) for r in loved] == [("Valentin", "Dark")]
    irishman = [h for h in stats.history(conn, search="Irishman")]
    assert {h["profile"]: h["rating"] for h in irishman} == {"Valentin": -1, "Kids": 1}


def test_ratings_and_my_list_attach_to_the_watched_series(conn, tmp_path):
    from pynetflix.importers import import_my_list, import_ratings
    ratings, my_list = tmp_path / "Ratings.csv", tmp_path / "MyList.csv"
    ratings.write_text("Profile Name,Title Name,Thumbs Value,Event Utc Ts\n"
                       "Valentin,Dark,3,2024-03-20 10:00:00\n")
    my_list.write_text("Profile Name,Title Name,Utc Title Add Date\nValentin,Dark,2024-03-01\n")

    # Before any history there's no telling that "Dark" is a series: it is stored as a movie.
    import_ratings(conn, ratings)
    import_my_list(conn, my_list)
    assert [r["kind"] for r in stats.ratings(conn)] == ["movie"]
    record_availability(conn, stats.ratings(conn)[0]["title_id"], "RO", True)

    import_data_export(conn, FIXTURES / "netflix-report.zip")
    # Importing either file again moves both to the series and drops the made-up movie.
    import_my_list(conn, my_list)
    assert [(r["rating"], r["kind"]) for r in stats.ratings(conn)] == [(2, "series")]
    assert [r["kind"] for r in stats.my_list(conn)] == ["series"]
    import_ratings(conn, ratings)
    assert [t["kind"] for t in stats.search(conn, "dark")] == ["series"]
    assert {h["rating"] for h in stats.history(conn, profile="Valentin", search="dark")} == {2}


def test_rating_stays_on_a_watched_movie_named_like_a_series(conn, tmp_path):
    from pynetflix.importers import import_ratings
    history = tmp_path / "history.csv"
    history.write_text('Title,Date\n"Death Note",2024-01-05\n"Death Note: Season 1: Rebirth",2024-01-06\n')
    import_viewing_activity_csv(conn, history, "Valentin")
    ratings = tmp_path / "Ratings.csv"
    ratings.write_text("Profile Name,Title Name,Thumbs Value,Event Utc Ts\n"
                       "Valentin,Death Note,1,2024-01-07 10:00:00\n")
    import_ratings(conn, ratings)
    assert [r["kind"] for r in stats.ratings(conn)] == ["movie"]
    assert len(stats.titles(conn)) == 2


def test_ratings_import_skips_rows_without_profile(conn, tmp_path):
    from pynetflix.importers import import_ratings
    path = tmp_path / "Ratings.csv"
    path.write_text(
        "Profile Name,Title Name,Thumbs Value,Event Utc Ts\n"
        "Valentin,Dark,3,2024-03-20 10:00:00\n"
        ",Our Planet,2,2024-03-21 10:00:00\n"
        "  ,Narcos,1,2024-03-22 10:00:00\n", encoding="utf-8")
    assert import_ratings(conn, path) == 1
    assert [p["name"] for p in stats.profiles(conn)] == ["Valentin"]

    # An export without a Profile Name column at all is skipped, not a KeyError.
    path.write_text("Title Name,Thumbs Value\nDark,2\n", encoding="utf-8")
    assert import_ratings(conn, path) == 0


def test_watch_reports_changes(conn):
    from pynetflix.availability import record_leaving_notice, watch
    import_viewing_activity_csv(conn, FIXTURES / "NetflixViewingHistory.csv", "Valentin")
    tmdb = FakeTMDB(available={"dark", "stranger things", "our planet", "mission impossible", "the irishman"})
    enrich_titles(conn, tmdb, "RO")
    assert watch(conn, tmdb, "RO")["newly_left"] == []

    tmdb.available.discard("dark")
    dark_id = conn.execute("SELECT id FROM titles WHERE name = 'Dark'").fetchone()[0]
    stranger_id = conn.execute("SELECT id FROM titles WHERE name = 'Stranger Things'").fetchone()[0]
    record_leaving_notice(conn, stranger_id, "2999-01-01")
    report = watch(conn, tmdb, "RO")
    assert [t["name"] for t in report["newly_left"]] == ["Dark"]
    assert [t["name"] for t in report["leaving_soon"]] == ["Stranger Things"]
    # Already reported once: the next run doesn't list it as new again.
    assert watch(conn, tmdb, "RO")["newly_left"] == []

    tmdb.available.add("dark")
    assert [t["name"] for t in watch(conn, tmdb, "RO")["back_on_netflix"]] == ["Dark"]
    assert dark_id


def test_resolve_country(conn):
    from pynetflix.availability import resolve_country
    assert resolve_country(conn, None) == "US"  # nothing imported yet
    import_data_export(conn, FIXTURES / "netflix-report.zip")
    assert resolve_country(conn, None) == "RO"  # taken from the export's viewings
    assert resolve_country(conn, "de") == "DE"  # explicit setting wins


def test_my_list_import_flags_removed(conn, tmp_path):
    from pynetflix.importers import import_my_list
    csv_path = tmp_path / "MyList.csv"
    csv_path.write_text(
        "Profile Name,Title Name,Country,Utc Title Add Date\n"
        "Valentin,Dark,RO,2024-01-05 10:00:00\n"
        "Valentin,Our Planet,RO,2024-02-06 11:00:00\n"
        ",Nobody,RO,2024-02-06 11:00:00\n", encoding="utf-8")
    assert import_my_list(conn, csv_path) == 2
    assert import_my_list(conn, csv_path) == 2  # idempotent
    assert len(stats.my_list(conn)) == 2
    dark = conn.execute("SELECT id FROM titles WHERE name = 'Dark'").fetchone()["id"]
    record_availability(conn, dark, "RO", False)
    removed = stats.my_list(conn, removed_only=True)
    assert [(r["title"], r["netflix_status"]) for r in removed] == [("Dark", "removed")]
    assert stats.my_list(conn)[0]["title"] == "Dark"  # removed first
    assert stats.my_list(conn, profile="Kids") == []
    assert import_my_list(conn, tmp_path / "nothing.csv") == 0


def test_removed_titles_leaves_out_titles_never_watched(conn, tmp_path):
    # A My List or rated title that left Netflix was listed as "last watched None".
    from pynetflix.importers import import_my_list, import_ratings
    import_viewing_activity_csv(conn, FIXTURES / "NetflixViewingHistory.csv", "Valentin")
    my_list, ratings = tmp_path / "MyList.csv", tmp_path / "Ratings.csv"
    my_list.write_text("Profile Name,Title Name,Utc Title Add Date\n"
                       "Valentin,Roma,2024-03-01\nValentin,The Irishman,2024-01-01\n")
    ratings.write_text("Profile Name,Title Name,Thumbs Value,Event Utc Ts\n"
                       "Valentin,Okja,2,2024-03-01 10:00:00\n")
    assert import_my_list(conn, my_list) == 2 and import_ratings(conn, ratings) == 1
    for (title_id,) in conn.execute("SELECT id FROM titles WHERE name IN ('Roma', 'Okja', 'The Irishman')"):
        record_availability(conn, title_id, "RO", available=False)

    assert [t["name"] for t in removed_titles(conn)] == ["The Irishman"]
    assert [t["name"] for t in removed_titles(conn, "Valentin")] == ["The Irishman"]
    assert {t["title"] for t in stats.my_list(conn, removed_only=True)} == {"Roma", "The Irishman"}


def test_my_list_reimport_drops_removed_entries(conn, tmp_path):
    from pynetflix.importers import import_my_list
    header = "Profile Name,Title Name,Country,Utc Title Add Date\n"
    first = tmp_path / "first" / "MyList.csv"
    first.parent.mkdir()
    first.write_text(header + "Valentin,Dark,RO,2024-01-05 10:00:00\n"
                     "Valentin,Our Planet,RO,2024-02-06 11:00:00\n"
                     "Kids,Puss in Boots,RO,2024-02-06 11:00:00\n", encoding="utf-8")
    assert import_my_list(conn, first) == 3
    # A later export: Valentin took Dark off My List; Kids isn't in this file at all.
    later = tmp_path / "later" / "MyList.csv"
    later.parent.mkdir()
    later.write_text(header + "Valentin,Our Planet,RO,2024-02-06 11:00:00\n"
                     "Valentin,Ozark,RO,2024-03-01 09:00:00\n", encoding="utf-8")
    assert import_my_list(conn, later) == 2
    assert sorted(r["title"] for r in stats.my_list(conn, profile="Valentin")) == ["Our Planet", "Ozark"]
    assert [r["title"] for r in stats.my_list(conn, profile="Kids")] == ["Puss in Boots"]


def test_export_skips_malformed_rows(conn, tmp_path):
    f = tmp_path / "ViewingActivity.csv"
    f.write_text(
        "Profile Name,Start Time,Duration,Attributes,Title,Supplemental Video Type,Device Type,"
        "Bookmark,Latest Bookmark,Country\n"
        "Ann,2024-01-02 20:00:00,01:30:00,,The Irishman,,TV,,,RO (Romania)\n"
        "Ann,,01:30:00,,Dark: Season 1: Secrets,,TV,,,RO (Romania)\n"
        "Ann,not a date,01:30:00,,Dark: Season 1: Lies,,TV,,,RO (Romania)\n"
        ",2024-01-03 20:00:00,01:30:00,,Our Planet,,TV,,,RO (Romania)\n"
    )
    result = import_data_export(conn, f)
    assert result.added == 1
    assert result.skipped == 3


def test_leaving_soon_uses_local_date(conn, monkeypatch):
    from pynetflix import db
    from pynetflix.availability import leaving_soon

    import_viewing_activity_csv(conn, FIXTURES / "NetflixViewingHistory.csv", "Valentin")
    title_id = conn.execute("SELECT id FROM titles WHERE normalized_name = 'dark'").fetchone()[0]
    record_leaving_notice(conn, title_id, "2024-06-30")
    # The last day counts as "leaving soon" until it is over in local time, whatever UTC says.
    monkeypatch.setattr(db, "today", lambda: "2024-06-30")
    assert [t["name"] for t in leaving_soon(conn)] == ["Dark"]
    assert [t["name"] for t in leaving_soon(conn, today="2024-06-29")] == ["Dark"]
    assert leaving_soon(conn, today="2024-07-01") == []


@pytest.mark.parametrize("notice", [None, "2026-01-01"])
def test_rewatch_after_removal_restarts_the_removal_window(conn, notice):
    from pynetflix import db
    from pynetflix.availability import removed_titles
    from pynetflix.parsing import parse_title

    profile_id = db.get_or_create_profile(conn, "Ann")
    parsed = parse_title("Heat")
    title_id = db.get_or_create_title(conn, parsed)

    def watched(day):
        db.upsert_viewing(conn, profile_id=profile_id, title_id=title_id, parsed=parsed,
                          raw_title="Heat", watched_on=day, source="csv")

    def removal():
        t = removed_titles(conn)[0]
        return t["removed_from_netflix"], t["removed_precision"]

    watched("2025-12-01")
    record_leaving_notice(conn, title_id, notice)
    record_availability(conn, title_id, "RO", False, "2026-01-02")
    first = (notice, "exact") if notice else ("2026-01-02", "between 2025-12-01 and 2026-01-02")
    assert removal() == first
    record_availability(conn, title_id, "RO", False, "2026-01-03")
    assert removal() == first  # later checks don't move the date

    # It came back and was watched, then left again before a check saw it available.
    watched("2026-02-01")
    record_availability(conn, title_id, "RO", False, "2026-02-10")
    assert removal() == ("2026-02-10", "between 2026-02-01 and 2026-02-10")

    # The second departure can still get an exact date from a new notice.
    watched("2026-03-01")
    record_leaving_notice(conn, title_id, "2026-03-05")
    record_availability(conn, title_id, "RO", False, "2026-03-06")
    assert removal() == ("2026-03-05", "exact")


def test_check_availability_survives_tmdb_errors(conn):
    import requests

    from pynetflix.availability import watch

    class FlakyTMDB(FakeTMDB):
        broken: set[int] = set()

        def details(self, tmdb_id, kind):
            if tmdb_id in self.broken:
                raise requests.HTTPError("404 Client Error: Not Found")
            return super().details(tmdb_id, kind)

    import_viewing_activity_csv(conn, FIXTURES / "NetflixViewingHistory.csv", "Valentin")
    tmdb = FlakyTMDB()
    enrich_titles(conn, tmdb, "RO")
    total = conn.execute("SELECT COUNT(*) FROM titles WHERE tmdb_id IS NOT NULL").fetchone()[0]

    # Dark's TMDB lookup fails and Stranger Things has left: the run still checks everything
    # else, and Dark keeps its previous status instead of being marked removed.
    tmdb.broken = {FakeTMDB.CATALOG[("series", "dark")]["id"]}
    tmdb.available.discard("stranger things")
    r = check_availability(conn, tmdb, "RO")
    assert (r.checked, r.failed, r.newly_removed) == (total - 1, 1, 1)
    status = dict(conn.execute("SELECT name, netflix_status FROM titles").fetchall())
    assert status["Dark"] == "available" and status["Stranger Things"] == "removed"

    report = watch(conn, tmdb, "RO")
    assert report["failed"] == 1 and report["checked"] == total - 1


def test_check_availability_notices_new_seasons(conn, tmp_path):
    path = tmp_path / "history.csv"
    path.write_text('Title,Date\n"Our Planet: Season 1: One Planet","4/10/19"\n"The Irishman","4/11/19"\n')
    import_viewing_activity_csv(conn, path, "Valentin")
    key = ("series", "our planet")
    tmdb = FakeTMDB()
    enrich_titles(conn, tmdb, "RO")

    def our_planet():
        return next(a for a in stats.abandoned(conn) if a["title"] == "Our Planet")

    assert our_planet()["new_season_available"] is False

    # Season 2 comes out later. The daily check must pick it up, without a full `enrich --refresh`.
    tmdb.CATALOG = {**FakeTMDB.CATALOG, key: {**FakeTMDB.CATALOG[key], "number_of_seasons": 2,
                                              "number_of_episodes": 12, "last_air_date": "2023-06-14"}}
    r = check_availability(conn, tmdb, "RO")
    assert (r.checked, r.still_available, r.failed) == (2, 2, 0)
    show = our_planet()
    assert show["new_season_available"] is True and show["new_episodes_since_you_stopped"] is True
    assert (show["total_seasons"], show["total_episodes"]) == (2, 12)

    # A sparse TMDB answer must not wipe what is already known.
    tmdb.CATALOG = {**tmdb.CATALOG, key: {"id": FakeTMDB.CATALOG[key]["id"]}}
    check_availability(conn, tmdb, "RO")
    assert (our_planet()["total_seasons"], our_planet()["total_episodes"]) == (2, 12)


def test_enrich_survives_tmdb_errors(conn):
    import requests

    class FlakyTMDB(FakeTMDB):
        broken: set[str] = set()

        def search(self, name, kind, year=None):
            if name in self.broken:
                raise requests.Timeout("Read timed out")
            return super().search(name, kind, year)

    import_viewing_activity_csv(conn, FIXTURES / "NetflixViewingHistory.csv", "Valentin")
    tmdb = FlakyTMDB()
    tmdb.broken = {"Dark"}
    r = enrich_titles(conn, tmdb, "RO")
    assert r.failed == 1 and r.enriched > 0
    enriched = dict(conn.execute("SELECT name, enriched_at IS NOT NULL FROM titles").fetchall())
    assert enriched["Dark"] == 0 and enriched["Stranger Things"] == 1

    # Next run (TMDB is back): only Dark is left to do, and it gets enriched.
    tmdb.broken = set()
    r = enrich_titles(conn, tmdb, "RO")
    assert (r.enriched, r.failed) == (1, 0)
    dark = conn.execute("SELECT tmdb_id, netflix_status FROM titles WHERE name = 'Dark'").fetchone()
    assert tuple(dark) == (FakeTMDB.CATALOG[("series", "dark")]["id"], "available")


def test_local_hour_converts_utc_watch_times():
    bucharest_winter = timezone(timedelta(hours=2))
    assert stats._local_hour("2024-01-10T21:30:00Z", bucharest_winter) == 23
    assert stats._local_hour("2024-01-10T22:15:00", bucharest_winter) == 0
    assert stats._local_hour("2024-01-10T21:30:00Z", timezone.utc) == 21
    assert stats._local_hour("2024-01-10T21:30:00+00:00", timezone(timedelta(hours=-5))) == 16


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
def test_wrapped_night_owl_share_uses_local_time(conn, monkeypatch, tmp_path):
    # 21:30 and 22:00 UTC are 23:30 and 00:00 in Bucharest (UTC+2 in January).
    path = tmp_path / "ViewingActivity.csv"
    path.write_text(
        "Profile Name,Start Time,Duration,Attributes,Title,Supplemental Video Type,Device Type,"
        "Bookmark,Latest Bookmark,Country\n"
        "Valentin,2024-01-10 21:30:00,00:40:00,,The Irishman,,TV,,,RO (Romania)\n"
        "Valentin,2024-01-11 22:00:00,00:50:00,,Mission: Impossible,,TV,,,RO (Romania)\n"
        "Valentin,2024-01-12 12:00:00,00:30:00,,Dark: Season 1: Secrets,,TV,,,RO (Romania)\n"
    )
    import_data_export(conn, path)

    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    assert stats.wrapped(conn, year=2024)["night_owl_share"] == 0

    monkeypatch.setenv("TZ", "Europe/Bucharest")
    time.tzset()
    try:
        assert stats.wrapped(conn, year=2024)["night_owl_share"] == round(2 / 3, 2)
    finally:
        monkeypatch.undo()
        time.tzset()


def test_enrich_fills_episode_numbers_for_later_imports(conn, tmp_path):
    first = tmp_path / "first.csv"
    first.write_text('Title,Date\n"Dark: Season 1: Secrets","3/15/24"\n', encoding="utf-8")
    import_viewing_activity_csv(conn, first, "Valentin")
    tmdb = FakeTMDB()
    assert enrich_titles(conn, tmdb, "RO").episodes_filled == 1

    # New episodes of an already enriched show arrive later (CSV import or sync).
    later = tmp_path / "later.csv"
    later.write_text('Title,Date\n"Dark: Season 1: Lies","3/16/24"\n'
                     '"Dark: Season 1: Past and Present","3/17/24"\n', encoding="utf-8")
    import_viewing_activity_csv(conn, later, "Valentin")
    r = enrich_titles(conn, tmdb, "RO")
    assert r.enriched == 0 and r.episodes_filled == 2
    assert sorted(h["episode_number"] for h in stats.history(conn, search="Dark")) == [1, 2, 3]

    # Nothing left to fill: the next run doesn't look up any seasons.
    calls = []
    tmdb.season = lambda tmdb_id, n: calls.append((tmdb_id, n)) or {"episodes": []}
    assert enrich_titles(conn, tmdb, "RO").episodes_filled == 0
    assert calls == []


def test_abandoned_counts_rewatched_episodes_once(conn, tmp_path):
    # Dark S1 has 4 episodes; 3 watched, one of them again on a later day.
    import_viewing_activity_csv(conn, FIXTURES / "NetflixViewingHistory.csv", "Valentin")
    rewatch = tmp_path / "rewatch.csv"
    rewatch.write_text('Title,Date\n"Dark: Season 1: Secrets","3/20/24"\n')
    import_viewing_activity_csv(conn, rewatch, "Valentin")
    conn.execute("UPDATE titles SET total_episodes = 4 WHERE name = 'Dark'")

    dark = [a for a in stats.abandoned(conn, profile="Valentin") if a["title"] == "Dark"]
    assert len(dark) == 1  # not mistaken for finished
    assert dark[0]["episodes_watched"] == 3


def test_export_dates_viewings_by_local_day(conn, tmp_path):
    # 22:30 UTC on 15 March is 00:30 on 16 March in Bucharest (UTC+2), where the CSV lists it.
    bucharest = timezone(timedelta(hours=2))
    csv_path = tmp_path / "NetflixViewingHistory.csv"
    csv_path.write_text('Title,Date\n"Dark: Season 1: Lies","3/16/24"\n', encoding="utf-8")
    export = tmp_path / "ViewingActivity.csv"
    export.write_text(
        "Profile Name,Start Time,Duration,Attributes,Title,Supplemental Video Type,Device Type,"
        "Bookmark,Latest Bookmark,Country\n"
        "Valentin,2024-03-15 22:30:00,00:20:00,,Dark: Season 1: Lies,,TV,,,RO (Romania)\n"
        "Valentin,2024-03-15 21:50:00,00:24:00,,Dark: Season 1: Lies,,TV,,,RO (Romania)\n"
    )
    import_viewing_activity_csv(conn, csv_path, "Valentin")
    r = import_data_export(conn, export, tz=bucharest)
    # 21:50 UTC is 23:50 local on the 15th: a separate day, so it stays a separate viewing.
    assert (r.added, r.merged) == (1, 1)
    rows = {h["watched_on"]: h for h in stats.history(conn)}
    assert rows["2024-03-16"]["watched_at"] == "2024-03-15T22:30:00Z"
    assert rows["2024-03-16"]["duration_seconds"] == 20 * 60
    assert rows["2024-03-15"]["duration_seconds"] == 24 * 60


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
def test_connect_moves_old_utc_dates_to_local_days(tmp_path, monkeypatch):
    from pynetflix import db

    path = tmp_path / "old.db"
    old = db.connect(path)
    csv_path = tmp_path / "NetflixViewingHistory.csv"
    csv_path.write_text('Title,Date\n"Dark: Season 1: Lies","3/16/24"\n', encoding="utf-8")
    import_viewing_activity_csv(old, csv_path, "Valentin")
    export = tmp_path / "ViewingActivity.csv"
    export.write_text(
        "Profile Name,Start Time,Duration,Attributes,Title,Supplemental Video Type,Device Type,"
        "Bookmark,Latest Bookmark,Country\n"
        "Valentin,2024-03-15 22:30:00,00:20:00,,Dark: Season 1: Lies,,TV,,,RO (Romania)\n"
        "Valentin,2024-03-16 22:40:00,00:50:00,,The Irishman,,TV,,,RO (Romania)\n"
        "Valentin,2024-03-17 22:40:00,00:50:00,,The Irishman,,TV,,,RO (Romania)\n"
    )
    import_data_export(old, export)  # TZ is UTC: stored on the UTC days, like older versions
    with old:
        old.execute("PRAGMA user_version = 0")
    old.close()

    monkeypatch.setenv("TZ", "Europe/Bucharest")
    time.tzset()
    conn = db.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] >= 1
    rows = [(h["title"], h["watched_on"], h["duration_seconds"]) for h in stats.history(conn)]
    # Lies merges into the CSV's row; each Irishman viewing moves a day without merging.
    assert sorted(rows) == [("Dark", "2024-03-16", 20 * 60),
                            ("The Irishman", "2024-03-17", 50 * 60),
                            ("The Irishman", "2024-03-18", 50 * 60)]
    # Re-importing the export now lines up with the migrated rows instead of duplicating them.
    r = import_data_export(conn, export)
    assert (r.added, r.merged) == (0, 3)


def test_wrapped_keeps_movie_and_series_with_same_name_apart(conn, tmp_path):
    # "Death Note" is both a movie and a series on Netflix: two titles, not one.
    path = tmp_path / "ViewingActivity.csv"
    path.write_text(
        "Profile Name,Start Time,Duration,Attributes,Title,Supplemental Video Type,Device Type,"
        "Bookmark,Latest Bookmark,Country\n"
        "Valentin,2024-02-01 20:00:00,01:40:00,,Death Note,,TV,,,RO (Romania)\n"
        "Valentin,2024-02-02 20:00:00,00:25:00,,Death Note: Season 1: Rebirth,,TV,,,RO (Romania)\n"
        "Valentin,2024-02-03 20:00:00,00:25:00,,Death Note: Season 1: Confrontation,,TV,,,RO (Romania)\n"
    )
    import_data_export(conn, path)

    w = stats.wrapped(conn, year=2024)
    assert (w["titles"], w["movies"], w["series"]) == (2, 1, 1)
    assert sorted((t["title"], t["kind"], t["hours"]) for t in w["top_titles"]) == [
        ("Death Note", "movie", 1.7), ("Death Note", "series", 0.8)]


def test_wrapped_binge_counts_each_episode_once_across_profiles(conn, tmp_path):
    # Two profiles watch the same two episodes on the same evening: the "Everyone" recap
    # binged 2 episodes, not 4; a third episode only one profile watched still counts.
    path = tmp_path / "ViewingActivity.csv"
    header = ("Profile Name,Start Time,Duration,Attributes,Title,Supplemental Video Type,Device Type,"
              "Bookmark,Latest Bookmark,Country\n")
    rows = [f"{who},2024-03-15 {hour}:00:00,00:50:00,,Dark: Season 1: {ep},,TV,,,RO (Romania)\n"
            for who in ("Valentin", "Ana") for hour, ep in (("20", "Secrets"), ("21", "Lies"))]
    rows.append("Ana,2024-03-15 22:00:00,00:50:00,,Dark: Season 1: Past and Present,,TV,,,RO (Romania)\n")
    path.write_text(header + "".join(rows))
    import_data_export(conn, path)

    assert stats.wrapped(conn, year=2024)["biggest_binge"] == {
        "date": "2024-03-15", "title": "Dark", "episodes": 3}
    assert stats.wrapped(conn, year=2024, profile="Valentin")["biggest_binge"]["episodes"] == 2
    assert stats.wrapped(conn, year=2024, profile="Ana")["biggest_binge"]["episodes"] == 3


_EXPORT_HEADER = ("Profile Name,Start Time,Duration,Attributes,Title,Supplemental Video Type,Device Type,"
                  "Bookmark,Latest Bookmark,Country\n")
_NON_LATIN_ROWS = (
    "Valentin,2024-04-01 20:00:00,01:40:00,,千と千尋の神隠し,,TV,,,JP (Japan)\n"
    "Valentin,2024-04-02 20:00:00,02:00:00,,기생충,,TV,,,KR (South Korea)\n"
    "Valentin,2024-04-03 20:00:00,00:50:00,,오징어 게임: 시즌 1: 무궁화 꽃이 피었습니다,,TV,,,KR (South Korea)\n"
    "Valentin,2024-04-03 21:00:00,00:50:00,,오징어 게임: 시즌 1: 지옥,,TV,,,KR (South Korea)\n"
)


def test_titles_in_other_scripts_stay_apart(conn, tmp_path):
    path = tmp_path / "ViewingActivity.csv"
    path.write_text(_EXPORT_HEADER + _NON_LATIN_ROWS, encoding="utf-8")
    r = import_data_export(conn, path)
    assert r.added == 4
    names = sorted((t["name"], t["kind"], t["view_count"]) for t in stats.titles(conn))
    assert names == [("千と千尋の神隠し", "movie", 1), ("기생충", "movie", 1), ("오징어 게임", "series", 2)]


def test_accented_titles_match_across_sources(conn, tmp_path):
    csv_path = tmp_path / "NetflixViewingHistory.csv"
    csv_path.write_text('Title,Date\n"Élite: Season 1: Bienvenidos","4/1/24"\n', encoding="utf-8")
    import_viewing_activity_csv(conn, csv_path, "Valentin")
    export = tmp_path / "ViewingActivity.csv"
    export.write_text(_EXPORT_HEADER +
                      "Valentin,2024-04-01 20:00:00,00:50:00,,Elite: Season 1: Bienvenidos,,TV,,,ES (Spain)\n",
                      encoding="utf-8")
    r = import_data_export(conn, export)
    assert (r.added, r.merged) == (0, 1)
    assert len(stats.titles(conn)) == 1


def test_connect_rebuilds_ascii_only_keys(tmp_path, monkeypatch):
    from pynetflix import db
    from pynetflix.parsing import ascii_normalize

    path = tmp_path / "old.db"
    export = tmp_path / "ViewingActivity.csv"
    export.write_text(_EXPORT_HEADER + _NON_LATIN_ROWS +
                      "Valentin,2024-04-04 20:00:00,00:50:00,,Élite: Season 1: Bienvenidos,,TV,,,ES (Spain)\n",
                      encoding="utf-8")
    with monkeypatch.context() as m:  # how older versions keyed titles and viewings
        m.setattr(db, "normalize", ascii_normalize)
        old = db.connect(path)
        import_data_export(old, export)
        with old:
            old.execute("PRAGMA user_version = 1")
        old.close()
    # Both movies were folded into one title, and both episodes into one viewing.
    assert sqlite3.connect(path).execute("SELECT COUNT(*) FROM titles").fetchone()[0] == 3

    conn = db.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] >= 2
    names = sorted((t["name"], t["view_count"]) for t in stats.titles(conn))
    assert names == [("Élite", 1), ("千と千尋の神隠し", 1), ("기생충", 1), ("오징어 게임", 1)]
    # Re-importing lines up with the migrated rows, and brings back the episode that was lost.
    r = import_data_export(conn, export)
    assert (r.added, r.merged) == (1, 4)
    assert len(stats.titles(conn)) == 4


def test_connect_reparses_season_labels_older_versions_did_not_know(tmp_path, monkeypatch):
    from pynetflix import db, importers
    from pynetflix.parsing import ParsedTitle

    path = tmp_path / "old.db"
    csv_file = tmp_path / "history.csv"
    csv_file.write_text("Title,Date\n"
                        "Star Trek: Discovery: Stagione 1: Lettere,2024-04-01\n"
                        "Dark: Stagione 2: Segreti,2024-04-02\n"
                        "Cosmos: Possible Worlds: Ladder to the Stars,2024-04-03\n", encoding="utf-8")

    def old_parse(raw):  # no known season marker: show, label, rest
        name, label, episode = raw.split(": ", 2)
        return ParsedTitle(name=name, kind="series", season_label=label, episode_title=episode)

    with monkeypatch.context() as m:
        m.setattr(importers, "parse_title", old_parse)
        old = db.connect(path)
        import_viewing_activity_csv(old, csv_file, "Valentin")
    with old:
        star_trek = db.find_title(old, "Star Trek", "series")
        old.execute("INSERT INTO availability_log VALUES (?, '2024-04-05', 'IT', 1)", (star_trek,))
        old.execute("PRAGMA user_version = 3")
    old.close()

    conn = db.connect(path)
    assert {(h["title"], h["season_number"], h["episode_title"]) for h in stats.history(conn)} == {
        ("Star Trek: Discovery", 1, "Lettere"), ("Dark", 2, "Segreti"), ("Cosmos", None, "Ladder to the Stars")}
    assert len(stats.titles(conn)) == 3  # the made-up "Star Trek" is gone
    r = import_viewing_activity_csv(conn, csv_file, "Valentin")
    assert (r.added, r.merged) == (0, 3)


class _Resp:
    def __init__(self, status_code, headers=None, body=None):
        self.status_code, self.headers, self._body = status_code, headers or {}, body or {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class _Session:
    def __init__(self, responses):
        self.headers, self.responses = {}, list(responses)

    def get(self, url, **kw):
        return self.responses.pop(0)


@pytest.mark.parametrize("header", ["2", "1.5", "Wed, 21 Oct 2015 07:28:00 GMT", "soon", "nan", None])
def test_tmdb_retries_429_whatever_the_retry_after_header_says(monkeypatch, header):
    from pynetflix import tmdb as tmdb_mod
    sleeps = []
    monkeypatch.setattr(tmdb_mod.time, "sleep", sleeps.append)
    headers = {"Retry-After": header} if header is not None else {}
    client = tmdb_mod.TMDB("k" * 32, session=_Session([
        _Resp(429, headers), _Resp(200, body={"results": [{"id": 7}]})]))
    assert client.search("Dark", "series") == {"id": 7}
    assert len(sleeps) == 1 and 0 <= sleeps[0] <= tmdb_mod.MAX_RETRY_WAIT


def test_retry_after_seconds():
    from pynetflix.tmdb import MAX_RETRY_WAIT, retry_after_seconds
    assert retry_after_seconds("3", 1) == 3
    assert retry_after_seconds("0.5", 1) == 0.5
    assert retry_after_seconds("garbage", 4) == 4
    assert retry_after_seconds(None, 2) == 2
    assert retry_after_seconds("-5", 2) == 0
    assert retry_after_seconds("86400", 2) == MAX_RETRY_WAIT
    soon = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=10), usegmt=True)
    assert 8 <= retry_after_seconds(soon, 1) <= 10
    assert retry_after_seconds("Wed, 21 Oct 2015 07:28:00 GMT", 1) == 0  # already past


def test_tmdb_gives_up_after_repeated_429_with_a_request_error(monkeypatch):
    """Enrich and check-availability only skip titles on RequestException, so this must be one."""
    from pynetflix import tmdb as tmdb_mod
    monkeypatch.setattr(tmdb_mod.time, "sleep", lambda s: None)
    client = tmdb_mod.TMDB("k" * 32, session=_Session([_Resp(429, {"Retry-After": "x"})] * 4))
    with pytest.raises(requests.RequestException):
        client.search("Dark", "series")


def test_check_leaving_drops_a_withdrawn_notice(conn, monkeypatch):
    from types import SimpleNamespace

    from pynetflix import db, sync
    from pynetflix.availability import leaving_soon

    import_viewing_activity_csv(conn, FIXTURES / "NetflixViewingHistory.csv", "Valentin")
    ids = {}
    for i, name in enumerate(["dark", "the irishman"], start=1):
        ids[name] = conn.execute("SELECT id FROM titles WHERE normalized_name = ?", (name,)).fetchone()[0]
        conn.execute("UPDATE titles SET netflix_id = ? WHERE id = ?", (i, ids[name]))
    record_leaving_notice(conn, ids["dark"], "2024-07-15")
    record_leaving_notice(conn, ids["the irishman"], "2024-07-20")
    conn.commit()
    monkeypatch.setattr(db, "today", lambda: "2024-07-01")

    class Page:
        """Title 1 (Dark) was renewed: its page loads without a notice. Title 2's page fails."""
        def goto(self, url):
            self.netflix_id = int(url.rsplit("/", 1)[1])
            return SimpleNamespace(ok=self.netflix_id == 1)

        def wait_for_load_state(self, state):
            pass

        def content(self):
            return "<html><body>Watch now</body></html>"

    assert sync._check_leaving(conn, Page(), limit=10) == 0
    # The renewed title stops showing as leaving; an error page is not taken as a renewal.
    assert [t["name"] for t in leaving_soon(conn)] == ["The Irishman"]

    # A past date is kept: it may still be the exact day the title left.
    record_leaving_notice(conn, ids["the irishman"], "2024-06-20")
    conn.commit()
    monkeypatch.setattr(Page, "goto", lambda self, url: SimpleNamespace(ok=True))
    sync._check_leaving(conn, Page(), limit=10)
    leaving = conn.execute("SELECT netflix_leaving_on FROM titles WHERE id = ?", (ids["the irishman"],))
    assert leaving.fetchone()[0] == "2024-06-20"


def test_check_leaving_skips_a_title_page_that_fails_to_load(conn):
    """One timed-out title page must not abort the sync (and the session refresh after it)."""
    from pynetflix import sync

    import_viewing_activity_csv(conn, FIXTURES / "NetflixViewingHistory.csv", "Valentin")
    ids = {}
    for i, name in enumerate(["dark", "the irishman"], start=1):
        ids[name] = conn.execute("SELECT id FROM titles WHERE normalized_name = ?", (name,)).fetchone()[0]
        conn.execute("UPDATE titles SET netflix_id = ? WHERE id = ?", (i, ids[name]))
    conn.commit()

    class Page:
        """Dark's page (title 1) times out; The Irishman's page shows a notice."""
        def goto(self, url):
            if url.endswith("/1"):
                raise TimeoutError("Timeout 30000ms exceeded")
            return None

        def wait_for_load_state(self, state):
            pass

        def content(self):
            return "<p>Last day to watch on Netflix: March 14, 2099</p>"

    result = sync.SyncResult()
    assert sync._check_leaving(conn, Page(), limit=10, result=result) == 1
    assert result.leaving_failed == 1
    leaving = dict(conn.execute("SELECT id, netflix_leaving_on FROM titles WHERE id IN (?, ?)",
                                (ids["dark"], ids["the irishman"])).fetchall())
    assert leaving == {ids["dark"]: None, ids["the irishman"]: "2099-03-14"}


def test_export_takes_device_and_country_from_the_first_session(conn, tmp_path):
    # Netflix lists newest sessions first: started on the TV at home, finished on a phone abroad.
    export = tmp_path / "ViewingActivity.csv"
    export.write_text(
        "Profile Name,Start Time,Duration,Attributes,Title,Supplemental Video Type,Device Type,"
        "Bookmark,Latest Bookmark,Country\n"
        "Ann,2024-03-15 21:00:00,00:20:00,,The Irishman,,iPhone,,,GB (United Kingdom)\n"
        "Ann,2024-03-15 19:00:00,01:30:00,,The Irishman,,Samsung TV,,,RO (Romania)\n"
    )
    r = import_data_export(conn, export, tz=timezone.utc)
    assert (r.added, r.merged) == (1, 0)
    row = conn.execute("SELECT watched_at, duration_seconds, device, country FROM viewings").fetchone()
    assert dict(row) == {"watched_at": "2024-03-15T19:00:00Z", "duration_seconds": 110 * 60,
                         "device": "Samsung TV", "country": "RO"}


def test_enrich_numbers_episodes_netflix_only_calls_episode_n(conn, tmp_path):
    csv = tmp_path / "h.csv"
    csv.write_text('Title,Date\n"Dark: Season 1: Episode 2","3/15/24"\n'
                   '"Dark: Season 1: Episode 9","3/16/24"\n'  # TMDB's season has no episode 9
                   '"Dark: Part 1: Episode 3","3/17/24"\n', encoding="utf-8")
    import_viewing_activity_csv(conn, csv, "Valentin")
    tmdb = FakeTMDB()
    assert enrich_titles(conn, tmdb, "RO").episodes_filled == 1
    numbers = {h["watched_on"]: h["episode_number"] for h in stats.history(conn)}
    assert numbers == {"2024-03-15": 2, "2024-03-16": None, "2024-03-17": None}


def test_enrich_prefers_the_episode_name_over_its_number(conn, tmp_path):
    csv = tmp_path / "h.csv"
    csv.write_text('Title,Date\n"Dark: Season 1: Episode 2","3/15/24"\n', encoding="utf-8")
    import_viewing_activity_csv(conn, csv, "Valentin")
    tmdb = FakeTMDB()
    tmdb.season = lambda tmdb_id, n: {"episodes": [{"episode_number": 2, "name": "Episode 1"},
                                                   {"episode_number": 3, "name": "Episode 2"}]}
    enrich_titles(conn, tmdb, "RO")
    assert stats.history(conn)[0]["episode_number"] == 3
