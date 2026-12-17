import json

import pytest
from conftest import FIXTURES, FakeTMDB

from pynetflix import exporters
from pynetflix.enrich import enrich_titles
from pynetflix.exporters import Trakt
from pynetflix.importers import import_data_export


class FakeResponse:
    def __init__(self, status_code=200, body=None, headers=None):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.headers = headers or {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeSession:
    """Records requests and replays queued responses (a default response when the queue is empty)."""

    def __init__(self, responses=None, default=None):
        self.headers = {}
        self.calls = []
        self.responses = list(responses or [])
        self.default = default or FakeResponse()

    def post(self, url, json=None, **kw):
        self.calls.append((url, json))
        return self.responses.pop(0) if self.responses else self.default


def make_trakt(tmp_path, session, token=True):
    t = Trakt("cid", "secret", tmp_path / "trakt_token.json")
    t.session = session
    if token:
        t.token_path.write_text(json.dumps({"access_token": "tok"}))
    return t


def enriched(conn):
    import_data_export(conn, FIXTURES / "netflix-report.zip")
    enrich_titles(conn, FakeTMDB(), "RO")


def test_push_requires_login(conn, tmp_path):
    t = make_trakt(tmp_path, FakeSession(), token=False)
    with pytest.raises(RuntimeError, match="trakt login"):
        t.push_history(conn)


def test_push_history_payload(conn, tmp_path):
    enriched(conn)
    session = FakeSession(default=FakeResponse(body={"added": {"movies": 1, "episodes": 3}}))
    result = make_trakt(tmp_path, session).push_history(conn)

    assert session.headers["Authorization"] == "Bearer tok"
    assert len(session.calls) == 1
    url, payload = session.calls[0]
    assert url == f"{exporters.TRAKT_API}/sync/history"
    assert all(m["ids"]["tmdb"] and m["watched_at"] for m in payload["movies"])
    for show in payload["shows"]:
        for season in show["seasons"]:
            assert season["number"] and all(e["number"] for e in season["episodes"])
    assert payload["movies"] or payload["shows"]
    assert result["movies"] == 1 and result["episodes"] == 3


def test_push_history_batches(conn, tmp_path):
    enriched(conn)
    session = FakeSession(default=FakeResponse(body={"added": {"movies": 1, "episodes": 1}}))
    result = make_trakt(tmp_path, session).push_history(conn, batch=1)
    assert len(session.calls) > 1
    assert all(len(p["movies"]) <= 1 and len(p["shows"]) <= 1 for _, p in session.calls)
    assert result["movies"] == len(session.calls)


def test_push_history_since_filters_everything(conn, tmp_path):
    enriched(conn)
    session = FakeSession()
    result = make_trakt(tmp_path, session).push_history(conn, since="2999-01-01")
    assert session.calls == []
    assert result["movies"] == 0 and result["episodes"] == 0


def test_push_history_http_error(conn, tmp_path):
    enriched(conn)
    session = FakeSession(default=FakeResponse(status_code=500))
    with pytest.raises(RuntimeError):
        make_trakt(tmp_path, session).push_history(conn)


def test_push_history_waits_out_rate_limit(conn, tmp_path, monkeypatch):
    enriched(conn)
    sleeps = []
    monkeypatch.setattr(exporters.time, "sleep", sleeps.append)
    ok = FakeResponse(body={"added": {"movies": 1, "episodes": 0}})
    session = FakeSession(responses=[ok, FakeResponse(status_code=429, headers={"Retry-After": "1"}),
                                     FakeResponse(status_code=429, headers={"Retry-After": "bogus"})],
                          default=ok)
    result = make_trakt(tmp_path, session).push_history(conn, batch=1)
    assert sleeps == [1.0, 2.0]  # Retry-After honoured; unreadable value falls back to backoff
    assert session.calls[1] == session.calls[2] == session.calls[3]  # same batch re-sent
    assert result["movies"] == len(session.calls) - 2  # nothing lost or counted twice


def test_push_history_gives_up_on_persistent_rate_limit(conn, tmp_path, monkeypatch):
    enriched(conn)
    monkeypatch.setattr(exporters.time, "sleep", lambda s: None)
    session = FakeSession(default=FakeResponse(status_code=429))
    with pytest.raises(RuntimeError, match="429"):
        make_trakt(tmp_path, session).push_history(conn)
    assert len(session.calls) == exporters.RATE_LIMIT_RETRIES + 1


def test_login_device_flow(tmp_path, monkeypatch):
    monkeypatch.setattr(exporters.time, "sleep", lambda s: None)
    session = FakeSession(responses=[
        FakeResponse(body={"verification_url": "https://trakt.tv/activate", "user_code": "ABCD",
                           "device_code": "dev", "expires_in": 600, "interval": 1}),
        FakeResponse(status_code=400),  # still pending
        FakeResponse(body={"access_token": "newtok"}),
    ])
    t = make_trakt(tmp_path, session, token=False)
    messages = []
    t.login(prompt=messages.append)
    assert "ABCD" in messages[0]
    assert json.loads(t.token_path.read_text())["access_token"] == "newtok"
    assert oct(t.token_path.stat().st_mode & 0o777) == "0o600"


def test_login_times_out(tmp_path, monkeypatch):
    monkeypatch.setattr(exporters.time, "sleep", lambda s: None)
    session = FakeSession(responses=[FakeResponse(body={
        "verification_url": "u", "user_code": "X", "device_code": "d", "expires_in": -1, "interval": 1})])
    with pytest.raises(TimeoutError):
        make_trakt(tmp_path, session, token=False).login(prompt=lambda m: None)


def write_token(t, **token):
    t.token_path.write_text(json.dumps({"access_token": "old", "refresh_token": "ref", **token}))


def test_push_refreshes_expired_token(conn, tmp_path, monkeypatch):
    enriched(conn)
    monkeypatch.setattr(exporters.time, "time", lambda: 1_000_000)
    session = FakeSession(responses=[FakeResponse(body={
        "access_token": "fresh", "refresh_token": "ref2", "created_at": 1_000_000, "expires_in": 86400})])
    t = make_trakt(tmp_path, session, token=False)
    write_token(t, created_at=1_000_000 - 86400, expires_in=86400)
    t.token_path.chmod(0o644)  # a token file left world-readable must not stay that way
    t.push_history(conn)

    url, body = session.calls[0]
    assert url == f"{exporters.TRAKT_API}/oauth/token"
    assert body["grant_type"] == "refresh_token" and body["refresh_token"] == "ref"
    assert body["client_id"] == "cid" and body["client_secret"] == "secret"
    assert session.calls[1][0] == f"{exporters.TRAKT_API}/sync/history"
    assert session.headers["Authorization"] == "Bearer fresh"
    saved = json.loads(t.token_path.read_text())
    assert saved["access_token"] == "fresh" and saved["refresh_token"] == "ref2"
    assert oct(t.token_path.stat().st_mode & 0o777) == "0o600"


def test_push_keeps_valid_token(conn, tmp_path, monkeypatch):
    enriched(conn)
    monkeypatch.setattr(exporters.time, "time", lambda: 1_000_000)
    session = FakeSession()
    t = make_trakt(tmp_path, session, token=False)
    write_token(t, created_at=1_000_000 - 60, expires_in=86400)
    t.push_history(conn)
    assert all(url.endswith("/sync/history") for url, _ in session.calls)
    assert session.headers["Authorization"] == "Bearer old"


def test_push_asks_for_login_when_refresh_rejected(conn, tmp_path, monkeypatch):
    enriched(conn)
    monkeypatch.setattr(exporters.time, "time", lambda: 1_000_000)
    session = FakeSession(responses=[FakeResponse(status_code=401)])
    t = make_trakt(tmp_path, session, token=False)
    write_token(t, created_at=0, expires_in=86400)
    with pytest.raises(RuntimeError, match="trakt login"):
        t.push_history(conn)
    assert len(session.calls) == 1


def test_push_refreshes_revoked_token_and_resends(conn, tmp_path, monkeypatch):
    # Token not expired by its recorded lifetime, but Trakt rejects it (revoked on trakt.tv).
    enriched(conn)
    monkeypatch.setattr(exporters.time, "time", lambda: 1_000_000)
    ok = FakeResponse(body={"added": {"movies": 1, "episodes": 2}})
    session = FakeSession(responses=[
        FakeResponse(status_code=401),
        FakeResponse(body={"access_token": "fresh", "refresh_token": "ref2",
                           "created_at": 1_000_000, "expires_in": 86400}),
    ], default=ok)
    t = make_trakt(tmp_path, session, token=False)
    write_token(t, created_at=1_000_000 - 60, expires_in=86400)
    result = t.push_history(conn)

    urls = [url for url, _ in session.calls]
    assert urls == [f"{exporters.TRAKT_API}/sync/history", f"{exporters.TRAKT_API}/oauth/token",
                    f"{exporters.TRAKT_API}/sync/history"]
    assert session.calls[0][1] == session.calls[2][1]  # the rejected batch is sent again
    assert session.headers["Authorization"] == "Bearer fresh"
    assert json.loads(t.token_path.read_text())["access_token"] == "fresh"
    assert result["movies"] == 1 and result["episodes"] == 2


def test_push_asks_for_login_when_token_rejected_without_refresh_token(conn, tmp_path):
    enriched(conn)
    session = FakeSession(default=FakeResponse(status_code=401))
    with pytest.raises(RuntimeError, match="trakt login"):
        make_trakt(tmp_path, session).push_history(conn)
    assert len(session.calls) == 1


def test_push_refreshes_only_once_when_still_rejected(conn, tmp_path, monkeypatch):
    enriched(conn)
    monkeypatch.setattr(exporters.time, "time", lambda: 1_000_000)
    session = FakeSession(responses=[
        FakeResponse(status_code=401),
        FakeResponse(body={"access_token": "fresh", "refresh_token": "ref2"}),
    ], default=FakeResponse(status_code=401))
    t = make_trakt(tmp_path, session, token=False)
    write_token(t, created_at=1_000_000 - 60, expires_in=86400)
    with pytest.raises(RuntimeError, match="trakt login"):
        t.push_history(conn)
    assert [url.rsplit("/", 1)[1] for url, _ in session.calls] == ["history", "token", "history"]


def device_code(**kw):
    return FakeResponse(body={"verification_url": "u", "user_code": "X", "device_code": "d",
                              "expires_in": 600, "interval": 5, **kw})


def test_login_slows_down_when_asked(tmp_path, monkeypatch):
    sleeps = []
    monkeypatch.setattr(exporters.time, "sleep", sleeps.append)
    session = FakeSession(responses=[
        device_code(),
        FakeResponse(status_code=429),  # slow down
        FakeResponse(status_code=400),  # still pending
        FakeResponse(body={"access_token": "newtok"}),
    ])
    t = make_trakt(tmp_path, session, token=False)
    t.login(prompt=lambda m: None)
    assert sleeps == [5, 10, 10]
    assert json.loads(t.token_path.read_text())["access_token"] == "newtok"


@pytest.mark.parametrize("status, reason", [(404, "invalid"), (409, "already used"),
                                            (410, "expired"), (418, "denied")])
def test_login_stops_on_final_answer(tmp_path, monkeypatch, status, reason):
    monkeypatch.setattr(exporters.time, "sleep", lambda s: None)
    session = FakeSession(responses=[device_code(), FakeResponse(status_code=status)],
                          default=FakeResponse(body={"access_token": "never"}))
    t = make_trakt(tmp_path, session, token=False)
    with pytest.raises(RuntimeError, match=reason):
        t.login(prompt=lambda m: None)
    assert len(session.calls) == 2  # gave up instead of polling until the code expires
    assert not t.token_path.exists()


def test_cli_trakt_errors_exit_cleanly(tmp_path, monkeypatch):
    from pynetflix import cli
    monkeypatch.setenv("PYNETFLIX_HOME", str(tmp_path))
    monkeypatch.setenv("TRAKT_CLIENT_ID", "cid")
    monkeypatch.setenv("TRAKT_CLIENT_SECRET", "secret")

    def not_logged_in(self, *args, **kwargs):
        raise RuntimeError("Not logged in to Trakt. Run: pynetflix trakt login")

    monkeypatch.setattr(Trakt, "push_history", not_logged_in)
    with pytest.raises(SystemExit, match="Not logged in to Trakt"):
        cli.main(["--db", str(tmp_path / "t.db"), "trakt", "push"])


def test_token_is_never_readable_by_others(tmp_path, monkeypatch):
    """The token file is created 0600, not written first and chmod-ed afterwards."""
    modes = []
    real_write_text = exporters.Path.write_text

    def spy(self, *args, **kwargs):
        modes.append(oct(self.stat().st_mode & 0o777) if self.exists() else None)
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(exporters.Path, "write_text", spy)
    t = make_trakt(tmp_path, FakeSession(), token=False)
    t._save_token({"access_token": "tok"})
    assert modes == ["0o600"]
    assert oct(t.token_path.stat().st_mode & 0o777) == "0o600"


def test_data_directory_is_created_private(tmp_path, monkeypatch):
    from pynetflix.config import load_config
    home = tmp_path / "new" / ".pynetflix"
    monkeypatch.setenv("PYNETFLIX_HOME", str(home))
    assert load_config().home == home
    assert oct(home.stat().st_mode & 0o777) == "0o700"


def test_cli_trakt_network_error_exits_cleanly(tmp_path, monkeypatch):
    import requests

    from pynetflix import cli
    monkeypatch.setenv("PYNETFLIX_HOME", str(tmp_path))
    monkeypatch.setenv("TRAKT_CLIENT_ID", "cid")
    monkeypatch.setenv("TRAKT_CLIENT_SECRET", "secret")

    def offline(self, *args, **kwargs):
        raise requests.ConnectionError("Failed to resolve api.trakt.tv")

    monkeypatch.setattr(Trakt, "push_history", offline)
    with pytest.raises(SystemExit, match="Trakt request failed: Failed to resolve"):
        cli.main(["--db", str(tmp_path / "t.db"), "trakt", "push"])
