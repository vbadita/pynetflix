"""Paths and settings. Everything lives under ~/.pynetflix unless overridden."""

import os
from dataclasses import dataclass
from pathlib import Path


def private_file(path: Path) -> None:
    """Create ``path`` (or empty it) readable only by you, before any secret is written into it.

    Writing first and chmod-ing afterwards leaves a window in which a token sits in a file other
    users on the machine can read (and keeps it that way if the process dies in between)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)  # an existing file keeps its old mode through O_CREAT
    finally:
        os.close(fd)


def write_private(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` with 0600 permissions from the start."""
    private_file(path)
    path.write_text(text, encoding="utf-8")


@dataclass
class Config:
    home: Path
    tmdb_api_key: str | None
    country: str | None  # None when NETFLIX_COUNTRY is not set
    trakt_client_id: str | None
    trakt_client_secret: str | None

    @property
    def db_path(self) -> Path:
        return self.home / "pynetflix.db"

    @property
    def session_path(self) -> Path:
        return self.home / "session.json"

    @property
    def trakt_token_path(self) -> Path:
        return self.home / "trakt_token.json"


def load_config() -> Config:
    home = Path(os.environ.get("PYNETFLIX_HOME", Path.home() / ".pynetflix")).expanduser()
    # Holds your full history, Netflix session cookies and Trakt token: when we create it,
    # make it private (an existing directory you chose is left as it is).
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    return Config(
        home=home,
        tmdb_api_key=os.environ.get("TMDB_API_KEY"),
        # ISO 3166-1 country used for Netflix availability checks. When unset, the country
        # recorded in the data export's viewings is used (see availability.resolve_country).
        country=(os.environ.get("NETFLIX_COUNTRY") or "").strip().upper() or None,
        trakt_client_id=os.environ.get("TRAKT_CLIENT_ID"),
        trakt_client_secret=os.environ.get("TRAKT_CLIENT_SECRET"),
    )
