import asyncio
import csv
import io
import json
import zipfile
from datetime import date

import pytest
from conftest import FIXTURES, FakeTMDB
from fastapi.testclient import TestClient

from pynetflix import cli, db, stats
from pynetflix.api import create_app
from pynetflix.enrich import enrich_titles
from pynetflix.exporters import export_letterboxd
from pynetflix.importers import import_data_export, import_viewing_activity_csv
from pynetflix.report import render_wrapped
from pynetflix.stats import abandoned, wrapped
from pynetflix.sync import item_to_parsed


def _seeded(tmp_path):
    path = tmp_path / "api.db"
    conn = db.connect(path)
    import_data_export(conn, FIXTURES / "netflix-report.zip")
    enrich_titles(conn, FakeTMDB(available={"dark", "our planet"}), "RO")
    return path, conn


def test_rest_api(tmp_path):
    path, conn = _seeded(tmp_path)
    client = TestClient(create_app(str(path)))
    assert {p["name"] for p in client.get("/profiles").json()} == {"Valentin", "Kids"}
    hist = client.get("/profiles/Valentin/history").json()
    assert hist[0]["title"] == "Dark" and "removed_from_netflix" in hist[0]
    removed = client.get("/titles/removed").json()
    assert [t["name"] for t in removed] == ["The Irishman"]
    assert client.get("/wrapped", params={"year": 2024}).json()["titles"] == 3
    assert "Wrapped" in client.get("/wrapped.html", params={"year": 2024}).text
    month_page = client.get("/wrapped.html", params={"year": 2024, "month": 3, "profile": "Valentin"}).text
    assert "year=2024&amp;month=2&amp;profile=Valentin" in month_page
    assert "month=4" in month_page and "2024 in full" in month_page
    jan = client.get("/wrapped.html", params={"year": 2024, "month": 1}).text
    assert "year=2023&amp;month=12" in jan
    year_page = client.get("/wrapped.html", params={"year": 2024}).text
    assert "Previous year" in year_page and "year=2023" in year_page
    assert client.get("/titles/9999").status_code == 404
    st = client.get("/status").json()
    assert st["profiles"] == 2 and st["removed_from_netflix"] == 1 and st["not_enriched"] == 0


def test_cli_export_has_removed_column(tmp_path, monkeypatch):
    path, _ = _seeded(tmp_path)
    monkeypatch.setenv("PYNETFLIX_HOME", str(tmp_path))
    out = tmp_path / "history.csv"
    cli.main(["--db", str(path), "export", str(out)])
    rows = list(csv.DictReader(out.open()))
    irishman = [r for r in rows if r["title"] == "The Irishman"]
    assert irishman and all(r["removed_from_netflix"] for r in irishman)
    assert all(not r["removed_from_netflix"] for r in rows if r["title"] == "Dark")


def test_cli_export_json_and_api_csv(tmp_path):
    path, _ = _seeded(tmp_path)
    out = tmp_path / "history.json"
    cli.main(["--db", str(path), "export", str(out)])
    rows = json.loads(out.read_text())
    assert any(r["title"] == "The Irishman" and r["removed_from_netflix"] for r in rows)
    forced = tmp_path / "h.txt"
    cli.main(["--db", str(path), "export", str(forced), "--format", "json"])
    assert len(json.loads(forced.read_text())) == len(rows)

    resp = TestClient(create_app(str(path))).get("/export.csv", params={"profile": "Valentin"})
    assert resp.headers["content-type"].startswith("text/csv")
    csv_rows = list(csv.DictReader(io.StringIO(resp.text)))
    assert csv_rows and {r["profile"] for r in csv_rows} == {"Valentin"}
    assert "removed_from_netflix" in csv_rows[0]


def test_cli_export_filters_like_history(tmp_path):
    path, _ = _seeded(tmp_path)
    out = tmp_path / "slice.json"
    cli.main(["--db", str(path), "export", str(out), "--since", "2024-02-02", "--until", "2024-03-31"])
    rows = json.loads(out.read_text())
    assert rows and all("2024-02-02" <= r["watched_on"] <= "2024-03-31" for r in rows)
    assert {r["title"] for r in rows} == {"The Irishman", "Dark"}
    cli.main(["--db", str(path), "export", str(out), "--kind", "movie", "--profile", "Valentin"])
    rows = json.loads(out.read_text())
    assert [(r["profile"], r["title"]) for r in rows] == [("Valentin", "The Irishman")]


def test_letterboxd_and_report(tmp_path):
    _, conn = _seeded(tmp_path)
    out = tmp_path / "lb.csv"
    assert export_letterboxd(conn, out, profile="Kids") == 1
    assert "The Irishman,2019,398978,2024-02-02,false" in out.read_text()
    html = render_wrapped(wrapped(conn, year=2024))
    assert "<title>Netflix Wrapped</title>" in html and "The Irishman" in html


def test_letterboxd_exports_each_watch_and_flags_rewatches(tmp_path):
    _, conn = _seeded(tmp_path)
    valentin = db.get_or_create_profile(conn, "Valentin")
    irishman = conn.execute("SELECT id FROM titles WHERE name = 'The Irishman'").fetchone()["id"]
    parsed = item_to_parsed({"title": "The Irishman", "date": 0})[0]
    with conn:
        db.upsert_viewing(conn, profile_id=valentin, title_id=irishman, parsed=parsed,
                          raw_title="The Irishman", watched_on="2024-06-01", source="csv")
    out = tmp_path / "lb.csv"
    assert export_letterboxd(conn, out, profile="Valentin") == 2
    rows = list(csv.DictReader(out.open()))
    assert [(r["WatchedDate"], r["Rewatch"]) for r in rows] == [("2024-02-01", "false"), ("2024-06-01", "true")]
    # Without a profile, every profile's watches end up in the one diary.
    assert export_letterboxd(conn, out) == 3


def test_mcp_server_tools(tmp_path):
    from pynetflix.mcp_server import build_server
    path, _ = _seeded(tmp_path)
    server = build_server(str(path))
    names = {t.name for t in asyncio.run(server.list_tools())}
    assert {"viewing_history", "removed_from_netflix", "wrapped", "abandoned_shows"} <= names


def test_sync_item_mapping():
    episode = {"title": "Dark: Season 1: Secrets", "seriesTitle": "Dark", "series": 80100172,
               "seasonDescriptor": "Season 1", "episodeTitle": "Secrets", "movieID": 80083977,
               "date": 1710532860000, "duration": 3060}
    parsed, nid = item_to_parsed(episode)
    assert (parsed.name, parsed.kind, parsed.season_number, parsed.episode_title, nid) == \
        ("Dark", "series", 1, "Secrets", 80100172)
    parsed, nid = item_to_parsed({"title": "The Irishman", "movieID": 80175798})
    assert (parsed.kind, nid) == ("movie", 80175798)


def test_search_names_cast_and_genres(tmp_path):
    path, conn = _seeded(tmp_path)
    conn.execute("UPDATE titles SET cast_members = ? WHERE normalized_name = 'dark'",
                 (json.dumps(["Louis Hofmann", "Lisa Vicari"]),))
    conn.commit()
    from pynetflix import stats
    assert [t["name"] for t in stats.search(conn, "irish")] == ["The Irishman"]
    assert [t["name"] for t in stats.search(conn, "hofmann")] == ["Dark"]
    assert "Dark" in [t["name"] for t in stats.search(conn, "MYSTERY")]
    assert [t["name"] for t in stats.search(conn, "drama mystery")] == ["Dark"]
    assert stats.search(conn, "100%") == [] and stats.search(conn, "  ") == []
    client = TestClient(create_app(str(path)))
    assert [t["name"] for t in client.get("/search", params={"q": "lisa vicari"}).json()] == ["Dark"]
    assert client.get("/search").status_code == 422


def test_search_ignores_case_and_accents(conn, tmp_path):
    path = tmp_path / "history.csv"
    path.write_text('Title,Date\n"Élite: Season 1: Bienvenidos","3/20/24"\n'
                    '"Dark: Season 1: Déjà vu","3/21/24"\n"鬼滅の刃","3/22/24"\n', encoding="utf-8")
    import_viewing_activity_csv(conn, path, "Valentin")
    conn.execute("UPDATE titles SET cast_members = ?, genres = ? WHERE name = 'Élite'",
                 (json.dumps(["Penélope Cruz", "Itzan Escamilla"]), json.dumps(["Drama"])))

    def found(query):
        return [t["name"] for t in stats.search(conn, query)]

    for query in ("Élite", "élite", "ELITE", "E\u0301lite", "Penélope", "penelope CRUZ", "elite drama"):
        assert found(query) == ["Élite"], query
    assert found("鬼滅") == ["鬼滅の刃"]
    # The cast is stored as JSON; its escapes and punctuation are not part of anyone's name.
    assert found("u00e9") == [] and found('"') == []

    assert [h["title"] for h in stats.history(conn, search="elite")] == ["Élite"]
    assert [h["title"] for h in stats.history(conn, search="DEJA VU")] == ["Dark"]
    assert stats.history_count(conn, search="déjà") == 1


def test_api_total_count_header(tmp_path):
    path, conn = _seeded(tmp_path)
    client = TestClient(create_app(str(path)))
    everything = client.get("/history", params={"limit": 1000}).json()
    page = client.get("/history", params={"limit": 1, "offset": 1})
    assert len(page.json()) == 1
    assert int(page.headers["x-total-count"]) == len(everything) > 1
    mine = client.get("/profiles/Valentin/history", params={"limit": 1})
    assert int(mine.headers["x-total-count"]) == len(
        client.get("/history", params={"profile": "Valentin", "limit": 1000}).json())
    filtered = client.get("/history", params={"kind": "movie", "limit": 1})
    assert int(filtered.headers["x-total-count"]) == len(
        client.get("/history", params={"kind": "movie", "limit": 1000}).json())
    all_titles = client.get("/titles", params={"limit": 2000}).json()
    titles = client.get("/titles", params={"limit": 1})
    assert int(titles.headers["x-total-count"]) == len(all_titles)
    removed = client.get("/titles", params={"status": "removed", "limit": 1})
    assert int(removed.headers["x-total-count"]) == 1


def test_api_rejects_unbounded_paging_and_escapes_like(tmp_path):
    path, _ = _seeded(tmp_path)
    client = TestClient(create_app(str(path)))
    # SQLite treats LIMIT -1 as "no limit", which would bypass the page-size cap.
    for url in ("/history?limit=-1", "/history?limit=0", "/history?offset=-1",
                "/titles?limit=-1", "/search?q=dark&limit=-1", "/profiles/Valentin/history?limit=-1"):
        assert client.get(url).status_code == 422, url
    # % and _ in a history search are literal characters, not wildcards.
    assert client.get("/history", params={"q": "%"}).json() == []
    assert client.get("/history", params={"q": "D_rk"}).json() == []
    assert client.get("/history", params={"q": "dark"}).json()


def test_wrapped_rejects_out_of_range_periods(tmp_path):
    path, conn = _seeded(tmp_path)
    # The last year and month the calendar has still work: their period ends on 9999-12-31.
    assert wrapped(conn, year=9999)["period"] == {"from": "9999-01-01", "to": "9999-12-31"}
    assert wrapped(conn, year=9999, month=12)["period"] == {"from": "9999-12-01", "to": "9999-12-31"}
    assert wrapped(conn, year=2024, month=2)["period"]["to"] == "2024-02-29"
    # Year 0 used to be read as "this year"; it is invalid like any other out-of-range value.
    for bad in [{"year": 0}, {"year": -1}, {"year": 10000}, {"year": 2024, "month": 13}, {"year": 2024, "month": 0}]:
        with pytest.raises(ValueError):
            wrapped(conn, **bad)

    client = TestClient(create_app(str(path)))
    assert client.get("/wrapped", params={"year": 9999}).status_code == 200
    for q in [{"year": 0}, {"year": 10000}, {"year": 2024, "month": 13}]:
        assert client.get("/wrapped", params=q).status_code == 422
        assert client.get("/wrapped.html", params=q).status_code == 422
    # No "previous" link out of year 1, where the calendar starts.
    first = client.get("/wrapped.html", params={"year": 1, "month": 1}).text
    assert "year=0" not in first and "month=2" in first

    for argv in (["--year", "0"], ["--month", "13"]):
        with pytest.raises(SystemExit) as exc:
            cli.main(["--db", str(path), "wrapped", *argv])
        assert exc.value.code != 0


def test_abandoned_rejects_negative_and_handles_huge_idle_days(tmp_path):
    path, conn = _seeded(tmp_path)
    # A negative idle window put the cutoff in the future, listing every series as abandoned.
    with pytest.raises(ValueError):
        abandoned(conn, idle_days=-1)
    assert [a["title"] for a in abandoned(conn, idle_days=0)] == ["Dark", "Our Planet"]
    # A window reaching back past year 1 used to crash with OverflowError: now every show is recent.
    for days in (10**6, 10**12):
        assert abandoned(conn, idle_days=days) == []

    client = TestClient(create_app(str(path)))
    assert client.get("/abandoned", params={"idle_days": -1}).status_code == 422
    assert client.get("/abandoned", params={"idle_days": 10**6}).status_code == 200
    with pytest.raises(SystemExit) as exc:
        cli.main(["--db", str(path), "abandoned", "--idle-days", "-5"])
    assert exc.value.code != 0

def test_cli_import_reports_bad_files_without_a_traceback(tmp_path):
    path = tmp_path / "db.sqlite"
    bad_dates = tmp_path / "NetflixViewingHistory.csv"
    bad_dates.write_text("Title,Date\nDark: Season 1: Secrets,yesterday\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        cli.main(["--db", str(path), "import", str(bad_dates), "--profile", "Valentin"])
    assert "Import failed: Could not recognise date format" in str(exc.value)
    assert "--date-format" in str(exc.value)

    no_activity = tmp_path / "export.zip"
    with zipfile.ZipFile(no_activity, "w") as zf:
        zf.writestr("CONTENT_INTERACTION/Ratings.csv", "Profile Name,Title Name,Thumbs Value\n")
    with pytest.raises(SystemExit) as exc:
        cli.main(["--db", str(path), "import", str(no_activity)])
    assert str(exc.value) == "Import failed: No ViewingActivity.csv found in the export"

    with pytest.raises(SystemExit, match="pass --profile NAME"):
        cli.main(["--db", str(path), "import", str(bad_dates)])


def test_cli_reports_unwritable_output_files_without_a_traceback(tmp_path):
    # A typo in the folder, or pointing at a directory, used to end in a FileNotFoundError /
    # IsADirectoryError traceback from export, letterboxd and wrapped --html.
    path, _ = _seeded(tmp_path)
    missing = tmp_path / "no-such-folder" / "out.csv"
    for args in (["export", str(missing)], ["export", str(missing), "--format", "json"],
                 ["letterboxd", str(missing)], ["wrapped", "--year", "2024", "--html", str(missing)]):
        with pytest.raises(SystemExit) as exc:
            cli.main(["--db", str(path), *args])
        assert str(exc.value) == f"Could not write {missing}: No such file or directory", args
    with pytest.raises(SystemExit) as exc:
        cli.main(["--db", str(path), "export", str(tmp_path)])
    assert str(exc.value).startswith(f"Could not write {tmp_path}: ")
    assert not missing.parent.exists()


def test_history_date_filters_are_validated(tmp_path, monkeypatch, capsys):
    # watched_on is compared as text: "2024-3-1" or "2024-03" would silently match the wrong days.
    path, conn = _seeded(tmp_path)
    monkeypatch.setenv("PYNETFLIX_HOME", str(tmp_path))
    assert stats.iso_day("2024-03-01") == "2024-03-01"
    assert stats.iso_day(date(2024, 3, 1)) == "2024-03-01"
    assert stats.iso_day(None) is None
    for bad in ["2024-3-1", "2024-03", "2024-02-30", "yesterday"]:
        with pytest.raises(ValueError, match="since must be a date"):
            stats.history(conn, since=bad)
    full = stats.history(conn, limit=1000)
    march = stats.history(conn, since=date(2024, 3, 1), until="2024-03-31", limit=1000)
    assert march and march == [r for r in full if "2024-03-01" <= r["watched_on"] <= "2024-03-31"]
    assert len(march) < len(full)

    client = TestClient(create_app(str(path)))
    assert client.get("/history", params={"since": "2024-3-1"}).status_code == 422
    assert client.get("/export.csv", params={"until": "2024-03"}).status_code == 422
    resp = client.get("/history", params={"since": "2024-03-01", "until": "2024-03-31"})
    assert resp.status_code == 200 and len(resp.json()) == len(march)
    assert resp.headers["X-Total-Count"] == str(len(march))

    with pytest.raises(SystemExit):
        cli.main(["--db", str(path), "export", str(tmp_path / "x.csv"), "--since", "2024-3-1"])
    assert "expected a date like 2025-01-31" in capsys.readouterr().err
    assert not (tmp_path / "x.csv").exists()


def test_limits_below_one_are_rejected(tmp_path, capsys):
    # SQLite reads LIMIT -1 as "no limit" and enrich read --limit 0 the same way, so a bad
    # count silently did everything instead of failing.
    path, conn = _seeded(tmp_path)
    for argv in (["history", "--limit", "-1"], ["history", "--limit", "0"], ["search", "Dark", "--limit", "-1"],
                 ["enrich", "--limit", "0"], ["sync", "--check-leaving", "-1"], ["history", "--limit", "x"]):
        with pytest.raises(SystemExit) as exc:
            cli.main(["--db", str(path), *argv])
        assert exc.value.code == 2, argv  # argparse usage error, before any work is done
    assert "must be 1 or more, got -1" in capsys.readouterr().err

    fresh = db.connect(tmp_path / "fresh.db")
    import_data_export(fresh, FIXTURES / "netflix-report.zip")
    for bad in (0, -1):
        with pytest.raises(ValueError, match="limit must be 1 or more"):
            enrich_titles(fresh, FakeTMDB(), "RO", limit=bad)
    assert fresh.execute("SELECT COUNT(*) FROM titles WHERE enriched_at IS NOT NULL").fetchone()[0] == 0
    r = enrich_titles(fresh, FakeTMDB(), "RO", limit=1)
    assert r.enriched + r.not_found == 1

    from pynetflix.sync import sync
    with pytest.raises(ValueError, match="check_leaving must be 0 or more"):
        sync(conn, tmp_path / "no-session.json", check_leaving=-1)


def test_cli_imports_ratings_and_my_list_from_an_unzipped_export(tmp_path, capsys):
    # These used to be read as a Viewing Activity CSV: --profile was demanded, and with it
    # nothing was imported because those files have no "Title" column.
    path = tmp_path / "db.sqlite"
    ratings = tmp_path / "Ratings.csv"
    ratings.write_text("Profile Name,Title Name,Thumbs Value,Event Utc Ts\n"
                       "Valentin,Dark,3,2024-01-05 10:00:00\n", encoding="utf-8")
    my_list = tmp_path / "MyList.csv"
    my_list.write_text("Profile Name,Title Name,Country,Utc Title Add Date\n"
                       "Valentin,Our Planet,RO,2024-02-06 11:00:00\n", encoding="utf-8")
    cli.main(["--db", str(path), "import", str(ratings)])
    cli.main(["--db", str(path), "import", str(my_list)])
    out = capsys.readouterr().out
    assert "1 ratings imported" in out and "1 My List entries imported" in out
    conn = db.connect(path)
    assert [(r["title"], r["rating"]) for r in stats.ratings(conn)] == [("Dark", 2)]
    assert [r["title"] for r in stats.my_list(conn)] == ["Our Planet"]
    assert conn.execute("SELECT COUNT(*) FROM viewings").fetchone()[0] == 0


def test_cli_imports_renamed_data_export_files(tmp_path, capsys):
    # A second download is saved as "ViewingActivity (1).csv". It used to be read as a Viewing
    # Activity CSV: --profile was demanded, then the import failed on an unrecognised date format.
    path = tmp_path / "db.sqlite"
    viewings = tmp_path / "ViewingActivity (1).csv"
    viewings.write_bytes((FIXTURES / "ViewingActivity.csv").read_bytes())
    ratings = tmp_path / "Ratings (1).csv"
    ratings.write_text("Profile Name,Title Name,Thumbs Value,Event Utc Ts\n"
                       "Valentin,Dark,3,2024-01-05 10:00:00\n", encoding="utf-8")
    my_list = tmp_path / "my list.CSV"
    my_list.write_text("Profile Name,Title Name,Country,Utc Title Add Date\n"
                       "Valentin,Our Planet,RO,2024-02-06 11:00:00\n", encoding="utf-8")
    for f in (viewings, ratings, my_list):
        cli.main(["--db", str(path), "import", str(f)])
    out = capsys.readouterr().out
    expected = import_data_export(db.connect(tmp_path / "ref.sqlite"), FIXTURES / "ViewingActivity.csv")
    assert f"{expected.added} new viewings" in out and expected.added > 0
    assert "1 ratings imported" in out and "1 My List entries imported" in out
    conn = db.connect(path)
    assert {p["name"] for p in stats.profiles(conn)} == expected.profiles
    assert [r["title"] for r in stats.my_list(conn)] == ["Our Planet"]

    # A plain Viewing Activity CSV, whatever it is called, still needs --profile.
    plain = tmp_path / "ViewingActivity (2).csv"
    plain.write_bytes((FIXTURES / "NetflixViewingHistory.csv").read_bytes())
    with pytest.raises(SystemExit) as exc:
        cli.main(["--db", str(path), "import", str(plain)])
    assert "pass --profile NAME" in str(exc.value)


def test_cli_imports_an_unzipped_data_export_folder(tmp_path, capsys):
    # Unzipping the export is often automatic (macOS does it on download). The folder used to be
    # treated as a Viewing Activity CSV: --profile was demanded, then open() failed on a directory.
    with zipfile.ZipFile(FIXTURES / "netflix-report.zip") as zf:
        zf.extractall(tmp_path)
    folder = tmp_path / "netflix-report"
    (folder / "CONTENT_INTERACTION" / "MyList.csv").write_text(
        "Profile Name,Title Name,Country,Utc Title Add Date\n"
        "Valentin,Our Planet,RO,2024-02-06 11:00:00\n", encoding="utf-8")
    path = tmp_path / "db.sqlite"
    cli.main(["--db", str(path), "import", str(folder)])
    out = capsys.readouterr().out
    assert "1 My List entries imported" in out and "ratings imported" in out

    from_zip = db.connect(tmp_path / "zip.sqlite")
    expected = import_data_export(from_zip, FIXTURES / "netflix-report.zip")
    assert f"{expected.added} new viewings" in out
    conn = db.connect(path)
    assert conn.execute("SELECT COUNT(*) FROM viewings").fetchone()[0] == expected.added > 0
    assert [r["title"] for r in stats.my_list(conn)] == ["Our Planet"]

    empty = tmp_path / "Downloads"
    empty.mkdir()
    with pytest.raises(SystemExit) as exc:
        cli.main(["--db", str(path), "import", str(empty)])
    assert str(exc.value) == "Import failed: No ViewingActivity.csv found in the export"


def test_resolve_profile_ignores_case_and_rejects_unknown_names(conn):
    with pytest.raises(stats.UnknownProfile, match="none imported yet"):
        stats.resolve_profile(conn, "Valentin")
    for name in ("Valentin", "Kids", "KIDS"):
        db.get_or_create_profile(conn, name)
    assert stats.resolve_profile(conn, "vaLENtin") == "Valentin"
    assert stats.resolve_profile(conn, "KIDS") == "KIDS"  # an exact match wins
    assert stats.resolve_profile(conn, None) is None and stats.resolve_profile(conn, "") is None
    for name in ("Valentn", "kids"):  # a typo, and a name that could be either of two
        with pytest.raises(stats.UnknownProfile, match="Profiles: KIDS, Kids, Valentin"):
            stats.resolve_profile(conn, name)


def test_cli_profile_names(tmp_path, capsys):
    # A typo or different case used to look like "nothing watched", and wrote empty export files.
    path, _ = _seeded(tmp_path)
    cli.main(["--db", str(path), "history", "--profile", "valentin"])
    assert {r["profile"] for r in json.loads(capsys.readouterr().out)} == {"Valentin"}
    out = tmp_path / "out.csv"
    for args in (["history"], ["export", str(out)], ["letterboxd", str(out)], ["wrapped"], ["abandoned"],
                 ["removed"], ["ratings"], ["my-list"]):
        with pytest.raises(SystemExit, match="No profile named 'Valentn'. Profiles: Kids, Valentin"):
            cli.main(["--db", str(path), *args, "--profile", "Valentn"])
    assert not out.exists()
    # import still creates the profile it is given.
    new = tmp_path / "new.csv"
    new.write_text("Title,Date\nThe Irishman,1/2/24\n")
    cli.main(["--db", str(path), "import", str(new), "--profile", "Guest"])
    assert "Guest" in {p["name"] for p in stats.profiles(db.connect(path))}


def test_api_profile_names(tmp_path):
    path, _ = _seeded(tmp_path)
    client = TestClient(create_app(str(path)))
    for url in ("/history", "/profiles/valentin/history"):
        rows = client.get(url, params={"profile": "valentin"}).json()
        assert rows and {r["profile"] for r in rows} == {"Valentin"}
    for url in ("/history", "/export.csv", "/ratings", "/my-list", "/titles/removed", "/wrapped",
                "/wrapped.html", "/abandoned", "/profiles/Nobody/history"):
        resp = client.get(url, params={"profile": "Nobody"})
        assert resp.status_code == 404 and "Profiles: Kids, Valentin" in resp.json()["detail"], url
    params = client.get("/openapi.json").json()["paths"]["/history"]["get"]["parameters"]
    assert any(p["name"] == "profile" and p["in"] == "query" and not p["required"] for p in params)


def test_mcp_profile_names(tmp_path):
    from pynetflix.mcp_server import build_server
    path, _ = _seeded(tmp_path)
    server = build_server(str(path))
    assert "Valentin" in str(asyncio.run(server.call_tool("viewing_history", {"profile": "valentin"})))
    with pytest.raises(Exception, match="No profile named 'Nobody'. Profiles: Kids, Valentin"):
        asyncio.run(server.call_tool("wrapped", {"profile": "Nobody"}))


@pytest.mark.parametrize("tool, args, message", [
    ("viewing_history", {"since": "last week"}, "since must be a date like 2025-01-31, not 'last week'"),
    ("viewing_history", {"until": "2024-3-1"}, "until must be a date like 2025-01-31, not '2024-3-1'"),
    ("viewing_history", {"kind": "show"}, "'movie' or 'series'"),
    ("ratings", {"rating": 5}, "-1, 1 or 2"),
    ("wrapped", {"year": 2024, "month": 13}, "month must be between 1 and 12, not 13"),
    ("wrapped", {"year": 0}, "year must be between 1 and 9999, not 0"),
    ("abandoned_shows", {"idle_days": -1}, "idle_days must be 0 or more, not -1"),
])
def test_mcp_bad_arguments_are_explained(tmp_path, tool, args, message):
    from pynetflix.mcp_server import ToolError, build_server
    path, _ = _seeded(tmp_path)
    server = build_server(str(path))
    # A ToolError is the only exception whose text the SDK passes on to the assistant.
    with pytest.raises(ToolError) as e:
        asyncio.run(server.call_tool(tool, args))
    assert message in str(e.value)


def test_mcp_valid_filters_still_work(tmp_path):
    from pynetflix.mcp_server import build_server
    path, _ = _seeded(tmp_path)
    server = build_server(str(path))
    for tool, args in [("viewing_history", {"since": "2024-01-01", "kind": "series"}),
                       ("viewing_history", {"kind": None}), ("ratings", {"rating": -1}),
                       ("wrapped", {"year": 2024, "month": 4}), ("abandoned_shows", {"idle_days": 0})]:
        asyncio.run(server.call_tool(tool, args))
