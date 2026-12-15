import asyncio
import os
import sys
from pathlib import Path

import pytest

# spotter reads its settings at import time.
os.environ.update(TELEGRAM_TOKEN="test", TWITCH_CLIENT_ID="test", TWITCH_CLIENT_SECRET="test")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import spotter  # noqa: E402

GAMES = {"Minecraft": "27471", "Just Chatting": "509658", "Hades II": "1234"}


def stream(login, game, title="a stream", viewers=1234):
    return {
        "user_login": login,
        "user_name": login.title(),
        "game_id": GAMES.get(game, "999"),
        "game_name": game,
        "title": title,
        "viewer_count": viewers,
        "started_at": "2026-01-01T00:00:00Z",
        "thumbnail_url": f"https://static-cdn.jtvnw.net/previews-ttv/live_user_{login}-{{width}}x{{height}}.jpg",
    }


class FakeTwitch:
    """Stands in for the Twitch API. Set .live to what should be live at the next check."""

    def __init__(self):
        self.live = {}

    async def get_streams(self, logins):
        return {login: s for login, s in self.live.items() if login in logins}

    async def get_game(self, name="", game_id=""):
        for n, i in GAMES.items():
            if n.lower() == name.lower() or i == game_id:
                return {"name": n, "id": i}
        return None


@pytest.fixture
def s(tmp_path, monkeypatch):
    """The spotter module with an empty database and a fake Twitch."""
    monkeypatch.setattr(spotter, "_db", None)
    monkeypatch.setattr(spotter, "DB_PATH", tmp_path / "spotter.db")
    monkeypatch.setattr(spotter, "twitch", FakeTwitch())
    monkeypatch.setattr(spotter, "_queue", asyncio.Queue())
    yield spotter
    if spotter._db is not None:
        spotter._db.close()


class Checker:
    """Runs checks one at a time, carrying state between them like the real loop does."""

    def __init__(self, s):
        self.s = s
        self.last_seen = None

    def __call__(self, live: dict) -> list[dict]:
        self.s.twitch.live = live
        self.last_seen = asyncio.run(self.s.check_once(self.last_seen))
        alerts = []
        while not self.s._queue.empty():
            alerts.append(self.s._queue.get_nowait())
        return alerts


@pytest.fixture
def check(s):
    return Checker(s)
