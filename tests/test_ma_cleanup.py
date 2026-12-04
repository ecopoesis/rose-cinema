from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from rose_cinema.services import cleanup, music_assistant
from rose_cinema.services.music_assistant import MusicAssistantClient

BASE = "http://rc:8765"


class FakeMA:
    """Stands in for MA's WS API: builtin URL -> library track id."""

    def __init__(self, library: dict[str, str], playlist_urls: list[str]):
        self.library = dict(library)
        self.playlist_urls = playlist_urls
        self.removed_tracks: list[str] = []
        self.removed_playlists: list[str] = []

    async def call(self, ws, ids, command: str, **args) -> dict:
        if command == "music/playlists/playlist_tracks":
            items = [{"item_id": u, "provider": "builtin"} for u in self.playlist_urls]
            items.append({"item_id": "123", "provider": "apple_music"})
            return {"result": items}
        if command == "music/tracks/get_track":
            lib_id = self.library.get(args["item_id"])
            if lib_id is None:
                return {"error_code": 3, "details": "404 Not Found"}
            return {"result": {"item_id": lib_id, "provider": "library", "uri": f"library://track/{lib_id}"}}
        if command == "music/library/remove_item":
            if args["media_type"] == "track":
                self.removed_tracks.append(args["library_item_id"])
            else:
                self.removed_playlists.append(args["library_item_id"])
            return {"result": None}
        raise AssertionError(f"unexpected command {command}")


@pytest.fixture
def fake_ma(monkeypatch):
    def make(library, playlist_urls):
        fake = FakeMA(library, playlist_urls)
        monkeypatch.setattr(music_assistant, "_call", fake.call)

        @asynccontextmanager
        async def session(self):
            yield None, None

        monkeypatch.setattr(MusicAssistantClient, "_session", session)
        return fake
    return make


async def test_remove_playlist_removes_tracks_missing_from_playlist(fake_ma):
    urls = [f"{BASE}/audio/run_seg{i:03d}.mp3" for i in range(4)]
    # seg003 was ingested but never made it into the playlist.
    fake = fake_ma({u: str(100 + i) for i, u in enumerate(urls)}, urls[:3])

    removed = await MusicAssistantClient("http://ma", "t").remove_playlist("7", urls)

    assert removed == 4
    assert sorted(fake.removed_tracks) == ["100", "101", "102", "103"]
    assert fake.removed_playlists == ["7"]


async def test_remove_playlist_skips_urls_ma_never_ingested(fake_ma):
    urls = [f"{BASE}/audio/run_intro.mp3", f"{BASE}/audio/run_seg002.mp3"]
    fake = fake_ma({urls[0]: "100"}, [])

    removed = await MusicAssistantClient("http://ma", "t").remove_playlist(None, urls)

    assert removed == 1
    assert fake.removed_tracks == ["100"]
    assert fake.removed_playlists == []


async def test_cleanup_run_passes_dj_urls_without_playlist_id(fake_ma, monkeypatch, tmp_path):
    monkeypatch.setattr(cleanup.settings, "public_base_url", BASE + "/")
    url = f"{BASE}/audio/abcd_seg001.mp3"
    fake = fake_ma({url: "55"}, [])
    (tmp_path / "abcd_seg001.mp3").write_bytes(b"x")
    run = SimpleNamespace(
        id="abcd", ma_playlist_id=None,
        playlist_json=json.dumps([
            {"type": "song", "apple_music_id": "1"},
            {"type": "dj", "audio_file": "/app/data/dj_audio/abcd_seg001.mp3"},
        ]),
    )
    deleted = []

    class Repo:
        async def soft_delete(self, run_id):
            deleted.append(run_id)

    await cleanup.cleanup_run(run, Repo(), str(tmp_path), MusicAssistantClient("http://ma", "t"))

    assert fake.removed_tracks == ["55"]
    assert not (tmp_path / "abcd_seg001.mp3").exists()
    assert deleted == ["abcd"]
