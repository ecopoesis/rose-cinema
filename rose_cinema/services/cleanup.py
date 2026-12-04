from __future__ import annotations

import json
import logging
from pathlib import Path

from rose_cinema.config import settings
from rose_cinema.repositories import PlaylistRunRecord
from rose_cinema.repositories.sql import SqlPlaylistRunRepository
from rose_cinema.services.music_assistant import MusicAssistantClient

logger = logging.getLogger(__name__)


async def cleanup_run(
    run: PlaylistRunRecord,
    run_repo: SqlPlaylistRunRepository,
    audio_dir: str,
    ma_client: MusicAssistantClient | None = None,
) -> None:
    dj_entries = [
        e for e in (json.loads(run.playlist_json) if run.playlist_json else [])
        if e.get("type") == "dj" and e.get("audio_file")
    ]

    if ma_client and (run.ma_playlist_id or dj_entries):
        base = settings.public_base_url.rstrip("/")
        dj_urls = [f"{base}/audio/{Path(e['audio_file']).name}" for e in dj_entries] if base else []
        try:
            removed = await ma_client.remove_playlist(run.ma_playlist_id, dj_urls)
            logger.info("Removed %d MA DJ tracks for run %s", removed, run.id)
        except Exception:
            logger.warning(
                "Failed to remove MA playlist %s", run.ma_playlist_id, exc_info=True,
            )

    if dj_entries:
        from rose_cinema.services.ezstream_manager import _mp3_cache_path

        for entry in dj_entries:
            path = Path(audio_dir) / Path(entry["audio_file"]).name
            stream_mp3 = _mp3_cache_path(path.resolve())
            if stream_mp3.exists():
                stream_mp3.unlink()
            if path.exists():
                path.unlink()
                logger.info("Deleted DJ audio: %s", path)

    await run_repo.soft_delete(run.id)


async def trim_station_runs(
    station_id: str,
    max_playlists: int,
    run_repo: SqlPlaylistRunRepository,
    audio_dir: str,
    ma_client: MusicAssistantClient | None = None,
) -> None:
    if max_playlists <= 0:
        return
    runs = await run_repo.list_by_station(station_id, include_deleted=True)
    real_runs = [r for r in runs if r.status in ("ready", "saved")]
    if len(real_runs) <= max_playlists:
        return

    for old_run in real_runs[max_playlists:]:
        await cleanup_run(old_run, run_repo, audio_dir, ma_client)
        logger.info("Trimmed old run %s for station %s", old_run.id, station_id)

    deleted_runs = [r for r in runs if r.status == "deleted"]
    if not deleted_runs:
        return
    newest_deleted_at = deleted_runs[0].created_at
    if not newest_deleted_at:
        return
    for fr in runs:
        if fr.status == "failed" and fr.created_at and fr.created_at < newest_deleted_at:
            await cleanup_run(fr, run_repo, audio_dir, ma_client)
            logger.info("Cleaned up old failed run %s for station %s", fr.id, station_id)
