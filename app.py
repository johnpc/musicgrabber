#!/usr/bin/env python3
"""
Music Grabber - A self-hosted music acquisition service
Searches music sources, downloads best quality audio with optional conversion to FLAC/Opus/MP3, drops into Navidrome/Jellyfin library
"""

import importlib
import os
from contextlib import asynccontextmanager
from threading import Event

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from core.constants import VERSION, DB_PATH, ROOT_PATH, SEARCH_LOG_RETENTION_DAYS
from core.db import init_db, start_stale_job_monitor, cleanup_old_search_logs
from core.db_backup import run_nightly_backups
from core.middleware import AuthMiddleware
from metadata.mbclient import PeopleFirst
from core.settings import get_singles_dir, migrate_trash_to_per_user
from core.utils import spawn_daemon_thread
from downloads.staging import sweep_staging_dirs
from ingest.watched_artists import start_artist_scheduler
from ingest.watched_playlists import start_scheduler
from library.health import library_roots, start_health_scheduler
from library import lyrics_index
from library.library_index import add_pass_listener, start_library_index_scheduler
from library.library_mount import library_problem
from library.scrobbles import start_worker as start_scrobble_worker
from library.similar_mix_acquisition import start_worker as start_similar_mix_worker
from library.sound_analysis import start_scheduler as start_sound_scheduler
from search import servicecheck
import sources
from toolkit.ytdlp import _sync_cookies_file


# =============================================================================
# Application Setup
# =============================================================================

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Boot work runs when uvicorn starts the app, not when something imports it.

    Unit tests import this module for its route functions, and used to get the
    whole boot thrown in: init_db against whichever DB they had patched in,
    every scheduler, and a health sweep probing each source over the real
    network at whatever moment it got round to it."""
    # Ensure directories exist
    get_singles_dir().mkdir(parents=True, exist_ok=True)
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    # Initialise database and start background monitors
    init_db()
    # Learn what is behind music_dir on first boot; on later ones, say loudly if
    # it is not what it was (a share that mounted after the container started).
    library_problem(fresh=True)
    migrate_trash_to_per_user()  # Reshape the bin if the account count has changed
    # Downloads killed mid-flight leave their staging sandbox behind, and nothing
    # survives a restart, so anything still there is scrap. Swept here, before
    # the schedulers or the first request can start a download whose sandbox
    # this would otherwise bin from under it.
    sweep_staging_dirs()
    cleanup_old_search_logs(SEARCH_LOG_RETENTION_DAYS)
    start_stale_job_monitor()
    start_scheduler()
    start_artist_scheduler()
    start_health_scheduler()
    # The library index reconciles on its own, well after the schedulers above have
    # settled, and nothing reads it yet except the storage tile. If it cannot open
    # its database it says so once and everything carries on walking the disk.
    start_library_index_scheduler()
    # Lyric search reads the .lrc files beside the music into that same index: after
    # each pass finishes, and once after boot for roots that are already indexed.
    add_pass_listener(lyrics_index.start_refresh)
    lyrics_index.start_startup_refresh(library_roots)
    # Listens to the library at the lowest priority, after the index has had its start.
    # New downloads need no hook: they are simply files nobody has listened to yet.
    start_sound_scheduler(library_roots)
    servicecheck.start_health_checks()  # initial background health sweep at boot
    start_scrobble_worker()  # listens queued before a restart go out now
    start_similar_mix_worker()
    spawn_daemon_thread(sources.keep_sessions_alive)  # Zarz, so a quiet night costs no verification

    # Sync cookies file from settings at startup
    _sync_cookies_file()
    backup_stop = Event()
    spawn_daemon_thread(run_nightly_backups, backup_stop)
    try:
        yield
    finally:
        backup_stop.set()


app = FastAPI(
    title="Music Grabber", version=VERSION, root_path=ROOT_PATH, lifespan=_lifespan,
    docs_url=None, redoc_url=None,
)
app.mount("/static", StaticFiles(directory="static"), name="static")

# Register middleware
app.add_middleware(AuthMiddleware)
app.add_middleware(PeopleFirst)  # MusicBrainz lookups for a page jump the background queue

# The API, one router per area, each a module in routes/. FastAPI matches routes
# in the order they were added, which only matters for two routes that can match
# the same request; tests/test_route_order.py keeps every such pair inside one
# router, so an area can be added to this list, or dropped, without changing
# what anyone else's URLs mean.
_AREAS = (
    "basic", "library", "auth", "settings", "connection_tests", "config_check", "stats", "sources", "search",
    "discover", "downloads", "jobs", "rescue", "trash", "blacklist", "bulk", "longform",
    "watched_playlists", "watched_artists", "upgrades", "audio_audit", "albums", "player", "retag",
    "scrobbling", "telegram_connection",
)
for _area in _AREAS:
    app.include_router(importlib.import_module(f"routes.{_area}").router)


if __name__ == "__main__":
    import uvicorn
    # A container has to listen on every interface to be reachable at all; LISTEN_ADDR narrows it.
    host = os.getenv("LISTEN_ADDR", "0.0.0.0")  # nosec B104
    port = int(os.getenv("LISTEN_PORT", "8080"))
    uvicorn.run(app, host=host, port=port)
