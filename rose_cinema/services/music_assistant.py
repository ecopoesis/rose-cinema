from __future__ import annotations

import itertools
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass

import websockets

from rose_cinema.config import settings

logger = logging.getLogger(__name__)

_MA_SECURE_MASK = "this_value_is_encrypted"


@dataclass
class MAPlayer:
    player_id: str
    display_name: str
    available: bool
    type: str


class MusicAssistantClient:
    """One-shot WebSocket client for Music Assistant.

    Each public method opens a fresh WS, authenticates, sends commands,
    and disconnects. We filter responses by message_id and ignore
    push events / partial frames we didn't ask for.
    """

    def __init__(self, url: str, token: str):
        self._ws_url = (
            url.rstrip("/")
            .replace("https://", "wss://")
            .replace("http://", "ws://")
            + "/ws"
        )
        self._token = token

    async def list_players(self) -> list[MAPlayer]:
        async with self._session() as (ws, mid):
            r = await _call(ws, mid, "players/all")
        return [
            MAPlayer(
                player_id=p.get("player_id", ""),
                display_name=p.get("display_name") or "?",
                available=bool(p.get("available")),
                type=p.get("type") or "",
            )
            for p in (r.get("result") or [])
        ]

    async def play_media(
        self,
        player_id: str,
        media: list[str | dict],
        option: str = "replace",
    ) -> None:
        if not media:
            raise ValueError("play_media requires at least one item")
        async with self._session() as (ws, mid):
            r = await _call(
                ws, mid, "player_queues/play_media",
                queue_id=player_id,
                media=media,
                option=option,
            )
        if _error(r):
            raise RuntimeError(f"MA play_media failed: {_error(r)}")

    async def get_player_state(self, player_id: str) -> dict:
        async with self._session() as (ws, mid):
            r = await _call(ws, mid, "players/all")
        for p in (r.get("result") or []):
            if p.get("player_id") == player_id or p.get("display_name") == player_id:
                return {
                    "state": p.get("state", ""),
                    "elapsed_time": p.get("elapsed_time", 0),
                    "current_item": p.get("current_item"),
                }
        return {"state": "", "elapsed_time": 0, "current_item": None}

    async def get_queue_items(self, queue_id: str) -> list[dict]:
        async with self._session() as (ws, mid):
            r = await _call(ws, mid, "player_queues/items", queue_id=queue_id)
        return r.get("result") or []

    async def remove_playlist(
        self, playlist_id: str | None, dj_urls: list[str] | None = None,
    ) -> int:
        """Remove an MA playlist and the DJ tracks ingested for it.

        DJ patter MP3s live in MA's library via the builtin provider, keyed
        by their audio URL. Removing the playlist alone leaves them behind as
        dead entries that 404 once the MP3 is deleted. The playlist's own
        track list can miss some of them (failed or partial adds), so the
        caller's URLs from the run are the main source; the playlist's
        builtin tracks are added in case the two disagree.

        Returns the number of DJ tracks removed. Raises if the playlist
        itself could not be removed; the tracks are removed first either way.
        """
        urls: list[str] = list(dict.fromkeys(dj_urls or []))
        async with self._session() as (ws, mid):
            if playlist_id:
                r = await _call(
                    ws, mid, "music/playlists/playlist_tracks",
                    item_id=playlist_id,
                    provider_instance_id_or_domain="library",
                )
                tracks = [] if _error(r) else (r.get("result") or [])
                if isinstance(tracks, dict):
                    tracks = tracks.get("items", [])
                for t in tracks:
                    if t.get("provider") == "builtin" and t.get("item_id") not in urls:
                        urls.append(t["item_id"])

            removed = 0
            for url in urls:
                if await _remove_builtin_track(ws, mid, url):
                    removed += 1

            if playlist_id:
                r = await _call(
                    ws, mid, "music/library/remove_item",
                    media_type="playlist",
                    library_item_id=playlist_id,
                )
                if _error(r):
                    raise RuntimeError(f"MA remove_playlist failed: {_error(r)}")
        return removed

    async def save_as_playlist(
        self,
        name: str,
        apple_music_uris: list[str],
        dj_mp3_metadata: list[dict],
        ordered_uris: list[str],
        art_url: str | None = None,
    ) -> dict:
        """Create an MA playlist with mixed Apple Music + DJ MP3 entries.

        Apple Music tracks already use library-friendly URIs; DJ MP3s get
        ingested via the builtin provider first to obtain a library:// URI,
        then the full ordered URI list is written to a fresh playlist.
        """
        async with self._session() as (ws, mid):
            # 1. Ingest each DJ MP3 into MA's library; record the
            #    canonical URI we get back so we can substitute it into
            #    the ordered list.
            url_to_uri: dict[str, str] = {}
            for item in dj_mp3_metadata:
                url = item["uri"]
                # Strip images before add — MA may try to validate them
                # during ingest, which can fail and block the whole save.
                add_item = {k: v for k, v in item.items() if k != "metadata"}
                add_item["metadata"] = {
                    k: v for k, v in (item.get("metadata") or {}).items()
                    if k != "images"
                }
                r = await _call(ws, mid, "music/library/add_item", item=add_item)
                result = r.get("result") or {}
                lib_uri = result.get("uri")
                if not lib_uri:
                    raise RuntimeError(f"MA add_item({url}) returned no URI: {r!r}")
                url_to_uri[url] = lib_uri

                # Set album art via a separate update call (non-fatal).
                if art_url:
                    track_id = result.get("item_id")
                    if track_id:
                        try:
                            r_upd = await _call(
                                ws, mid, "music/tracks/update",
                                item_id=str(track_id),
                                update={
                                    "item_id": str(track_id),
                                    "provider": "library",
                                    "media_type": "track",
                                    "name": result.get("name", ""),
                                    "uri": lib_uri,
                                    "provider_mappings": [
                                        {
                                            "item_id": url,
                                            "provider_domain": "builtin",
                                            "provider_instance": "builtin",
                                            "available": True,
                                        }
                                    ],
                                    "metadata": {
                                        "images": [{
                                            "type": "thumb",
                                            "path": art_url,
                                            "provider": "builtin",
                                            "remotely_accessible": True,
                                        }]
                                    },
                                },
                            )
                            if _error(r_upd):
                                logger.warning("MA track artwork update failed: %s", _error(r_upd))
                        except Exception:
                            logger.warning("Failed to set artwork for DJ track %s, continuing", url)

            final_uris = [url_to_uri.get(u, u) for u in ordered_uris]

            # 2. Create the playlist (provider=builtin so it's MA-managed).
            r = await _call(ws, mid, "music/playlists/create_playlist",
                            name=name, provider_instance_or_domain="builtin")
            pl = r.get("result") or {}
            pid = pl.get("item_id")
            if not pid:
                raise RuntimeError(f"MA create_playlist returned no item_id: {r!r}")

            # 3. Append all items.
            r = await _call(ws, mid, "music/playlists/add_playlist_tracks",
                            db_playlist_id=pid, uris=final_uris)
            # The add is async on MA's side; we don't block on it here.

        return {
            "playlist_id": pid,
            "playlist_uri": pl.get("uri"),
            "playlist_name": pl.get("name"),
            "queued_uris": len(final_uris),
        }

    async def set_apple_music_tokens(self, app_token: str, user_token: str) -> int:
        """Write the tokens into every Apple Music provider instance, creating
        one when none exists.

        The user token goes in the manual field: MA's own sign-in flow only
        runs when its bundled app token is valid, and once Apple revokes that
        token MA's UI can neither re-auth nor re-add the provider. Secure
        values come back masked from config/providers/get, so masked ones are
        left out of the save rather than written back. Returns the number of
        instances updated or created.
        """
        updated = 0
        async with self._session() as (ws, mid):
            r = await _call(ws, mid, "config/providers")
            if _error(r):
                raise RuntimeError(f"MA config/providers failed: {_error(r)}")
            instances = [
                p["instance_id"] for p in r.get("result") or []
                if p.get("domain") == "apple_music"
            ]
            if not instances:
                r = await _call(
                    ws, mid, "config/providers/save",
                    provider_domain="apple_music",
                    values={"music_app_token": app_token, "music_user_manual_token": user_token},
                )
                if _error(r):
                    raise RuntimeError(f"MA could not add Apple Music provider: {_error(r)}")
                return 1
            for iid in instances:
                r = await _call(ws, mid, "config/providers/get", instance_id=iid)
                if _error(r):
                    raise RuntimeError(f"MA config/providers/get failed: {_error(r)}")
                values = {
                    k: val
                    for k, v in ((r.get("result") or {}).get("values") or {}).items()
                    if (val := v.get("value") if isinstance(v, dict) else v)
                    != _MA_SECURE_MASK
                }
                values["music_app_token"] = app_token
                values["music_user_manual_token"] = user_token
                r = await _call(
                    ws, mid, "config/providers/save",
                    provider_domain="apple_music", values=values, instance_id=iid,
                )
                if _error(r):
                    raise RuntimeError(f"MA config/providers/save failed: {_error(r)}")
                updated += 1
        return updated

    @asynccontextmanager
    async def _session(self):
        ids = itertools.count(1)
        async with websockets.connect(self._ws_url, max_size=2**24) as ws:
            await ws.recv()  # server_info pushed on connect
            auth = await _call(ws, ids, "auth", token=self._token)
            if not (auth.get("result") or {}).get("authenticated"):
                raise RuntimeError(f"MA auth failed: {auth!r}")
            yield ws, ids


def _error(r: dict) -> str | None:
    # MA signals failure via error_code + details, not an "error" key.
    if r.get("error_code") is not None:
        return f"{r['error_code']}: {r.get('details') or r.get('error')}"
    return r.get("error")


async def _remove_builtin_track(ws, ids, url: str) -> bool:
    """Remove the library track backed by builtin URL `url`, if MA has one.

    MA answers get_track for a never-ingested URL with an error (it tries
    to probe the URL), so a miss is normal and only logged at debug.
    """
    r = await _call(
        ws, ids, "music/tracks/get_track",
        item_id=url,
        provider_instance_id_or_domain="builtin",
    )
    lib = r.get("result") or {}
    if _error(r) or lib.get("provider") != "library":
        logger.debug("No MA library track for %s: %s", url, _error(r))
        return False
    r_rm = await _call(
        ws, ids, "music/library/remove_item",
        media_type="track",
        library_item_id=lib["item_id"],
    )
    if _error(r_rm):
        logger.warning("Failed to remove DJ track %s: %s", lib.get("uri"), _error(r_rm))
        return False
    return True


async def _call(ws, ids, command: str, **args) -> dict:
    msg_id = f"rc-{next(ids)}"
    await ws.send(json.dumps({"message_id": msg_id, "command": command, "args": args}))
    while True:
        msg = json.loads(await ws.recv())
        if msg.get("message_id") == msg_id:
            return msg


def get_music_assistant_client() -> MusicAssistantClient | None:
    if not (settings.ma_url and settings.ma_token):
        return None
    return MusicAssistantClient(settings.ma_url, settings.ma_token)
