"""Native mixes, their ordered library tracks, and their saved playlists."""

import json
import sqlite3
import threading
import uuid
from datetime import date
from pathlib import Path

from core.constants import LIBRARY_AUDIO_EXTENSIONS
from core.db import db_conn
from core.paths import clean_relative
from core.utils import authoritative_audio_file, truncate_to_bytes
from library import library_index, made_for_you, playlist_files, similar_mix_acquisition, songs_like


# Serialise retries of a press while its initial M3U is being saved. The
# database uniqueness constraint also holds across processes and restarts.
_press_locks = [threading.Lock() for _ in range(64)]


class MixError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _playable(user_id, root, picks):
    """Read current Native metadata and check disk ownership in ranking order."""
    candidates = {}
    for pick in picks:
        path = pick["path"]
        try:
            if path and clean_relative(path, strict=True) == path:
                candidates.setdefault(path, pick)
        except ValueError:
            continue
    indexed = library_index.tracks_by_path(root, candidates, better=True)
    tracks = []
    for path, pick in candidates.items():
        if path not in indexed or not authoritative_audio_file(
            str(root / path), user_id=user_id, extensions=LIBRARY_AUDIO_EXTENSIONS,
        ):
            continue
        track = {**indexed[path]}
        reasons = pick.get("reasons") or []
        track["reasons"] = reasons
        if "confidence" in pick:
            track["confidence"] = pick["confidence"]
        if reasons:
            track["reason"] = ", ".join(reasons)
        elif pick.get("reason"):
            track["reason"] = pick["reason"]
        tracks.append(track)
    return tracks


def _response(row, tracks):
    result = {
        "id": row["id"], "tracks": tracks, "playlist_path": row["playlist_path"],
        "status": "pending" if row["status"] == "preparing" else row["status"],
    }
    if row["playlist_error"]:
        result["playlist_error"] = row["playlist_error"]
    return result


def get(user_id, root: Path, mix_id: str):
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM similar_mixes WHERE id = ? AND user_id IS ? AND root_path = ?",
            (mix_id, user_id, str(root)),
        ).fetchone()
    if not row:
        raise MixError(404, "Mix not found")
    picks = json.loads(row["owned_json"]) + json.loads(row["deliveries_json"])
    return _response(row, _playable(user_id, root, picks))


def _existing(user_id, root, seed, request_id):
    with db_conn() as conn:
        row = conn.execute(
            "SELECT id, seed_path, root_path FROM similar_mixes WHERE user_id IS ? AND request_id = ?",
            (user_id, request_id),
        ).fetchone()
    if row:
        if row[1] != seed or row[2] != str(root):
            raise MixError(409, "This request ID already belongs to another mix")
        return get(user_id, root, row[0])


def create(user_id, root: Path, seed: str, request_id: str, *, write_playlist: bool, acquire: bool | None = None):
    """A new mix. ``acquire`` (default: as ``write_playlist``) lets it fetch new music;
    arrivals join the queue whether or not a playlist was saved."""
    if acquire is None:
        acquire = write_playlist
    with _press_locks[hash((user_id, request_id)) % len(_press_locks)]:
        previous = _existing(user_id, root, seed, request_id)
        if previous:
            return previous
        pending = acquire and similar_mix_acquisition.has_download_sources()
        size = similar_mix_acquisition.MIX_SIZE
        new_slots = similar_mix_acquisition.NEW_SLOTS if pending else 0
        ranked = songs_like.owned_mix(user_id, seed, size=size, new_slots=new_slots)
        if not ranked:
            if not library_index.tracks_by_path(root, [seed]):
                raise MixError(404, "Seed not in the library index")
            # The ranking snapshot uses a non-blocking index read. A brief
            # lock while another reader opens the WAL should not spoil a press.
            ranked = songs_like.owned_mix(user_id, seed, size=size, new_slots=new_slots)
            if not ranked:
                raise MixError(503, "Library index is busy. Try the mix again.")
        owned = _playable(user_id, root, ranked["owned"])
        if not owned or owned[0]["path"] != seed:
            raise MixError(404, "Seed not found on disk")
        owned_limit = size - new_slots
        if len(owned) < owned_limit:
            seen = {track["path"] for track in owned}
            reserve = [pick for pick in ranked["reserve"] if pick["path"] not in seen]
            choices = [(track, made_for_you.dismissal_keys(track["artist"], track["title"])[0])
                       for track in _playable(user_id, root, reserve)]
            current = owned[-1]
            last_artist = made_for_you.dismissal_keys(current["artist"], current["title"])[0]
            while choices and len(owned) < owned_limit:
                index = next((i for i, (_, artist) in enumerate(choices) if not artist or artist != last_artist), None)
                if index is None:
                    break
                track, last_artist = choices.pop(index)
                owned.append(track)
        owned = owned[:owned_limit]
        used = {track["path"] for track in owned}
        reserve = [pick for pick in ranked["reserve"] if pick["path"] not in used]
        mix_id = uuid.uuid4().hex
        # Claim the press before touching disk. If the process stops during the
        # save, playback survives and a retry cannot recreate a deleted M3U.
        error = "Playlist save was interrupted" if write_playlist else None
        with db_conn() as conn:
            cursor = conn.execute(
                """INSERT INTO similar_mixes
                   (id, user_id, request_id, root_path, seed_path, owned_json, reserve_json,
                    signals, status, playlist_error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT DO NOTHING""",
                (mix_id, user_id, request_id, str(root), seed, json.dumps(owned),
                 json.dumps(reserve), ranked["signals"], "preparing" if pending else "settled", error),
            )
            inserted = cursor.rowcount
            conn.commit()
        if not inserted:
            return _existing(user_id, root, seed, request_id)
        playlist_path = None
        status = "pending" if pending else "settled"
        if write_playlist:
            # Include the mix ID so a new press cannot claim the path of an
            # earlier mix whose playlist the listener has since deleted.
            seed_track = owned[0]
            label = seed_track["title"] or Path(seed).stem
            if seed_track["artist"]:
                label = f"{label} ({seed_track['artist']})"
            name = f"{date.today()} - Songs like {truncate_to_bytes(label, 90)} - {mix_id}"
            entries = [{"file": str(root / track["path"])} for track in owned]
            try:
                playlist_path = playlist_files.create_playlist(user_id, name, entries=entries)["path"]
                error = None
            except (playlist_files.PlaylistFileError, OSError, ValueError) as exc:
                error = str(exc)
        if write_playlist or pending:
            # A mix that fetches new music waits as "preparing" until here, saved or not.
            with db_conn() as conn:
                conn.execute(
                    "UPDATE similar_mixes SET playlist_path = ?, playlist_error = ?, status = ? WHERE id = ?",
                    (playlist_path, error, status, mix_id),
                )
                conn.commit()
        if pending:
            similar_mix_acquisition.wake()
        return _response({"id": mix_id, "playlist_path": playlist_path, "playlist_error": error,
                          "status": status}, owned)
