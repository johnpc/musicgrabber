"""
MusicGrabber - Settings routes

Reading and saving settings, and the maintenance actions on the Settings tab.
"""

import sqlite3
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from core.constants import MUSIC_DIR, AUDIO_EXTENSIONS
from core.db import db_conn, reconcile_deleted_library_files
from core.models import SettingsUpdate, MaintenanceRequest, NamingPreviewRequest
from core.paths import clean_relative, inside
from core.settings import (
    get_setting, set_account_settings, set_setting, set_user_setting, get_singles_dir, get_playlists_dir,
    get_albums_dir, SETTINGS_SCHEMA, SENSITIVE_SETTINGS, USER_SETTINGS_KEYS,
    _get_typed_setting, _is_env_override,
)
from core.utils import iter_library_audio_files, sanitize_filename
from downloads import name_templates
from downloads.jobs import new_job_id
from library import library_index, scrobbles, sound_analysis, upgrades
from library.health import library_roots, start_lossless_checks, start_sound_analysis
from toolkit.listenbrainz import check_url as check_listenbrainz_url
from toolkit.ytdlp import (
    _has_valid_cookie_entries, _cookie_lines_for_domain_check, _sync_cookies_file,
)
from routes.common import _forbid_peons, _require_admin


router = APIRouter()


def _clear_spotify_cookies_expired(user_id: str | None) -> None:
    """Reset the expired flag after fresh Spotify cookies are saved."""
    if user_id:
        set_user_setting(user_id, "spotify_cookies_expired", "false")
    else:
        set_setting("spotify_cookies_expired", "false")


def _shared_scope(scope: str, request: Request) -> bool:
    """True for ?scope=shared: the defaults every account falls back to, admins only.

    Without it an admin on a multi-user install could never edit a shared
    default for an account-scoped key (a Lidarr URL, the Albums folder): Save
    wrote the admin's own copy, and clearing that just inherited the old value.
    """
    if scope not in ("mine", "shared"):
        raise HTTPException(status_code=400, detail="scope must be 'mine' or 'shared'")
    if scope == "shared" and not request.state.is_admin:
        raise HTTPException(status_code=403, detail="Only an admin can edit the shared defaults")
    return scope == "shared"


@router.get("/api/settings")
def get_settings(request: Request, scope: str = "mine"):
    """Get settings for the current user, or with ?scope=shared the shared defaults.

    Admins get the full schema (global settings with their user_settings merged on top).
    Regular users get only their user-scoped keys, falling back to the global value.
    The shared scope (admins only) skips every account's own values.
    """
    shared = _shared_scope(scope, request)
    settings = {}
    env_overrides = []

    # Determine which keys to expose for this request.
    # Admins see everything; regular users see only their own slice.
    if request.state.is_admin:
        keys_to_return = SETTINGS_SCHEMA.keys()
    else:
        keys_to_return = USER_SETTINGS_KEYS

    user_id = None if shared else request.state.user_id

    for key in keys_to_return:
        schema = SETTINGS_SCHEMA.get(key, {"type": "str", "default": "", "sensitive": False})
        # Use user_id so per-user overrides are applied where relevant
        value = _get_typed_setting(key, user_id=user_id)
        is_sensitive = schema.get("sensitive", False)

        # Only expose env-override information for keys the caller can see
        if _is_env_override(key, user_id):
            env_overrides.append(key)

        # A naming template nobody has set yet is whatever the old toggles
        # describe; show that, so the field opens with what is really in use.
        if key in _TEMPLATE_KINDS and not value:
            value = _effective_template(key, user_id)

        # Mask sensitive values (show that something is set, but not what)
        if is_sensitive and value:
            settings[key] = "••••••••"
        else:
            settings[key] = value

    return {
        "settings": settings,
        "env_overrides": env_overrides,  # Frontend can disable these fields
        "sensitive_fields": list(SENSITIVE_SETTINGS),
        "scope": "shared" if shared else "mine",
    }


@router.put("/api/settings")
def update_settings(updates: SettingsUpdate, request: Request, scope: str = "mine"):
    """Update settings. Only non-None values are updated. Returns updated settings.

    Per-user keys are written to user_settings (or global when in single-user mode,
    or with ?scope=shared, which writes the defaults every account falls back to).
    Global keys can only be written by admins. Peons are read-only; they inherit
    the admin's globals for everything and have no Settings UI to begin with.
    """
    # Peons have no business writing settings; Settings tab is hidden, but the
    # API endpoint stays open to other roles, so this is the belt to the UI's braces.
    user = getattr(request.state, "user", None) or {}
    if user.get("role") == "peon":
        raise HTTPException(status_code=403, detail="Read-only account")

    shared = _shared_scope(scope, request)
    updated_keys = []
    user_id = None if shared else request.state.user_id
    values = updates.model_dump(exclude_none=True)
    listenbrainz_updates = {}
    if "listenbrainz_url" in values and not _is_env_override("listenbrainz_url", user_id):
        url = values["listenbrainz_url"].strip().rstrip("/")
        problem = check_listenbrainz_url(url)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
        values["listenbrainz_url"] = url
    if "listenbrainz_token" in values:
        values["listenbrainz_token"] = values["listenbrainz_token"].strip()

    for key, value in values.items():
        if key not in SETTINGS_SCHEMA:
            continue

        # Env-var overrides are immutable; skip silently
        if _is_env_override(key, user_id):
            continue

        # Convert booleans to string for storage
        if isinstance(value, bool):
            value = "true" if value else "false"
        else:
            value = str(value)

        # Validate subfolder settings to keep writes under MUSIC_DIR.
        if key in ("singles_subdir", "playlists_subdir", "albums_subdir"):
            raw = value.strip().replace("\\", "/")
            if raw == "." or raw == "":
                value = raw
            else:
                # Stored folder names are trimmed segment by segment ("Singles / Rock"),
                # before the shared cleaner sees them, so " .. " cannot sneak past as a name.
                try:
                    cleaned = clean_relative("/".join(part.strip() for part in raw.split("/")))
                except ValueError:
                    raise HTTPException(status_code=400, detail=f"Invalid {key.replace('_', ' ')} path")
                default_subdir = {
                    "singles_subdir": "Singles",
                    "playlists_subdir": "Playlists",
                    "albums_subdir": "Albums",
                }[key]
                value = cleaned or default_subdir
                configured_music_dir = Path(get_setting("music_dir", str(MUSIC_DIR)))
                if not inside(configured_music_dir / value, configured_music_dir):
                    raise HTTPException(status_code=400, detail=f"{key.replace('_', ' ')} must stay within music directory")

        if key in _TEMPLATE_KINDS:
            value = value.strip()
            problem = value and name_templates.validate(_TEMPLATE_KINDS[key], value)
            if problem:
                raise HTTPException(status_code=400, detail=f"{_TEMPLATE_LABELS[key]} template: {problem}")

        # Only allow sensible chmod values; a free-text octal field is a footgun
        if key == "file_permissions" and value not in ("666", "777"):
            raise HTTPException(status_code=400, detail="file_permissions must be 666 or 777")
        if key == "search_concurrency" and not 1 <= int(value) <= 5:
            raise HTTPException(status_code=400, detail="search_concurrency must be between 1 and 5")

        # Validate cookie format before saving
        if key == "youtube_cookies" and value.strip() and not _has_valid_cookie_entries(value):
            raise HTTPException(
                status_code=400,
                detail="Invalid cookies format. Paste Netscape-format cookies.txt content."
            )
        if key == "spotify_cookies" and value.strip():
            if not _has_valid_cookie_entries(value):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid cookies format. Paste Netscape-format cookies.txt content."
                )
            lines = _cookie_lines_for_domain_check(value)
            has_sp_dc = any(
                len(l.split("\t")) >= 7 and l.split("\t")[5] == "sp_dc"
                for l in lines if not l.startswith("#")
            )
            if not has_sp_dc:
                raise HTTPException(
                    status_code=400,
                    detail="No sp_dc cookie found. Export cookies from open.spotify.com while logged in."
                )

        # Route the write: user-scoped keys go to user_settings (or global in single-user mode);
        # global keys require admin privileges.
        if key in ("listenbrainz_token", "listenbrainz_url", "listenbrainz_user"):
            listenbrainz_updates[key] = value
        elif key in USER_SETTINGS_KEYS:
            # The copy target sits outside the library and overwrites same-named
            # files, so only an admin gets to type that path.
            if key == "auto_import_dir" and not request.state.is_admin:
                continue
            if user_id is None:
                # Single-user mode (no user table row) or the shared defaults
                set_setting(key, value)
            else:
                set_user_setting(user_id, key, value)
        else:
            # Global setting: only admins may touch these
            if not request.state.is_admin:
                continue
            set_setting(key, value)

        updated_keys.append(key)

    if listenbrainz_updates:
        disconnected = listenbrainz_updates.get("listenbrainz_token") == ""
        if disconnected and not _is_env_override("listenbrainz_user", user_id):
            listenbrainz_updates["listenbrainz_user"] = ""
        set_account_settings(user_id, listenbrainz_updates)
        if disconnected:
            scrobbles.forget(user_id, "listenbrainz")

    # Sync cookies file if YouTube cookies were updated. Scope it to the user we
    # just saved for: unscoped, the save lands in user_settings while the file
    # written is the global one, which on a multi-user box either deletes
    # cookies.txt or leaves everyone sharing one account (issue #95).
    if "youtube_cookies" in updated_keys:
        _sync_cookies_file(user_id=user_id)

    # Clear the expired flag when fresh Spotify cookies are saved
    if "spotify_cookies" in updated_keys:
        _clear_spotify_cookies_expired(user_id)

    # Switched on: start checking now, not at the next hourly look.
    if "lossless_check_enabled" in updated_keys:
        start_lossless_checks()
    if {"auto_upgrade_album_tracks", "enable_track_upgrades", "lossless_check_enabled"}.intersection(updated_keys):
        upgrades.wake_album_upgrades()
    if "sound_analysis_enabled" in updated_keys or "sound_analysis_whole_library" in updated_keys:
        start_sound_analysis()

    return {
        "updated": updated_keys,
        "settings": get_settings(request, scope)["settings"]
    }


@router.get("/api/settings/sound-analysis")
def sound_analysis_status(request: Request):
    """How far "Songs like this one" has got listening to the library (Settings)."""
    _require_admin(request)
    return sound_analysis.status(library_roots())


def _maintenance_orphan_import_ids(conn: sqlite3.Connection) -> list[str]:
    return [
        row[0] for row in conn.execute(
            """SELECT bi.id
               FROM bulk_imports bi
               LEFT JOIN watched_playlists wp ON wp.id = bi.watch_playlist_id
               LEFT JOIN watched_artists wa ON wa.id = bi.watch_artist_id
               WHERE (bi.watch_playlist_id IS NOT NULL AND wp.id IS NULL)
                  OR (bi.watch_artist_id IS NOT NULL AND wa.id IS NULL)"""
        ).fetchall()
    ]


_TEMPLATE_KINDS = {"singles_template": "singles", "albums_template": "albums"}
_TEMPLATE_LABELS = {"singles_template": "Singles", "albums_template": "Albums"}


def _effective_template(key: str, user_id: str | None) -> str:
    if key == "singles_template":
        return name_templates.singles_template(user_id)
    return name_templates.albums_template(user_id)


def _example_path(kind: str, template: str, subdir: str, values: dict) -> str:
    parts = name_templates.render(template, values)
    if kind == "albums":
        album_artist = sanitize_filename(values["album artist"])
        parts = [album_artist, name_templates.album_folder(template, values),
                 name_templates.album_file_stem(template, values, force_number=(values["disc_total"] or 1) > 1)]
    subdir = (subdir or "").strip().strip("/")
    prefix = [] if subdir in ("", ".") else [subdir]
    return "/".join(prefix + parts) + ".flac"


@router.post("/api/settings/naming-preview")
def naming_preview(body: NamingPreviewRequest, request: Request):
    """What a naming template would call an example track, or why it cannot be used.

    For the Settings page, as the user types; nothing is saved. A template left
    empty previews the one in use now.
    """
    # Read-only accounts have no Settings page to preview anything on.
    _forbid_peons(request)
    user_id = getattr(request.state, "user_id", None)
    result = {}
    for key, kind in _TEMPLATE_KINDS.items():
        template = (getattr(body, key) or "").strip() or _effective_template(key, user_id)
        problem = name_templates.validate(kind, template)
        subdir = getattr(body, f"{kind}_subdir")
        if subdir is None:
            subdir = get_setting(f"{kind}_subdir", "Singles" if kind == "singles" else "Albums", user_id=user_id)
        entry = {"template": template, "error": problem, "example": None, "multi_disc_example": None,
                 "guest_example": None}
        if not problem:
            entry["example"] = _example_path(kind, template, subdir, name_templates.EXAMPLE_VALUES)
            if name_templates.uses(template, "lead artist"):
                entry["guest_example"] = _example_path(kind, template, subdir, {
                    **name_templates.EXAMPLE_VALUES, "album": "Random Access Memories", "title": "Get Lucky",
                    "artist": "Daft Punk & Pharrell Williams", "lead artist": "Daft Punk",
                    "album artist": "Daft Punk", "year": "2013", "track": 8, "track_total": 13,
                })
            if kind == "albums" or name_templates.uses(template, "disc"):
                entry["multi_disc_example"] = _example_path(kind, template, subdir, {
                    **name_templates.EXAMPLE_VALUES, "album": "The Wall", "title": "Comfortably Numb",
                    "artist": "Pink Floyd", "album artist": "Pink Floyd", "year": "1979",
                    "track": 6, "track_total": 13, "disc": 2, "disc_total": 2,
                })
        result[kind] = entry
    result["presets"] = {"singles": name_templates.SINGLES_PRESETS, "albums": name_templates.ALBUMS_PRESETS}
    return result


@router.get("/api/settings/maintenance")
def maintenance_preview(http_request: Request):
    """Preview database maintenance without changing anything."""
    _require_admin(http_request)
    with db_conn() as conn:
        orphan_ids = _maintenance_orphan_import_ids(conn)
        counts = {
            status: conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status = ?", (status,)
            ).fetchone()[0]
            for status in ("completed", "completed_with_errors", "failed", "cancelled")
        }
        indexed_paths = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE final_path IS NOT NULL AND final_path != ''"
        ).fetchone()[0]
    return {
        "orphan_imports": len(orphan_ids),
        "queue_history": counts,
        "indexed_paths": indexed_paths,
    }


def _purge_orphan_imports(conn: sqlite3.Connection) -> int:
    orphan_ids = _maintenance_orphan_import_ids(conn)
    for import_id in orphan_ids:
        target_ids = [
            row[0] for row in conn.execute(
                "SELECT acquisition_target_id FROM bulk_import_tracks WHERE import_id = ? AND acquisition_target_id IS NOT NULL",
                (import_id,),
            ).fetchall()
        ]
        conn.execute("DELETE FROM bulk_import_tracks WHERE import_id = ?", (import_id,))
        conn.execute("DELETE FROM bulk_imports WHERE id = ?", (import_id,))
        conn.executemany(
            "DELETE FROM acquisition_targets WHERE id = ?",
            [(target_id,) for target_id in target_ids],
        )
    return len(orphan_ids)


def _rebuild_library_index() -> int:
    """Add history rows for audio under configured roots which lacks an exact path."""
    roots = [get_singles_dir(), get_playlists_dir(), get_albums_dir()]
    with db_conn() as conn:
        known = {
            row[0] for row in conn.execute(
                "SELECT final_path FROM jobs WHERE final_path IS NOT NULL AND final_path != ''"
            ).fetchall()
        }
    rebuilt = []
    seen = set()
    for root in roots:
        if root is None or not root.exists():
            continue
        # The index already holds every audio file under this root, so an admin
        # rebuild no longer drags the entire library across the mount to be told
        # what it wrote down yesterday. A root it cannot vouch for falls back to
        # the walk: "I saw nothing" and "I looked at nothing" must never be the
        # same answer when the result becomes rows in the jobs table.
        audio_paths = library_index.paths_under(root)
        if audio_paths is None:
            audio_paths = [p for p, _st in iter_library_audio_files(root, AUDIO_EXTENSIONS)]
        # `final_path` is written resolved, so a library reached through a symlink
        # has to be compared resolved or every file already in the history gets a
        # second row. One resolve of the root does the whole job: no scan descends
        # a symlinked directory, so nothing beneath it can resolve anywhere else.
        try:
            base = root.resolve()
        except OSError:
            base = root
        for audio_path in audio_paths:
            try:
                relative = audio_path.relative_to(root)
                artist = relative.parts[-2] if len(relative.parts) > 1 else "Unknown"
                resolved = str(base / relative)
            except ValueError:
                artist = "Unknown"
                resolved = str(audio_path)
            if resolved in known or resolved in seen:
                continue
            seen.add(resolved)
            # A rebuild can mint tens of thousands of rows in one batch, and one
            # collision aborts the whole insert. That is why this once used a
            # full UUID; every job ID is now 64 bits, so the usual one will do.
            rebuilt.append((new_job_id(), audio_path.stem, artist, resolved))
    if rebuilt:
        # The one job insert that does not go through insert_job: tens of
        # thousands of rows in one executemany, with SQLite stamping the times.
        # user_id is left out on purpose; the rebuild cannot know whose files
        # these were.
        with db_conn() as conn:
            conn.executemany(
                """INSERT INTO jobs
                   (id, title, artist, status, download_type, source, final_path,
                    file_deleted, created_at, completed_at)
                   VALUES (?, ?, ?, 'completed', 'single', 'library_rebuild', ?, 0,
                           datetime('now'), datetime('now'))""",
                rebuilt,
            )
            conn.commit()
    return len(rebuilt)


@router.post("/api/settings/maintenance")
def run_maintenance(body: MaintenanceRequest, http_request: Request):
    """Run an explicitly confirmed, audio-safe maintenance action."""
    _require_admin(http_request)
    if not body.confirm:
        raise HTTPException(status_code=400, detail="Confirmation required")
    if body.action == "purge_orphans":
        with db_conn() as conn:
            changed = _purge_orphan_imports(conn)
            conn.commit()
        return {"orphan_imports_removed": changed}
    if body.action == "clear_history":
        allowed = {"completed", "completed_with_errors", "failed", "cancelled"}
        statuses = set(body.statuses) & allowed
        if not statuses:
            raise HTTPException(status_code=400, detail="Select at least one history status")
        placeholders = ",".join("?" for _ in statuses)
        with db_conn() as conn:
            changed = conn.execute(
                f"DELETE FROM jobs WHERE status IN ({placeholders})", tuple(sorted(statuses))
            ).rowcount
            conn.commit()
        return {"queue_rows_removed": changed}
    if body.action in {"reconcile", "clean_rebuild"}:
        marked_deleted, unlinked = reconcile_deleted_library_files(batch_size=1_000_000)
        orphan_count = 0
        rebuilt = 0
        if body.action == "clean_rebuild":
            with db_conn() as conn:
                orphan_count = _purge_orphan_imports(conn)
                conn.commit()
            rebuilt = _rebuild_library_index()
        return {
            "jobs_marked_deleted": marked_deleted,
            "watched_rows_unlinked": unlinked,
            "orphan_imports_removed": orphan_count,
            "library_rows_rebuilt": rebuilt,
        }
    raise HTTPException(status_code=400, detail="Unknown maintenance action")
