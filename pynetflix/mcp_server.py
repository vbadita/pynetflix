"""MCP server so assistants like Claude can answer questions about your Netflix history.

Add to Claude Code:     claude mcp add pynetflix -- pynetflix mcp
Add to Claude Desktop:  {"mcpServers": {"pynetflix": {"command": "pynetflix", "args": ["mcp"]}}}
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal

from . import db, stats
from .availability import leaving_soon, removed_titles
from .config import load_config

try:  # MCP Python SDK 2.x
    from mcp.server.mcpserver import MCPServer as _Server
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # 1.x
    from mcp.server.fastmcp import FastMCP as _Server
    from mcp.server.fastmcp.exceptions import ToolError


@contextmanager
def _readable_errors() -> Iterator[None]:
    """Pass a rejected argument's message (bad date, month 13, unknown profile) on to the assistant.

    The 2.x SDK only shows it the text of a ToolError. Any other exception becomes a bare
    "Error executing tool ...", which doesn't say what to fix before retrying."""
    try:
        yield
    except ValueError as e:
        raise ToolError(str(e)) from None


def build_server(db_path: str | None = None):
    conn = db.connect(db_path or load_config().db_path)
    server = _Server("pynetflix", instructions=(
        "Read-only access to the user's own Netflix viewing history across profiles, enriched with "
        "TMDB metadata. Dates are YYYY-MM-DD. 'removed_from_netflix' is when a title left Netflix "
        "in the user's country; it may be a detection date rather than the exact day."))

    def known_profile(profile: str | None) -> str | None:
        """The profile in its stored spelling. An unknown name is an error listing the real ones,
        so the assistant can retry with one of those."""
        with _readable_errors():
            return stats.resolve_profile(conn, profile)

    @server.tool()
    def list_profiles() -> list[dict]:
        """List Netflix profiles with viewing counts and first/last watch dates."""
        return stats.profiles(conn)

    @server.tool()
    def viewing_history(profile: str | None = None, since: str | None = None, until: str | None = None,
                        kind: Literal["movie", "series"] | None = None, search: str | None = None,
                        limit: int = 50) -> list[dict]:
        """Viewing history, newest first. since/until are YYYY-MM-DD; kind is 'movie' or 'series';
        search matches title or episode."""
        with _readable_errors():
            return stats.history(conn, profile=known_profile(profile), since=since,
                                 until=until, kind=kind, search=search, limit=max(1, min(limit, 500)))

    @server.tool()
    def search_titles(query: str, limit: int = 50) -> list[dict]:
        """Find titles by name, cast member or genre; every word in the query must match."""
        return stats.search(conn, query, limit=max(1, min(limit, 500)))

    @server.tool()
    def ratings(profile: str | None = None, rating: Literal[-1, 1, 2] | None = None) -> list[dict]:
        """Thumbs ratings: -1 thumbs down, 1 thumbs up, 2 love this. Filter by profile or rating."""
        return stats.ratings(conn, profile=known_profile(profile), rating=rating)

    @server.tool()
    def my_list(profile: str | None = None, removed_only: bool = False) -> list[dict]:
        """Titles on the Netflix My List, with netflix_status; removed_only keeps those that left Netflix."""
        return stats.my_list(conn, profile=known_profile(profile), removed_only=removed_only)

    @server.tool()
    def wrapped(profile: str | None = None, year: int | None = None, month: int | None = None) -> dict:
        """Yearly or monthly recap: hours, top titles and genres, streaks, binges."""
        with _readable_errors():
            return stats.wrapped(conn, profile=known_profile(profile), year=year, month=month)

    @server.tool()
    def abandoned_shows(profile: str | None = None, idle_days: int = 60) -> list[dict]:
        """Series started but not finished, flagging ones with a new season out."""
        with _readable_errors():
            return stats.abandoned(conn, profile=known_profile(profile), idle_days=idle_days)

    @server.tool()
    def removed_from_netflix(profile: str | None = None) -> list[dict]:
        """Titles the user watched that have since left Netflix, with when they left."""
        return removed_titles(conn, known_profile(profile))

    @server.tool()
    def leaving_netflix_soon() -> list[dict]:
        """Watched titles with an announced last day on Netflix."""
        return leaving_soon(conn)

    @server.tool()
    def shared_profiles() -> dict:
        """Overlap between profiles and suggestions to watch together."""
        return stats.shared(conn)

    return server


def main() -> None:
    build_server().run()
