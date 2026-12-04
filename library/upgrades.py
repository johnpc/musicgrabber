"""Track upgrades  -  Phase 1: the library scan.

Lidarr-style "hold out for a better copy" feature. This module owns the cheap,
network-free half: walk the library, work out each file's quality tier, and flag
the ones sitting below the quality the user already downloads at. The actual
searching and file-swapping (Phase 2) lives elsewhere; the scan never touches a
file or hits the network. It runs as one step of the library health scan
(`library/health.py`), which owns the schedule and the Scan Library button.

Ground rules (see docs/upgrades-design.md):
- The filesystem is the source of truth, and the scan still self-corrects; it no
  longer opens every file to prove it. Size and modification time gate the
  expensive work, and the persistent library index answers for files it has
  already read. Anything that genuinely changes a file moves one of those, so a
  track the user upgraded themselves is noticed on the next pass. A replacement
  that preserves both size and timestamp to the byte is not, and has earned it.
- Only files carrying our SOURCE tag are eligible. No tag = the user's own file =
  hands off. The tag is written at download time by metadata.apply_metadata_to_file.
- Target quality is derived from the existing download/convert settings, never a
  separate knob, so there is no contradiction and no re-upgrade loop.
- For albums, only probable lossy transcodes identified by the Lossless Check
  qualify. Their replacement must pass the analyser before it can be offered.
"""

import os
import sqlite3
import threading
import time
import hashlib
import re
import shutil
import tempfile
from pathlib import Path

from library import library_index, lossless_check
import sources
from library.audio_probe import _digits_to_int, probe_file
from library.audio_provenance import _norm_user
from core.constants import (
    MUSIC_DIR,
    UPGRADE_SCAN_WRITE_BATCH,
    UPGRADE_SEARCH_TTL_SECONDS,
    UPGRADE_MATCH_FLOOR,
    TIER_LOSSY_128, TIER_LOSSY_192, TIER_LOSSY_256, TIER_LOSSY_320, TIER_LOSSLESS,
    kbps_to_tier as _kbps_to_tier,
    SEARCH_SLOT_WAIT_AUTOMATED,
)

# These constants have long been part of this module's public import surface;
# tests and callers import them from ``upgrades`` alongside the tier helpers.
__all__ = [
    "TIER_LOSSY_128",
    "TIER_LOSSY_192",
    "TIER_LOSSY_256",
    "TIER_LOSSY_320",
    "TIER_LOSSLESS",
]
from core.db import db_conn
from core.settings import (
    get_setting_bool,
    get_setting,
    get_singles_dir,
    get_playlists_dir,
)
from core.utils import authoritative_audio_file, iter_library_audio_files, spawn_daemon_thread

_LOSSLESS_CODECS = {"flac", "aiff", "alac", "wav", "wave", "pcm", "ape", "wavpack", "tak"}
_LOSSLESS_CODECS.update(f"pcm_s{depth}{endian}" for depth in (16, 24, 32) for endian in ("le", "be"))

# Extensions we bother scanning. webm is skipped: yt-dlp owns its tags and we
# can't reliably stamp/read a SOURCE on it anyway.
_AUDIO_EXTS = {".flac", ".aif", ".aiff", ".mp3", ".m4a", ".mp4", ".opus", ".ogg", ".oga", ".wav", ".aac"}

# Rough VBR-quality-preset -> effective average kbps. Only the common LAME
# presets matter; anything exotic falls back to a conservative middle value.
_VBR_KBPS = {"v0": 245, "v1": 225, "v2": 190, "v3": 175, "v4": 165, "v5": 150}


def tier_of(codec: str | None, bitrate_kbps: int) -> int:
    """Quality tier for an actual file given its codec and average bitrate."""
    if codec and codec.lower() in _LOSSLESS_CODECS:
        return TIER_LOSSLESS
    return _kbps_to_tier(bitrate_kbps or 0)


def effective_tier(
    codec: str | None,
    bitrate_kbps: int,
    source_quality: str | None,
    source_codec: str | None = None,
    source_bitrate_kbps: int = 0,
    detected_codec: str | None = None,
) -> int:
    """True quality tier, seeing through a lossless container around a lossy source.

    A YouTube grab converted to FLAC is a FLAC *file* but 130kbps *audio*. We stamp the
    honest origin into structured SOURCE_CODEC / SOURCE_BITRATE tags and keep the older
    SOURCE_QUALITY label for display and backwards compatibility. Structured provenance
    wins when present; parsing a human-readable label is only a fallback for older files.

    Quality can never exceed either side of a transcode. MP3 128 -> Opus 256 is still a
    128-tier recording, while FLAC -> Opus 256 is a 256-tier recording. This is what lets
    the most common real upgrade (lossy-sourced -> proper lossless) be detected without
    mistaking one genuinely lossless wrapper for an upgrade over another.

    *detected_codec* is the lossless check's finding when it judged the file a
    probable transcode. It stands in for a missing or lossless origin, since a
    claim of lossless is weaker than the audio saying otherwise, but never for a
    recorded lossy one, which already says as much and may know the bitrate.
    """
    sq = source_quality or ""
    is_lossless_container = bool(codec and codec.lower() in _LOSSLESS_CODECS)

    origin_codec = (source_codec or "").strip().lower()
    origin_kbps = int(source_bitrate_kbps or 0)
    has_structured_origin = bool(origin_codec)

    if not has_structured_origin and "from" in sq.lower():
        origin = re.search(r"\bfrom\s+([a-z0-9_]+)", sq, re.I)
        origin_codec = origin.group(1).lower() if origin else ""
        origin_part = re.split(r"\bfrom\b", sq, maxsplit=1, flags=re.I)[-1]
        origin_kbps = _digits_to_int(origin_part)

    if detected_codec and (not origin_codec or origin_codec in _LOSSLESS_CODECS):
        origin_codec, origin_kbps = detected_codec.strip().lower(), 0

    if origin_codec and origin_codec not in _LOSSLESS_CODECS:
        origin_tier = _kbps_to_tier(origin_kbps) if origin_kbps else TIER_LOSSY_192
        if is_lossless_container:
            return origin_tier

        # A lossy-to-lossy conversion is capped by both the input and output.
        stored_kbps = bitrate_kbps or _digits_to_int(
            re.split(r"\bfrom\b", sq, maxsplit=1, flags=re.I)[0]
        )
        return min(origin_tier, _kbps_to_tier(stored_kbps)) if stored_kbps else origin_tier

    if is_lossless_container:
        return TIER_LOSSLESS

    # Lossy: trust the real bitrate, but mutagen reports 0 for some codecs (Opus),
    # so fall back to the kbps recorded in SOURCE_QUALITY.
    kbps = bitrate_kbps or _digits_to_int(sq)
    return _kbps_to_tier(kbps)


def _setting_to_kbps(value: str) -> int | None:
    """Map a bitrate setting value to effective kbps. None means lossless."""
    if not value:
        return None
    v = value.strip().lower().rstrip("k")
    if v in ("lossless", "0", ""):
        return None
    if v in _VBR_KBPS:
        return _VBR_KBPS[v]
    try:
        return int(v)
    except ValueError:
        return None


def target_tier(user_id: str | None = None) -> int:
    """Derive the upgrade target tier from the user's download/convert settings.

    No separate setting: this IS "the quality I already download at". Convert-to-FLAC
    or a lossless format means lossless; otherwise the chosen codec's bitrate setting
    decides the lossy tier.
    """
    fmt = (get_setting("audio_format", "opus", user_id=user_id) or "opus").strip().lower()
    if fmt in ("flac", "aiff", "wav", "alac"):
        # alac is lossless; alac_bitrate is effectively always "lossless"
        if fmt != "alac":
            return TIER_LOSSLESS
        if _setting_to_kbps(get_setting("alac_bitrate", "lossless", user_id=user_id)) is None:
            return TIER_LOSSLESS

    if fmt == "mp3":
        kbps = _setting_to_kbps(get_setting("mp3_bitrate", "v2", user_id=user_id))
    elif fmt == "opus":
        kbps = _setting_to_kbps(get_setting("opus_bitrate", "256k", user_id=user_id))
    else:
        # aac / m4a-lossy and anything else: assume a sensible high lossy target
        kbps = 256

    if kbps is None:
        return TIER_LOSSLESS
    return _kbps_to_tier(kbps)


def upgrade_output_profile(user_id: str | None = None) -> dict:
    """Describe how an accepted upgrade will actually be stored.

    Search quality describes the candidate *before* MusicGrabber handles it. The
    upgrade download then follows the normal default-conversion path, so a lossless
    candidate may quite deliberately land as Opus, MP3, or AAC. Keep this server-side
    so the Watched UI reports the same settings the worker will use.
    """
    conversion_enabled = get_setting_bool(
        "default_convert_audio", False, user_id=user_id
    )
    if not conversion_enabled:
        return {
            "upgrade_conversion_enabled": False,
            "upgrade_output_format": None,
            "upgrade_output_label": "Keep source format",
        }

    fmt = (get_setting("audio_format", "opus", user_id=user_id) or "opus").strip().lower()
    if fmt == "flac":
        label = "FLAC lossless"
    elif fmt == "aiff":
        label = "AIFF uncompressed PCM"
    elif fmt == "alac":
        bitrate = get_setting("alac_bitrate", "lossless", user_id=user_id)
        label = "ALAC lossless" if _setting_to_kbps(bitrate) is None else f"AAC {bitrate.rstrip('kK')} kbps (.m4a)"
    elif fmt == "mp3":
        bitrate = (get_setting("mp3_bitrate", "v2", user_id=user_id) or "v2").lower()
        presets = {"v0": "MP3 V0 (~245 kbps)", "v2": "MP3 V2 (~190 kbps)"}
        label = presets.get(bitrate, f"MP3 {bitrate.rstrip('kK')} kbps")
    else:
        fmt = "opus"
        bitrate = get_setting("opus_bitrate", "256k", user_id=user_id) or "256k"
        label = f"Opus {bitrate.rstrip('kK')} kbps"

    return {
        "upgrade_conversion_enabled": True,
        "upgrade_output_format": fmt,
        "upgrade_output_label": label,
    }


def content_sha256(path: Path) -> str:
    """Strong file identity used to detect replacements at an unchanged path."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _looks_unchanged(cached, st) -> bool:
    """Whether a cached row still matches the file on disk, cheaply.

    Size plus mtime, and nothing that requires opening the file. A row missing
    either value, or missing the codec we would need to re-rank it without a
    fresh probe, is treated as changed so the deep pass picks it up.

    This will not notice a byte-for-byte replacement that carefully preserves
    both size and timestamp. Anything that rewrites a file in the normal course
    of events bumps its mtime; anything that goes out of its way not to has
    earned the right to be missed until something else disturbs the file.
    """
    if cached is None:
        return False
    if cached["mtime"] is None or cached["file_size"] is None:
        return False
    if not cached["codec"]:
        return False
    # A lossy file stored at 0 kbps came from an older probe that could not read
    # its bitrate (139 of Karl's 189 Opus candidates). Ranked from that, it sat
    # below target forever while the upgrade itself, probing fresh, refused it as
    # already good enough. Look again.
    if not cached["bitrate_kbps"] and cached["codec"].lower() not in _LOSSLESS_CODECS:
        return False
    return cached["file_size"] == st.st_size and cached["mtime"] == st.st_mtime


def _iter_audio_files(directory: Path):
    """Yield `(path, stat)` for the user's real audio files, minus the NAS bins.

    Delegates to the shared library walker so trash/recycle folders and symlinks
    are skipped here exactly as they are everywhere else; offering to "upgrade"
    a file the user deleted three weeks ago is not the kind of helpful we want.
    The walker hands back the stat it already took, which is the size and mtime
    this scan needs anyway.
    """
    if not directory:
        return
    yield from iter_library_audio_files(directory, _AUDIO_EXTS)


def _upgrades_still_on(user_id: str | None = None) -> bool:
    """Whether Track Upgrades is still switched on, asked once per file so
    switching it off stops a scan part-way rather than at the end."""
    return get_setting_bool("enable_track_upgrades", False, user_id=user_id)


def _detected_transcodes(user_id: str | None) -> dict[str, str]:
    """Absolute path to detected codec for this user's probable transcodes, while the check is on."""
    if not lossless_check.enabled():
        return {}
    root = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))
    return {str(root / rel): codec for rel, codec in lossless_check.transcodes(root).items()}


def _album_verdicts(root: Path | str) -> dict:
    """Only album-context verdicts can nominate a track for album upgrades."""
    return {rel: check for rel, check in lossless_check.current(root).items() if check.get("album")}


def _sync_album_candidates(user_id: str | None, verdicts: dict, folders: set[str] | None = None) -> list[int]:
    """Rank album transcodes from published verdicts without walking the music folders."""
    from library.health import music_root

    root = music_root(user_id)
    uid = _norm_user(user_id)
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        known = {row["path"]: row for row in conn.execute(
            "SELECT * FROM upgrade_candidates WHERE user_id=? AND album_candidate=1", (uid,)
        )}

    rows = []
    flagged = set()
    with library_index.probe_hints() as indexed:
        for rel, check in verdicts.items():
            if not lossless_check.is_transcode(check):
                continue
            folder = lossless_check.album_folder(rel)
            if not folder or (folders is not None and folder not in folders):
                continue
            path = authoritative_audio_file(str(root / rel), user_id, extensions={".flac"})
            if path is None:
                continue
            spath = str(path)
            flagged.add(spath)
            cached = known.get(spath)
            try:
                stat = path.stat()
                if _looks_unchanged(cached, stat):
                    continue
                info = indexed(path, stat)
                if info is None:
                    continue
                sha256 = content_sha256(path)
                final_stat = path.stat()
                if (stat.st_size, stat.st_mtime_ns) != (final_stat.st_size, final_stat.st_mtime_ns):
                    continue
            except OSError:
                continue
            tier = effective_tier(info["codec"], info["bitrate_kbps"], info.get("source_quality"),
                                  info.get("source_codec"), info.get("source_bitrate_kbps", 0),
                                  detected_codec=check.get("codec") or "lossy")
            rows.append((uid, spath, stat.st_mtime, stat.st_size, info["codec"], info["bitrate_kbps"],
                         info["duration"], tier, TIER_LOSSLESS, info.get("source"), info.get("source_quality"),
                         info.get("source_codec"), info.get("source_bitrate_kbps", 0), info.get("file_id"),
                         sha256, info.get("artist"), info.get("title")))

    # A stored verdict can disappear during reanalysis or an index error. Only a
    # newly published verdict for the same path can take a row off the list here.
    cleared = {str(root / rel) for rel, check in verdicts.items()
               if not lossless_check.is_transcode(check)
               and (folders is None or lossless_check.album_folder(rel) in folders)}
    with db_conn() as conn:
        conn.executemany("""INSERT INTO upgrade_candidates
            (user_id,path,mtime,file_size,codec,bitrate_kbps,duration,file_tier,target_tier,
             source,source_quality,source_codec,source_bitrate_kbps,file_id,content_sha256,
             artist,title,below_target,album_candidate)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,1)
            ON CONFLICT(user_id,path) DO UPDATE SET
                mtime=excluded.mtime, file_size=excluded.file_size, codec=excluded.codec,
                bitrate_kbps=excluded.bitrate_kbps, duration=excluded.duration,
                file_tier=excluded.file_tier, target_tier=excluded.target_tier, below_target=1,
                source=excluded.source, source_quality=excluded.source_quality,
                source_codec=excluded.source_codec, source_bitrate_kbps=excluded.source_bitrate_kbps,
                file_id=excluded.file_id, content_sha256=excluded.content_sha256,
                artist=excluded.artist, title=excluded.title, album_candidate=1,
                album_verified=0, found_searched=0, found_at=NULL, found_source=NULL,
                dismissed=0, dismissed_mtime=NULL, upgrade_state='none', upgrade_reason=NULL,
                last_scanned=CURRENT_TIMESTAMP""", rows)
        conn.executemany("DELETE FROM upgrade_candidates WHERE user_id=? AND id=? AND album_candidate=1",
                         [(uid, known[path]["id"]) for path in cleared & known.keys()])
        candidate_ids = [row[0] for row in conn.execute(
            "SELECT id, path FROM upgrade_candidates WHERE user_id=? AND album_candidate=1 "
            "AND below_target=1 AND dismissed=0", (uid,)
        ) if row[1] in flagged]
        conn.commit()
    return candidate_ids


def scan_user_library(user_id: str | None = None) -> dict:
    """Scan one user's eligible library and refresh their upgrade_candidates rows.

    Returns a small summary dict. Network-free, never modifies audio files.
    """
    if not get_setting_bool("enable_track_upgrades", False, user_id=user_id):
        return {"scanned": 0, "eligible": 0, "below_target": 0,
                "skipped_unchanged": 0, "from_index": 0}
    with _album_copy_lock:
        _expire_album_copies()

    uid = _norm_user(user_id)
    tgt = target_tier(user_id)

    dirs = [get_singles_dir(user_id)]
    pl = get_playlists_dir(user_id)
    if pl:
        dirs.append(pl)

    # The interval scan used to be deliberately deep, re-probing and re-hashing
    # every file on the theory that someone might replace one while preserving
    # its path and timestamps. Correct, and ruinously expensive: it pulled the
    # entire library across the mount every single day to discover that nothing
    # had happened. Size and mtime now gate the expensive work. Every organiser
    # that rewrites a file bumps its mtime, so the deep pass is reserved for
    # files that actually look different.
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM upgrade_candidates WHERE user_id = ?",
            (uid,),
        ).fetchall()
    album_paths = {r["path"] for r in rows if r["album_candidate"]}
    rows = [r for r in rows if not r["album_candidate"]]
    cache = {r["path"]: r for r in rows}
    cache_by_file_id = {r["file_id"]: r for r in rows if r["file_id"]}
    # FLACs the lossless check judged probable transcodes, by path. Only while
    # the check is on: switching it off is how to stop acting on its verdicts.
    detected = _detected_transcodes(user_id)

    seen: set[str] = set()
    seen_ids: set[int] = set()
    scanned = eligible = below = skipped = from_index = 0

    # Row writes are queued and committed in batches. SQLite in WAL mode fsyncs
    # on every commit, and this loop used to commit once per file, so a library
    # that had not changed since yesterday still cost one fsync per track to say
    # so. A batch that dies mid-flush loses only that batch, and the next scan
    # rebuilds it from the disk anyway, which is a bargain at the price.
    pending: list[tuple[str, tuple, bool]] = []

    def flush_pending():
        """Commit everything queued so far, collecting new row IDs as we go."""
        if not pending:
            return
        with db_conn() as conn:
            for sql, params, capture_id in pending:
                cur = conn.execute(sql, params)
                if capture_id:
                    seen_ids.add(cur.lastrowid)
            conn.commit()
        pending.clear()

    def queue_write(sql, params, capture_id=False):
        pending.append((sql, params, capture_id))
        if len(pending) >= UPGRADE_SCAN_WRITE_BATCH:
            flush_pending()

    # One reader, held open for the whole walk. A fresh connection per file
    # would have quietly eaten a decent slice of what this saves, and twenty
    # thousand of anything adds up. An unavailable index simply answers None
    # to everything, which lands us back on the probe we used to do anyway.
    with library_index.probe_hints() as indexed:
        for d in dirs:
            for path, st in _iter_audio_files(d):
                if not _upgrades_still_on(user_id):
                    print("Upgrade scan stopped because Track Upgrades was switched off")
                    flush_pending()
                    return {
                        "scanned": scanned,
                        "eligible": eligible,
                        "below_target": below,
                        "skipped_unchanged": skipped,
                        "from_index": from_index,
                        "scrubbed": 0,
                        "cancelled": True,
                    }
                spath = str(path)
                if spath in album_paths:
                    continue
                scanned += 1
                mtime = st.st_mtime
                cached = cache.get(spath)

                if _looks_unchanged(cached, st):
                    # The file is where we left it, at the size and timestamp we left
                    # it. The target tier may still have moved under it, so re-rank
                    # from the columns we already hold and leave the disk alone.
                    eligible += 1
                    skipped += 1
                    seen.add(spath)
                    seen_ids.add(cached["id"])
                    file_tier = effective_tier(
                        cached["codec"],
                        cached["bitrate_kbps"],
                        cached["source_quality"],
                        cached["source_codec"],
                        cached["source_bitrate_kbps"] or 0,
                        detected_codec=detected.get(spath),
                    )
                    is_below = 1 if file_tier < tgt else 0
                    below += is_below
                    queue_write(
                        """UPDATE upgrade_candidates
                           SET file_tier=?, target_tier=?, below_target=?,
                               last_scanned=CURRENT_TIMESTAMP
                           WHERE user_id=? AND id=?""",
                        (file_tier, tgt, is_below, uid, cached["id"]),
                    )
                    continue

                # The index opened this file on its last pass and wrote down
                # what it found, so a row carrying this exact size and mtime is
                # as good as the probe that produced it. Which matters because
                # most of a real library is not ours and never will be, and we
                # used to reopen all of it daily to rediscover that: 1,287 of
                # the 1,673 files in this scan's scope on Karl's library, and
                # 31.4 seconds of the 33.6 a pass used to take.
                info = indexed(path, st)
                if info is None:
                    info = probe_file(path)
                else:
                    from_index += 1
                if info is None or not (info.get("source") or spath in detected):
                    # Not our file (or unreadable). Drop any stale row and move
                    # on. A FLAC the lossless check caught passing off lossy
                    # audio is the exception: whoever put it there, it is
                    # exactly what an upgrade is for.
                    if cached is not None:
                        queue_write(
                            "DELETE FROM upgrade_candidates WHERE user_id=? AND path=?",
                            (uid, spath),
                        )
                    continue

                if cached is None and info.get("file_id"):
                    cached = cache_by_file_id.get(info["file_id"])
                    if cached is not None:
                        # Same tagged file, moved within a configured library root.
                        queue_write(
                            "UPDATE upgrade_candidates SET path=? WHERE user_id=? AND id=?",
                            (spath, uid, cached["id"]),
                        )

                eligible += 1
                seen.add(spath)
                if cached is not None:
                    seen_ids.add(cached["id"])
                file_tier = effective_tier(
                    info["codec"],
                    info["bitrate_kbps"],
                    info.get("source_quality"),
                    info.get("source_codec"),
                    info.get("source_bitrate_kbps", 0),
                    detected_codec=detected.get(spath),
                )
                is_below = 1 if file_tier < tgt else 0
                below += is_below
                try:
                    file_hash = content_sha256(path)
                except OSError:
                    continue

                # Any byte change lapses dismissals and cached network search results.
                dismissed = 0
                dismissed_mtime = None
                unchanged = bool(cached and cached["content_sha256"] == file_hash)
                if unchanged and cached["dismissed"]:
                    dismissed = 1
                    dismissed_mtime = cached["dismissed_mtime"]

                if cached is not None:
                    queue_write(
                        """UPDATE upgrade_candidates SET path=?, mtime=?, file_size=?,
                           codec=?, bitrate_kbps=?, duration=?, file_tier=?, target_tier=?,
                           below_target=?, source=?, source_quality=?, source_codec=?,
                           source_bitrate_kbps=?, file_id=?, content_sha256=?, artist=?,
                           title=?, dismissed=?, dismissed_mtime=?,
                           found_searched=CASE WHEN ? THEN found_searched ELSE 0 END,
                           found_at=CASE WHEN ? THEN found_at ELSE NULL END,
                           found_source=CASE WHEN ? THEN found_source ELSE NULL END,
                           last_scanned=CURRENT_TIMESTAMP WHERE user_id=? AND id=?""",
                        (spath, mtime, st.st_size, info["codec"], info["bitrate_kbps"],
                         info["duration"], file_tier, tgt, is_below, info["source"],
                         info.get("source_quality"), info.get("source_codec"),
                         info.get("source_bitrate_kbps"), info.get("file_id"), file_hash,
                         info["artist"], info["title"], dismissed, dismissed_mtime,
                         unchanged, unchanged, unchanged, uid, cached["id"]),
                    )
                else:
                    # capture_id, because a row we have not pruned is a row the user
                    # still owns; forgetting a new ID here would delete it minutes later.
                    queue_write(
                        """INSERT INTO upgrade_candidates
                           (user_id,path,mtime,file_size,codec,bitrate_kbps,duration,
                            file_tier,target_tier,below_target,source,source_quality,
                            source_codec,source_bitrate_kbps,file_id,content_sha256,
                            artist,title,dismissed,dismissed_mtime,last_scanned)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)""",
                        (uid, spath, mtime, st.st_size, info["codec"], info["bitrate_kbps"],
                         info["duration"], file_tier, tgt, is_below, info["source"],
                         info.get("source_quality"), info.get("source_codec"),
                         info.get("source_bitrate_kbps"), info.get("file_id"), file_hash,
                         info["artist"], info["title"], dismissed, dismissed_mtime),
                        capture_id=True,
                    )

    flush_pending()

    if lossless_check.enabled():
        from library.health import music_root
        root = str(music_root(user_id))
        verdicts = _album_verdicts(root)
        if verdicts:
            _sync_album_candidates(user_id, verdicts)
        if _auto_upgrade_albums(user_id):
            _queue_judged_albums(root, _flagged_album_folders(verdicts))

    # Only prune after a scan that actually saw the roots. An offline/empty NAS
    # must never look like the user deleted their entire library.
    stale_ids = [r["id"] for r in rows if r["id"] not in seen_ids]
    if stale_ids and (scanned > 0 or not rows):
        with db_conn() as conn:
            conn.executemany(
                "DELETE FROM upgrade_candidates WHERE user_id=? AND id=?",
                [(uid, candidate_id) for candidate_id in stale_ids],
            )
            conn.commit()

    return {"scanned": scanned, "eligible": eligible, "below_target": below,
            "skipped_unchanged": skipped, "from_index": from_index,
            "scrubbed": len(stale_ids) if scanned > 0 else 0}


_album_queue: dict[str, set[str]] = {}
_album_queue_lock = threading.Lock()
_album_worker_running = False


def album_judged(root: str, folder: str) -> None:
    """Queue an upgrade refresh after the analyser publishes an album's verdicts."""
    _queue_judged_albums(root, {folder})


def _queue_judged_albums(root: str, folders: set[str]) -> None:
    global _album_worker_running
    if not folders:
        return
    with _album_queue_lock:
        _album_queue.setdefault(root, set()).update(folders)
        if _album_worker_running:
            return
        _album_worker_running = True
    spawn_daemon_thread(_process_judged_albums)


def _auto_upgrade_albums(user_id: str | None) -> bool:
    return _upgrades_still_on(user_id) and lossless_check.enabled() and get_setting_bool(
        "auto_upgrade_album_tracks", False, user_id=user_id,
    )


def _flagged_album_folders(verdicts: dict) -> set[str]:
    return {folder for rel, check in verdicts.items() if lossless_check.is_transcode(check)
            and (folder := lossless_check.album_folder(rel))}


def wake_album_upgrades() -> None:
    """Queue already analysed albums when automatic album upgrades are enabled."""
    from library.health import _eligible_user_ids, music_root

    roots = {str(music_root(user_id)) for user_id in _eligible_user_ids() if _auto_upgrade_albums(user_id)}
    for root in roots:
        _queue_judged_albums(root, _flagged_album_folders(_album_verdicts(root)))


def _process_judged_albums() -> None:
    from library.health import _eligible_user_ids, music_root

    global _album_worker_running
    while True:
        with _album_queue_lock:
            if not _album_queue:
                _album_worker_running = False
                return
            pending = dict(_album_queue)
            _album_queue.clear()
        for user_id in _eligible_user_ids():
            root = str(music_root(user_id))
            if root not in pending or not _upgrades_still_on(user_id) or not lossless_check.enabled():
                continue
            try:
                verdicts = _album_verdicts(root)
                if not verdicts:
                    continue
                ids = _sync_album_candidates(user_id, verdicts, pending[root])
                for candidate_id in ids:
                    if not _auto_upgrade_albums(user_id):
                        break
                    proposal = search_candidate(user_id, candidate_id)
                    if proposal and proposal["album_verified"] and _auto_upgrade_albums(user_id):
                        perform_upgrade(user_id, candidate_id, rescan=False, automatic=True)
            except Exception as error:
                print(f"Album upgrades: refresh failed for {root}: {error}")


def get_candidates(user_id: str | None = None, below_only: bool = True,
                   include_dismissed: bool = False) -> list[dict]:
    """Return the cached scan rows for a user, newest scan first."""
    uid = _norm_user(user_id)
    clauses = ["user_id = ?"]
    params: list = [uid]
    if below_only:
        clauses.append("below_target = 1")
    if not include_dismissed:
        clauses.append("dismissed = 0")
    where = " AND ".join(clauses)
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"SELECT path, codec, bitrate_kbps, duration, file_tier, target_tier, "
            f"below_target, source, artist, title, dismissed, upgrade_state, last_scanned "
            f"FROM upgrade_candidates WHERE {where} ORDER BY last_scanned DESC",
            params,
        ).fetchall()
    return [dict(r) for r in rows]


# =============================================================================
# Phase 2a: per-candidate upgrade search (on demand, user-driven, read-only)
# =============================================================================

def _estimate_result_tier(result: dict) -> tuple[int, bool]:
    """Best-effort (tier, verified) for a search result before downloading.

    Each source says what it can about its own quality: verified when it knows
    up front (Monochrome), an estimate otherwise, confirmed only by the Phase 2b
    download-and-compare. A source we no longer know gets a cautious guess.
    """
    registered = sources.get(result.get("source"))
    if registered is None:
        return TIER_LOSSY_320, False
    return registered.estimate_tier(result)


def _candidate_public(row, user_id: str | None = None) -> dict:
    """Shape a candidate row for the API/UI."""
    d = dict(row)
    d["filename"] = Path(d["path"]).name
    d.update(upgrade_output_profile(user_id))
    if d.get("album_candidate"):
        d.update(upgrade_conversion_enabled=False, upgrade_output_label="Keep source format")
        if d.get("found_at") and time.time() - float(d["found_at"]) >= UPGRADE_SEARCH_TTL_SECONDS:
            d.update(found_searched=0, found_source=None, album_verified=0)
    return d


def _album_proposal(row, result: dict) -> dict:
    return {**dict(row), **{f"found_{key}": result.get(key) for key in (
        "source", "quality", "video_id", "source_url", "slskd_username", "slskd_filename", "slskd_size",
    )}}


def search_candidate(user_id: str | None, candidate_id: int, force: bool = False) -> dict | None:
    """Find the best better-than-current copy for one candidate; cache it (TTL).

    Returns the refreshed candidate dict, or None if the id doesn't exist. Hits the
    network via search_all, so callers should rate-limit (the UI does, one row at a time).
    """
    uid = _norm_user(user_id)
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM upgrade_candidates WHERE user_id=? AND id=?", (uid, candidate_id)
        ).fetchone()
    if row is None:
        return None

    album = bool(row["album_candidate"])
    if album and not _album_original_is_flagged(user_id, Path(row["path"])):
        return _candidate_public({**dict(row), "found_source": None, "album_verified": 0}, user_id)

    # Serve cached result while it's fresh.
    if not force and row["found_searched"] and row["found_at"]:
        try:
            if time.time() - float(row["found_at"]) < UPGRADE_SEARCH_TTL_SECONDS:
                return _candidate_public(row, user_id)
        except (TypeError, ValueError):
            pass

    artist = row["artist"] or ""
    title = row["title"] or ""
    if not (artist or title):
        try:
            from core.utils import extract_artist_title
            a, t = extract_artist_title(Path(row["path"]).stem, "")
            artist, title = a or "", t or ""
        except Exception:
            pass
    query = f"{artist} - {title}".strip(" -") or Path(row["path"]).stem
    file_tier = row["file_tier"] or 0
    expected_dur = row["duration"] or None

    ranked = []
    try:
        from search.engine import search_all
        from toolkit.matching import compute_match_confidence
        # The sources this user has switched on, slow ones (Soulseek) included:
        # an upgrade search is background work and can wait for them.
        allowed = [sid for sid, source in sources.SOURCES.items() if source.enabled(user_id=user_id)]
        results, _ = search_all(query, 8, sources=allowed, include_slow=True,
                                slot_wait=SEARCH_SLOT_WAIT_AUTOMATED)
    except Exception as e:
        print(f"Upgrade search failed for candidate {candidate_id}: {e}")
        results = []

    for r in results:
        tier, verified = _estimate_result_tier(r)
        if tier <= file_tier or (album and (tier != TIER_LOSSLESS or r.get("source") == row["source"])):
            continue  # not actually better than what's on disk
        cand_title = r.get("title") or ""
        # The artist a source parsed beats its "channel": for Soulseek that is the
        # peer sharing the file, and "flacgoblin" scored every FLAC out (GitLab #116).
        cand_artist = r.get("artist") or r.get("channel") or ""
        try:
            cand_dur = float(r.get("duration") or 0) or None
        except (TypeError, ValueError):
            cand_dur = None
        conf, _ = compute_match_confidence(
            artist or None, title or None, cand_title, cand_artist,
            candidate_duration_s=cand_dur, expected_duration_s=expected_dur, query=query,
        )
        if conf < UPGRADE_MATCH_FLOOR:
            continue
        ranked.append({"tier": tier, "verified": verified, "confidence": conf, "result": r})

    ranked.sort(key=lambda c: (c["tier"], c["result"].get("relevance_score", 0) or 0), reverse=True)
    best = ranked[0] if ranked else None
    if album:
        best = None
        for candidate in ranked[:3]:
            proposed = _album_proposal(row, candidate["result"])
            outcome = _perform_upgrade(user_id, candidate_id, row_override=proposed, verify_only=True)
            if outcome.get("status") == "verified":
                best = candidate
                break

    with db_conn() as conn:
        if best:
            r = best["result"]
            if _proposal_key(r) != _proposal_key_of_row(row):
                # A different copy from the one last tried: whatever went wrong
                # with that one says nothing about this one.
                conn.execute(
                    "UPDATE upgrade_candidates SET upgrade_state='none', upgrade_reason=NULL "
                    "WHERE user_id=? AND id=? AND upgrade_state IN ('rejected', 'error')",
                    (uid, candidate_id),
                )
            conn.execute(
                """UPDATE upgrade_candidates SET found_searched=1, found_at=?,
                   found_source=?, found_quality=?, found_tier=?, found_confidence=?, found_verified=?,
                   found_video_id=?, found_source_url=?, found_slskd_username=?,
                   found_slskd_filename=?, found_slskd_size=?, album_verified=?
                   WHERE user_id=? AND id=? AND content_sha256 IS ?""",
                (time.time(), r.get("source"), r.get("quality"), best["tier"],
                 round(best["confidence"], 3), 1 if best["verified"] else 0,
                 r.get("video_id"), r.get("source_url"), r.get("slskd_username"),
                 r.get("slskd_filename"), r.get("slskd_size"), int(album), uid, candidate_id, row["content_sha256"]),
            )
        else:
            conn.execute(
                """UPDATE upgrade_candidates SET found_searched=1, found_at=?,
                   found_source=NULL, found_quality=NULL, found_tier=NULL, found_confidence=NULL,
                   found_verified=0, found_video_id=NULL, found_source_url=NULL,
                   found_slskd_username=NULL, found_slskd_filename=NULL, found_slskd_size=NULL, album_verified=0
                   WHERE user_id=? AND id=? AND content_sha256 IS ?""",
                (time.time(), uid, candidate_id, row["content_sha256"]),
            )
        conn.commit()
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM upgrade_candidates WHERE user_id=? AND id=?", (uid, candidate_id)
        ).fetchone()
    return _candidate_public(row, user_id) if row is not None else None


# What Upgrade All takes on: rows below target with a copy proposed, minus the
# ones whose proposed copy was already tried and turned down.
_UPGRADE_ALL_WHERE = (
    "user_id=? AND below_target=1 AND dismissed=0 AND found_source IS NOT NULL "
    "AND upgrade_state != 'rejected'"
)


def _proposal_key(result: dict) -> tuple:
    """What makes a proposed copy the same copy. Not the Soulseek peer: the same
    file shared by someone else is still the same file, with the same length."""
    filename = (result.get("slskd_filename") or "").replace("\\", "/").rsplit("/", 1)[-1]
    return (result.get("source"), result.get("video_id") or None, result.get("source_url") or None,
            filename or None, result.get("slskd_size") or None)


def _proposal_key_of_row(row) -> tuple:
    return _proposal_key({
        "source": row["found_source"], "video_id": row["found_video_id"],
        "source_url": row["found_source_url"], "slskd_filename": row["found_slskd_filename"],
        "slskd_size": row["found_slskd_size"],
    })


def get_candidates_page(user_id: str | None, page: int = 1, per_page: int = 10,
                        include_dismissed: bool = False) -> dict:
    """A stable, paginated slice of below-target candidates for the Watched Upgrades view."""
    uid = _norm_user(user_id)
    page = max(1, int(page or 1))
    per_page = max(1, min(50, int(per_page or 10)))
    clauses = ["user_id=?", "below_target=1"]
    params: list = [uid]
    if not include_dismissed:
        clauses.append("dismissed=0")
    # Once we've actually looked and found nothing, there's no path to an upgrade;
    # keep the row out rather than showing a dead end forever. A not-yet-searched
    # row (found_searched=0) still belongs here, we just don't know yet.
    clauses.append("(NOT (found_searched=1 AND found_source IS NULL) OR (album_candidate=1 AND found_at<?))")
    params.append(time.time() - UPGRADE_SEARCH_TTL_SECONDS)
    show_albums = lossless_check.enabled()
    clauses.append("(album_candidate=0 OR ?)")
    params.append(show_albums)
    where = " AND ".join(clauses)
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        total = conn.execute(
            f"SELECT COUNT(*) AS c FROM upgrade_candidates WHERE {where}", params
        ).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM upgrade_candidates WHERE {where} "
            f"ORDER BY artist COLLATE NOCASE, title COLLATE NOCASE, path LIMIT ? OFFSET ?",
            params + [per_page, (page - 1) * per_page],
        ).fetchall()
        ready = conn.execute(
            f"SELECT COUNT(*) AS c FROM upgrade_candidates WHERE {_UPGRADE_ALL_WHERE} AND (album_candidate=0 OR ?)",
            (uid, show_albums),
        ).fetchone()["c"]
    pages = (total + per_page - 1) // per_page if total else 0
    return {"items": [_candidate_public(r, user_id) for r in rows], "total": total,
            "page": page, "per_page": per_page, "pages": pages, "ready": ready}


def dismiss_candidate(user_id: str | None, candidate_id: int) -> bool:
    """Dismiss a candidate. Keyed to current mtime, so a later file change re-surfaces it."""
    uid = _norm_user(user_id)
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT mtime FROM upgrade_candidates WHERE user_id=? AND id=?", (uid, candidate_id)
        ).fetchone()
        if row is None:
            return False
        conn.execute(
            "UPDATE upgrade_candidates SET dismissed=1, dismissed_mtime=? WHERE user_id=? AND id=?",
            (row["mtime"], uid, candidate_id),
        )
        conn.commit()
    return True


# =============================================================================
# Phase 2b: download + verify + swap (the file-touching half)
# =============================================================================

# Same-recording gates. Deliberately strict: we are replacing the user's file.
UPGRADE_DURATION_TOLERANCE_S = 5.0      # plus a 5% allowance for long tracks
UPGRADE_SWAP_MATCH_FLOOR = 0.72         # higher than the search floor
UPGRADE_FP_SIMILARITY_FLOOR = 0.65      # Chromaprint bit-similarity; ~0.5 is noise


def _quarantine_dir() -> Path:
    from core.constants import DB_PATH
    d = DB_PATH.parent / ".upgrade_quarantine"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _quarantine_path_for(name: str) -> Path:
    """Where a file called `name` goes in quarantine: stamped, and never onto an earlier arrival.

    The stamp is per second, so two same-named files bumped in one second would
    otherwise land on each other and shutil.move would quietly pick a winner.
    """
    from datetime import datetime
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    folder = _quarantine_dir()
    candidate = folder / f"{stamp}__{name}"
    n = 2
    while candidate.exists():
        candidate = folder / f"{stamp}_{n}__{name}"
        n += 1
    return candidate


def _fpcalc_raw(path: Path) -> tuple[float, list[int]] | None:
    """(duration, raw Chromaprint fingerprint ints) for a file, or None."""
    import json
    import subprocess
    try:
        out = subprocess.run(
            ["fpcalc", "-raw", "-json", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        if out.returncode != 0:
            return None
        data = json.loads(out.stdout)
        return float(data.get("duration") or 0), list(data.get("fingerprint") or [])
    except Exception:
        return None


def _fingerprint_similarity(fa: list[int], fb: list[int]) -> float:
    """Best bit-similarity (0..1) of two raw fingerprints over a small offset search.

    Same recording at different qualities scores ~0.85+; unrelated tracks sit near the
    0.5 noise floor, so the floor cleanly separates them. Capped in length for speed.
    """
    if not fa or not fb:
        return 0.0
    cap = 600
    fa, fb = fa[:cap], fb[:cap]
    best = 0.0
    for off in range(-25, 26):
        x = fa[off:] if off >= 0 else fa
        y = fb if off >= 0 else fb[-off:]
        n = min(len(x), len(y))
        if n < 40:
            continue
        errors = 0
        for i in range(n):
            errors += bin(x[i] ^ y[i]).count("1")
        sim = 1.0 - errors / (32.0 * n)
        if sim > best:
            best = sim
    return best


def _download_candidate_to_staging(user_id: str | None, row, staging_dir: Path) -> tuple[Path | None, str]:
    """Download the proposed upgrade into a staging dir using the normal pipeline.

    Reuses process_download / process_slskd_download with override_dir=staging so we get
    all the source-specific handling and quality probing for free, then we take the file
    out of staging ourselves. Returns (file, job_id); the caller decides the job row's
    fate once it knows whether the swap actually went ahead, so a genuine upgrade leaves
    a normal Queue history entry instead of vanishing without a trace.
    """
    from downloads.jobs import insert_job, new_job_id
    from downloads.worker_slskd import process_slskd_download
    from downloads.worker_ytdlp import process_download

    source = row["found_source"]
    video_id = row["found_video_id"] or ""
    source_url = row["found_source_url"]
    artist = row["artist"] or ""
    title = row["title"] or Path(row["path"]).stem
    convert = not dict(row).get("album_candidate") and get_setting_bool("default_convert_audio", False, user_id=user_id)
    job_id = new_job_id()
    staging_dir.mkdir(parents=True, exist_ok=True)

    with db_conn() as conn:
        insert_job(
            conn, job_id, user_id=user_id,
            video_id=video_id, title=title, artist=artist, status="queued",
            download_type="upgrade", source=source,
            slskd_username=row["found_slskd_username"],
            slskd_filename=row["found_slskd_filename"],
            slskd_size=row["found_slskd_size"],
            convert_audio=int(convert), source_url=source_url,
            override_dir=str(staging_dir),
        )
        conn.commit()

    try:
        if sources.pipeline_of(source) == "slskd":
            process_slskd_download(
                job_id, row["found_slskd_username"], row["found_slskd_filename"],
                artist, title, convert, user_id=user_id,
                override_dir=str(staging_dir), slskd_size=row["found_slskd_size"],
                skip_dupe_check=True,
            )
        else:
            process_download(
                job_id, video_id, convert, source_url=source_url,
                user_id=user_id, override_dir=str(staging_dir), skip_dupe_check=True,
            )
    except Exception as e:
        print(f"Upgrade download error (candidate {row['id']}): {e}")

    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        j = conn.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
        status = j["status"] if j else None

    files = [p for p in staging_dir.rglob("*")
             if p.is_file() and p.suffix.lower() in _AUDIO_EXTS]
    if status == "completed" and files:
        return max(files, key=lambda p: p.stat().st_mtime), job_id
    return None, job_id


def _m3u_files_to_check(user_id: str | None, track: Path) -> list[Path]:
    """The M3Us that can point at a library file, found without walking the library.

    They live in the Playlists folder (anywhere under it, as the playlist editor
    sees it, unless it is the music root itself, where only the top level counts),
    at the top of Singles, in any watched playlist's or bulk import's custom folder,
    and beside the track (album M3Us sit in their album folder).
    """
    from core.settings import resolve_custom_subdir

    music_dir = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))
    found: dict[str, Path] = {}

    def _add(folder: Path | None, recursive: bool = False) -> None:
        if not folder or not folder.is_dir():
            return
        if recursive:
            for dirpath, _dirs, names in os.walk(folder):
                for name in names:
                    if name.lower().endswith(".m3u"):
                        found.setdefault(os.path.normpath(os.path.join(dirpath, name)), Path(dirpath) / name)
        else:
            for m3u in folder.glob("*.m3u"):
                found.setdefault(os.path.normpath(m3u), m3u)

    playlists_dir = get_playlists_dir(user_id)
    _add(playlists_dir, recursive=bool(playlists_dir) and os.path.normpath(playlists_dir) != os.path.normpath(music_dir))
    _add(get_singles_dir(user_id))
    _add(track.parent)
    # Custom folders come from watched playlists and from bulk imports aimed at
    # one (an import that is not a watched playlist still writes its M3U there).
    for table in ("watched_playlists", "bulk_imports"):
        try:
            with db_conn() as conn:
                rows = conn.execute(
                    f"SELECT DISTINCT custom_subdir, user_id FROM {table} "
                    "WHERE custom_subdir IS NOT NULL AND custom_subdir != '' "
                    "AND (user_id IS ? OR user_id IS NULL)",
                    (user_id,),
                ).fetchall()
            for custom_subdir, owner in rows:
                try:
                    _add(resolve_custom_subdir(custom_subdir, user_id=owner))
                except Exception:
                    continue
        except Exception:
            pass
    return [m for m in found.values() if m.is_file() and not m.is_symlink()]


def _matching_m3u_entries(lines, m3u: Path, old_path: Path, music_dir: Path):
    """Yield filename spans for the entries a replacement can safely repoint."""
    from urllib.parse import unquote
    from library.playlist_files import resolve_entry

    target = os.path.normpath(old_path)
    for index, line in enumerate(lines):
        body = line.rstrip("\r\n")
        stripped = body.strip()
        if not stripped or stripped.startswith("#"):
            continue
        path, _state = resolve_entry(stripped, m3u.parent, music_dir)
        if path is None or os.path.normpath(path) != target:
            continue
        is_url = "://" in stripped
        cut = max(body.rfind("/"), body.rfind("\\")) + 1
        tail = body[cut:].strip()
        if (unquote(tail) if is_url else tail) == old_path.name:
            yield index, cut, len(body), is_url


def playlists_referencing_track(user_id: str | None, track: Path) -> list[dict]:
    """List the managed playlists that use this file without opening them for writing."""
    from library.playlist_files import m3u_encoding

    music_dir = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))
    results = []
    for m3u in _m3u_files_to_check(user_id, track):
        try:
            relative = m3u.relative_to(music_dir)
            if not m3u.resolve().is_relative_to(music_dir.resolve()):
                continue
            raw = m3u.read_bytes()
        except (OSError, ValueError):
            continue
        text = raw.decode(m3u_encoding(raw), errors="surrogateescape")
        count = sum(1 for _ in _matching_m3u_entries(text.splitlines(), m3u, track, music_dir))
        if count:
            results.append({"path": relative.as_posix(), "name": m3u.stem, "entries": count})
    return sorted(results, key=lambda result: (result["name"].casefold(), result["path"]))


def _fix_m3u_references(user_id: str | None, old_path: Path, new_path: Path) -> bool:
    """Best-effort: repoint playlist entries at an upgraded file whose name changed.

    Only a line that actually resolves to old_path is touched, and only its
    filename part, so `Home.mp3` in somebody else's folder and `The Home.mp3`
    are left alone and relative stays relative. The rest of the file goes back
    byte for byte (encoding, BOM, line endings), via a temp file and a rename.
    """
    if old_path.name == new_path.name:
        return True
    complete = True
    try:
        from urllib.parse import quote
        from downloads.m3u import m3u_lock
        from library.playlist_files import _atomic_write, m3u_encoding, encode_m3u

        music_dir = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))
        for m3u in _m3u_files_to_check(user_id, old_path):
            try:
                with m3u_lock(m3u):
                    raw = m3u.read_bytes()
                    # Decoded in its own encoding, so a Latin-1 Café matches Café.
                    encoding = m3u_encoding(raw)
                    text = raw.decode(encoding, errors="surrogateescape")
                    lines = text.splitlines(keepends=True)
                    changed = False
                    for i, cut, end, is_url in _matching_m3u_entries(lines, m3u, old_path, music_dir):
                        line = lines[i]
                        new_tail = quote(new_path.name) if is_url else new_path.name
                        lines[i] = line[:cut] + new_tail + line[end:]
                        changed = True
                    if changed:
                        _atomic_write(m3u, encode_m3u("".join(lines), encoding))
            except Exception:
                complete = False
    except Exception:
        complete = False
    return complete


_swap_lock = threading.Lock()


def swap_staged_audio(user_id: str | None, current: Path, staged: Path, original_hash: str,
                      current_info: dict, artist: str, title: str, *, keep_recording_ids: bool = True) -> dict:
    """Install verified staged audio, keeping the old file available to restore."""
    with _swap_lock:
        return _swap_staged_audio(user_id, current, staged, original_hash, current_info,
                                  artist, title, keep_recording_ids)


def _swap_staged_audio(user_id, current, staged, original_hash, current_info, artist, title,
                       keep_recording_ids):
    uid = _norm_user(user_id)
    # The download may have taken minutes. Recheck the live file immediately
    # before touching it to close the time-of-check/time-of-use window.
    try:
        if not current.exists() or content_sha256(current) != original_hash:
            return {"status": "error", "_rescan": True,
                    "reason": "Original file changed while the upgrade downloaded; swap aborted"}
    except OSError:
        return {"status": "error",
                "reason": "Original file could not be revalidated before swap"}

    # 3) All gates passed. Quarantine the old file, swap the new one into its place.
    new_path = current.with_suffix(staged.suffix)
    import shutil
    # A format change lands beside the old file under a new extension. If
    # something already sits there (a FLAC from Lidarr next to the MP3, say)
    # the move would overwrite it unquarantined, so refuse before touching anything.
    if new_path != current and os.path.lexists(new_path) and not (
        os.path.exists(new_path) and os.path.samefile(new_path, current)
    ):
        return {"status": "error",
                "reason": f"{new_path.name} already exists beside the original; "
                          f"swap aborted, nothing was changed"}
    quarantined = _quarantine_path_for(current.name)
    shutil.move(str(current), str(quarantined))
    try:
        shutil.move(str(staged), str(new_path))
    except Exception as e:
        # Swap failed mid-flight: restore the original so we never lose the file.
        shutil.move(str(quarantined), str(current))
        return {"status": "error", "reason": f"Swap failed, original restored: {e}"}

    try:
        with db_conn() as conn:
            conn.execute(
                """INSERT INTO upgrade_quarantine
                   (user_id, quarantine_path, original_path, replaced_by_path,
                    artist, title, file_size)
                   VALUES (?,?,?,?,?,?,?)""",
                (uid, str(quarantined), str(current), str(new_path),
                 artist, title, quarantined.stat().st_size),
            )
            conn.commit()
    except Exception as e:
        shutil.move(str(new_path), str(staged))
        shutil.move(str(quarantined), str(current))
        print(f"Quarantine tracking failed for {current.name}: {e}")
        return {"status": "error", "reason": "Could not record the original for undo. The original was restored."}

    # Keep the library entry's identity (artist/title/album); the download
    # already stamped SOURCE/SOURCE_QUALITY. current_info was read from the
    # original file before it went to quarantine, so this survives even if
    # the new copy's own tags (or lack thereof) disagree.
    try:
        from metadata.tags import apply_metadata_to_file
        apply_metadata_to_file(
            new_path, artist or "", title or new_path.stem,
            album=current_info.get("album") or "",
            album_artist=current_info.get("album_artist") or None,
            track_number=current_info.get("track_no"), disc_number=current_info.get("disc_no"),
        )
        # The original's MusicBrainz IDs, not whatever the download looked
        # up: same album ID keeps it in its album, same recording ID keeps
        # its play count in Navidrome.
        from metadata.tags import MB_ALL_TAGS, read_musicbrainz_tags, write_musicbrainz_tags
        if keep_recording_ids:
            write_musicbrainz_tags(new_path, read_musicbrainz_tags(quarantined), clear=MB_ALL_TAGS)
    except Exception as e:
        print(f"Retagging the upgraded {new_path.name} failed: {e}")

    # Not a move as far as the index is concerned: the file now sitting at
    # new_path is a different file with a different codec, bitrate and, after
    # the retagging above, possibly different tags. So the old row goes and a
    # fresh one is read, rather than carrying yesterday's facts to a new home.
    library_index.remove_file(current)
    library_index.index_file(new_path)

    playlists_updated = _fix_m3u_references(user_id, current, new_path)
    # All three, same as every other completed-download site. This used to
    # poke Navidrome only, so Jellyfin and Plex users were left staring at
    # the old file's tags until their next scheduled scan wandered past.
    try:
        from downloads.media_servers import (
            trigger_navidrome_scan, trigger_jellyfin_scan, trigger_plex_scan,
        )
        trigger_navidrome_scan(user_id=user_id)
        trigger_jellyfin_scan(user_id=user_id)
        trigger_plex_scan(user_id=user_id)
    except Exception:
        pass

    return {"status": "upgraded", "path": str(new_path), "quarantined": str(quarantined),
            "playlists_updated": playlists_updated is not False}


def perform_upgrade(user_id: str | None, candidate_id: int, force: bool = False,
                    rescan: bool = True, automatic: bool = False) -> dict:
    """Download the proposed copy, verify it, and (only if safe) swap it in.

    The outcome and its reason are written to the row, so the list can say what
    happened. A rejected row is left out of Upgrade All until a search proposes a
    different copy. rescan=False leaves any library rescan the attempt calls for
    to the caller, flagged as "needs_rescan": Upgrade All does one at the end,
    because a rescan part-way through rewrote the rows it had yet to reach.
    """
    result = (_perform_upgrade(user_id, candidate_id, force, automatic=True)
              if automatic else _perform_upgrade(user_id, candidate_id, force))
    if result.pop("_rescan", False):
        if rescan:
            scan_user_library(user_id)
        else:
            result["needs_rescan"] = True
    status = result.get("status")
    if status in ("rejected", "error") and result.get("reason") != "Candidate not found":
        # "Already at target" put the row right and took it off the list; it is
        # not a rejection to remember.
        state = None if result.get("at_target") else status
        _set_upgrade_state(_norm_user(user_id), candidate_id, state or "none",
                           None if state is None else result.get("reason"))
    return result


def _album_original_is_flagged(user_id: str | None, path: Path) -> bool:
    from library.health import music_root

    if not lossless_check.enabled() or not authoritative_audio_file(str(path), user_id, extensions={".flac"}):
        return False
    root = music_root(user_id)
    try:
        relative = path.relative_to(root).as_posix()
    except ValueError:
        return False
    return lossless_check.is_transcode(_album_verdicts(root).get(relative))


_album_copy_lock = threading.Lock()
_album_copies: dict[tuple, tuple[float, tempfile.TemporaryDirectory, Path]] = {}


def _album_copy_key(row) -> tuple:
    return row["user_id"], row["id"], row["content_sha256"], _proposal_key_of_row(row)


def _expire_album_copies() -> None:
    now = time.monotonic()
    for key in [key for key, (expires, _, _) in _album_copies.items() if expires <= now]:
        _album_copies.pop(key)[1].cleanup()


def _remember_album_copy(row, staged: Path) -> None:
    directory = tempfile.TemporaryDirectory(prefix="mg-album-upgrade-")
    saved = Path(directory.name) / staged.name
    shutil.move(staged, saved)
    key = _album_copy_key(row)
    with _album_copy_lock:
        _expire_album_copies()
        for other in [other for other in _album_copies if other[:2] == key[:2]]:
            _album_copies.pop(other)[1].cleanup()
        _album_copies[key] = (time.monotonic() + UPGRADE_SEARCH_TTL_SECONDS, directory, saved)


def _take_album_copy(row, staging: Path) -> Path | None:
    with _album_copy_lock:
        _expire_album_copies()
        cached = _album_copies.pop(_album_copy_key(row), None)
        if cached is None:
            return None
        _, directory, path = cached
        try:
            return Path(shutil.move(path, staging / path.name))
        except OSError:
            return None
        finally:
            directory.cleanup()


def _perform_upgrade(user_id: str | None, candidate_id: int, force: bool = False, *,
                     row_override=None, verify_only: bool = False, automatic: bool = False) -> dict:
    """Download the proposed copy, verify it, and (only if safe) swap it in.

    Returns {"status": "upgraded"|"rejected"|"error", "reason": ...}. On anything short of
    a clean pass the original file is left exactly as it was; the download is binned.

    force=True skips the same-recording gates (better/duration/match/fingerprint) for when
    the user deliberately wants the proposed copy regardless, e.g. swapping a long YouTube
    edit for the studio cut. The download still has to be valid audio, and the old file
    still goes to quarantine, so a forced mistake is always recoverable.
    """
    uid = _norm_user(user_id)
    row = row_override
    if row is None:
        with db_conn() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM upgrade_candidates WHERE user_id=? AND id=?", (uid, candidate_id)
            ).fetchone()
    if row is None:
        return {"status": "error", "reason": "Candidate not found"}
    if not row["found_source"]:
        return {"status": "error", "reason": "No proposed upgrade to apply"}

    current = Path(row["path"])
    album = bool(row["album_candidate"])
    if album:
        force = False
        if not (verify_only or row["album_verified"]):
            return {"status": "rejected", "reason": "Find a verified album replacement first"}
        if not _album_original_is_flagged(user_id, current):
            return {"status": "rejected", "at_target": True, "reason": "Album track no longer has a lossy verdict"}
    if automatic and (not album or row["dismissed"] or not _auto_upgrade_albums(user_id)):
        return {"status": "skipped", "reason": "Automatic album upgrades are disabled or the track was dismissed"}
    if not current.exists():
        return {"status": "error", "reason": "Original file no longer exists"}
    current_info = probe_file(current)
    if current_info is None:
        return {"status": "error", "reason": "Original file is no longer readable audio"}
    if row["file_id"] and current_info.get("file_id") != row["file_id"]:
        return {"status": "error", "_rescan": True,
                "reason": "Original file was externally replaced; library state refreshed"}
    try:
        original_hash = content_sha256(current)
    except OSError:
        return {"status": "error", "reason": "Original file could not be revalidated"}
    if row["content_sha256"] and original_hash != row["content_sha256"]:
        return {"status": "error", "_rescan": True,
                "reason": "Original file changed since the upgrade search; search again"}

    # Never trust cached quality data at the point of action.
    current_tier = effective_tier(
        current_info["codec"], current_info["bitrate_kbps"],
        current_info.get("source_quality"),
        current_info.get("source_codec"),
        current_info.get("source_bitrate_kbps", 0),
        detected_codec=_detected_transcodes(user_id).get(str(current)),
    )
    if not force and current_tier >= (row["target_tier"] or TIER_LOSSLESS):
        # The row was ranked from stale facts. Put this file's right, rather than
        # rescanning everything: the scan trusted those same facts and left the
        # row exactly where it was, to be refused again on every Upgrade All.
        if not verify_only:
            _refresh_row_quality(uid, candidate_id, current_info, current_tier)
        return {"status": "rejected", "at_target": True,
                "reason": "Original file is already at target quality"}

    staging = Path(tempfile.mkdtemp(prefix=f"upg_{candidate_id}_", dir=str(_quarantine_dir().parent)))
    job_id = None
    upgraded_ok = False
    try:
        staged = _take_album_copy(row, staging) if album and not verify_only else None
        if staged is None:
            staged, job_id = _download_candidate_to_staging(user_id, row, staging)
        if staged is None:
            return {"status": "rejected", "reason": "Download failed or produced no file"}

        info = probe_file(staged)
        if info is None:
            return {"status": "rejected", "reason": "Downloaded file was not readable audio"}

        # 1) Genuinely better than what's on disk (compares the file as it landed).
        staged_tier = effective_tier(
            info["codec"],
            info["bitrate_kbps"],
            info.get("source_quality"),
            info.get("source_codec"),
            info.get("source_bitrate_kbps", 0),
        )
        if not force and staged_tier <= current_tier:
            return {"status": "rejected",
                    "reason": f"Not actually better ({info.get('source_quality') or info['codec']})"}
        if album:
            check = lossless_check.check_download(staged)
            if staged_tier != TIER_LOSSLESS or not check or check.get("verdict") not in {"genuine", "probably_genuine"}:
                return {"status": "rejected", "reason": "Replacement did not pass the Lossless Check"}

        # 2) Same recording: duration, then title/artist confidence, then fingerprint.
        # All of these are skipped on a forced upgrade (the user is overriding identity).
        if not force:
            cur_dur = float(current_info["duration"] or 0)
            new_dur = float(info["duration"] or 0)
            tol = max(UPGRADE_DURATION_TOLERANCE_S, cur_dur * 0.05)
            if cur_dur and new_dur and abs(cur_dur - new_dur) > tol:
                return {"status": "rejected",
                        "reason": f"Duration mismatch ({cur_dur:.0f}s vs {new_dur:.0f}s)"}

            try:
                from toolkit.matching import compute_match_confidence
                conf, _ = compute_match_confidence(
                    row["artist"] or None, row["title"] or None,
                    info.get("title") or "", info.get("artist") or "",
                    candidate_duration_s=new_dur or None, expected_duration_s=cur_dur or None,
                )
            except Exception:
                conf = 1.0  # matching unavailable; lean on duration + fingerprint
            if conf < UPGRADE_SWAP_MATCH_FLOOR:
                return {"status": "rejected", "reason": f"Title/artist match too weak ({conf:.0%})"}

            fp_cur = _fpcalc_raw(current)
            fp_new = _fpcalc_raw(staged)
            if album and not (fp_cur and fp_new):
                return {"status": "rejected", "reason": "Album replacement could not be fingerprinted"}
            if fp_cur and fp_new:
                sim = _fingerprint_similarity(fp_cur[1], fp_new[1])
                if sim < UPGRADE_FP_SIMILARITY_FLOOR:
                    return {"status": "rejected",
                            "reason": f"Fingerprint says different recording ({sim:.0%})"}
            # If fpcalc is unavailable we don't hard-fail; duration + confidence already passed.

        if verify_only:
            _remember_album_copy(row, staged)
            return {"status": "verified"}
        if album and not _album_original_is_flagged(user_id, current):
            return {"status": "skipped", "reason": "Album track no longer has a lossy verdict"}
        if automatic:
            with db_conn() as conn:
                eligible = conn.execute(
                    "SELECT 1 FROM upgrade_candidates WHERE user_id=? AND id=? AND dismissed=0 "
                    "AND album_verified=1 AND content_sha256=?", (uid, candidate_id, original_hash),
                ).fetchone()
            if not eligible or not _auto_upgrade_albums(user_id):
                return {"status": "skipped", "reason": "Automatic upgrades were disabled or the offer changed"}
        swapped = swap_staged_audio(user_id, current, staged, original_hash, current_info, row["artist"], row["title"])
        if swapped["status"] != "upgraded":
            return swapped
        new_path = Path(swapped["path"])
        quarantined = swapped["quarantined"]
        upgraded_ok = True

        # Refresh the candidate row to reflect the upgraded file.
        new_info = probe_file(new_path) or info
        new_tier = effective_tier(
            new_info["codec"],
            new_info["bitrate_kbps"],
            new_info.get("source_quality"),
            new_info.get("source_codec"),
            new_info.get("source_bitrate_kbps", 0),
        )
        # A genuine upgrade can still land short of the target: the fetched copy
        # beats what was there, then convert-audio re-encodes it to something
        # below your tier anyway. The row legitimately stays on the list in that
        # case, so tell the caller rather than letting the UI assume it's gone.
        still_below = new_tier < (row["target_tier"] or TIER_LOSSLESS)
        try:
            st = new_path.stat()
            with db_conn() as conn:
                conn.execute(
                    """UPDATE upgrade_candidates SET path=?, mtime=?, file_size=?, codec=?,
                       bitrate_kbps=?, duration=?, file_tier=?, below_target=?, source=?,
                       source_quality=?, source_codec=?, source_bitrate_kbps=?,
                       file_id=?, content_sha256=?,
                       upgrade_state='upgraded', upgrade_reason=NULL, album_verified=0,
                       found_searched=0, found_source=NULL,
                       found_quality=NULL, found_tier=NULL, found_confidence=NULL,
                       found_verified=0, found_video_id=NULL, found_source_url=NULL,
                       found_slskd_username=NULL, found_slskd_filename=NULL, found_slskd_size=NULL
                       WHERE user_id=? AND id=?""",
                    (str(new_path), st.st_mtime, st.st_size, new_info["codec"],
                     new_info["bitrate_kbps"], new_info["duration"], new_tier,
                     1 if still_below else 0,
                     new_info.get("source") or row["source"],
                     new_info.get("source_quality"), new_info.get("source_codec"),
                     new_info.get("source_bitrate_kbps"), new_info.get("file_id"),
                     content_sha256(new_path), uid, candidate_id),
                )
                conn.commit()
        except Exception as e:
            print(f"Upgrade row refresh failed (candidate {candidate_id}): {e}")

        return {"status": "upgraded", "from": row["found_quality"] or "",
                "path": str(new_path), "quarantined": str(quarantined),
                "still_below_target": still_below,
                "new_quality": new_info.get("source_quality") or new_info["codec"]}
    finally:
        if job_id:
            # A genuine upgrade gets to stay in the Queue as an ordinary completed
            # job, same as any other download, pointed at where the file actually
            # ended up. Anything short of that (rejected, errored, gate failure)
            # was never a real acquisition and is cleaned up as before.
            try:
                with db_conn() as conn:
                    if upgraded_ok:
                        conn.execute(
                            "UPDATE jobs SET final_path=?, override_dir=NULL WHERE id=?",
                            (str(new_path), job_id),
                        )
                    else:
                        conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
                    conn.commit()
            except Exception as e:
                print(f"Upgrade job history update failed (candidate {candidate_id}): {e}")
        try:
            shutil.rmtree(staging, ignore_errors=True)
        except Exception:
            pass


def _set_upgrade_state(uid: str, candidate_id: int, state: str, reason: str | None = None) -> None:
    with db_conn() as conn:
        conn.execute(
            "UPDATE upgrade_candidates SET upgrade_state=?, upgrade_reason=? WHERE user_id=? AND id=?",
            (state, reason, uid, candidate_id),
        )
        conn.commit()


def _refresh_row_quality(uid: str, candidate_id: int, info: dict, tier: int) -> None:
    """Store what a fresh probe says about a candidate's file, and re-rank it."""
    with db_conn() as conn:
        conn.execute(
            """UPDATE upgrade_candidates SET codec=?, bitrate_kbps=?, file_tier=?,
               below_target=CASE WHEN ? < target_tier THEN 1 ELSE 0 END,
               source_quality=?, source_codec=?, source_bitrate_kbps=?
               WHERE user_id=? AND id=?""",
            (info["codec"], info["bitrate_kbps"], tier, tier, info.get("source_quality"),
             info.get("source_codec"), info.get("source_bitrate_kbps"), uid, candidate_id),
        )
        conn.commit()


# Live progress for the background "Upgrade All" run, keyed by user. Upgrade All
# is fire-and-forget in a daemon thread, so without this the UI's only option was
# to tell the user to refresh and hope they did; a run that removed nothing then
# looked identical to one that never started.
_upgrade_all_progress: dict[str, dict] = {}
_upgrade_all_lock = threading.Lock()


def _idle_progress() -> dict:
    return {"running": False, "total": 0, "done": 0, "upgraded": 0, "rejected": 0,
            "errored": 0, "current": None, "refreshing": False, "results": []}


def get_upgrade_all_progress(user_id: str | None) -> dict:
    """Progress of this user's Upgrade All run, or an idle state if none has run.

    current names the track being fetched and where from, and results grows one
    entry per finished track, so the page can say what is happening while the
    run is in a two-minute Soulseek download rather than sitting on "2/4".
    """
    with _upgrade_all_lock:
        state = _upgrade_all_progress.get(_norm_user(user_id))
        if not state:
            return _idle_progress()
        return {**state, "results": list(state["results"])}


def mark_upgrade_all_starting(user_id: str | None) -> None:
    """Flag a run as live before its thread has drawn breath.

    The route calls this synchronously so a poll arriving in the gap between
    "thread spawned" and "thread got scheduled" sees running=True, rather than
    an idle state it would read as "already finished, nothing happened".
    """
    with _upgrade_all_lock:
        _upgrade_all_progress[_norm_user(user_id)] = {**_idle_progress(), "running": True}


def upgrade_all_running(user_id: str | None) -> bool:
    with _upgrade_all_lock:
        state = _upgrade_all_progress.get(_norm_user(user_id))
        return bool(state and state["running"])


def _source_label(source_id: str | None) -> str:
    source = sources.SOURCES.get(source_id or "")
    return source.label if source else (source_id or "")


def perform_upgrade_all(user_id: str | None) -> dict:
    """Best-effort upgrade of every below-target candidate that has a proposal,
    in the order the list shows them, skipping copies already turned down."""
    uid = _norm_user(user_id)
    mark_upgrade_all_starting(uid)
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"SELECT id, artist, title, path, found_source FROM upgrade_candidates "
            f"WHERE {_UPGRADE_ALL_WHERE} "
            f"ORDER BY artist COLLATE NOCASE, title COLLATE NOCASE, path", (uid,)
        ).fetchall()

    with _upgrade_all_lock:
        _upgrade_all_progress[uid]["total"] = len(rows)

    upgraded = rejected = errored = 0
    needs_rescan = False
    try:
        for row in rows:
            track = {"id": row["id"], "artist": row["artist"] or "",
                     "title": row["title"] or Path(row["path"]).stem}
            with _upgrade_all_lock:
                _upgrade_all_progress[uid]["current"] = {
                    **track, "source": _source_label(row["found_source"])}
            try:
                res = perform_upgrade(user_id, row["id"], rescan=False)
            except Exception as e:
                res = {"status": "error", "reason": f"Unexpected failure: {e}"}
            st = res.get("status")
            needs_rescan = needs_rescan or bool(res.get("needs_rescan"))
            upgraded += st == "upgraded"
            rejected += st == "rejected"
            errored += st == "error"
            outcome = {**track, "status": st, "reason": res.get("reason") or "",
                       "still_below_target": bool(res.get("still_below_target")),
                       "at_target": bool(res.get("at_target")),
                       "new_quality": res.get("new_quality") or ""}
            with _upgrade_all_lock:
                progress = _upgrade_all_progress[uid]
                progress.update(done=upgraded + rejected + errored, upgraded=upgraded,
                                rejected=rejected, errored=errored, current=None)
                progress["results"].append(outcome)
        if needs_rescan:
            # Once, at the end. Mid-run, a rescan rewrote rows still waiting their
            # turn, and one vanished out from under the loop ("Candidate not found").
            with _upgrade_all_lock:
                _upgrade_all_progress[uid]["refreshing"] = True
            scan_user_library(user_id)
    finally:
        # Always stops "running", even if something above threw: a progress bar
        # that spins forever is worse than no progress bar at all.
        with _upgrade_all_lock:
            _upgrade_all_progress[uid].update(running=False, current=None, refreshing=False)

    return {"total": len(rows), "upgraded": upgraded, "rejected": rejected, "errored": errored}


# =============================================================================
# Phase 2c: quarantine management (restore a wrongly-upgraded file, or bin it
# for good). Nothing here ever hard-deletes the file a restore would need; a
# restore instead quarantines whatever it displaces, so undoing an undo is
# still possible. Only an explicit delete is final.
# =============================================================================

def list_quarantine(user_id: str | None, is_admin: bool = False) -> list[dict]:
    """Quarantined files this user can act on.

    Admins additionally see every user's entries plus any file sitting in the
    quarantine folder without a tracking row at all (predates this table, or
    was dropped in by hand); those come back with "restorable": False since
    their original library location was never recorded, only deletion is safe.
    """
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        if is_admin:
            rows = conn.execute(
                "SELECT * FROM upgrade_quarantine ORDER BY quarantined_at DESC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM upgrade_quarantine WHERE user_id=? ORDER BY quarantined_at DESC",
                (_norm_user(user_id),),
            ).fetchall()

    items = [dict(r, restorable=True) for r in rows]

    if is_admin:
        from datetime import datetime, timezone
        known = {r["quarantine_path"] for r in rows}
        try:
            for p in _quarantine_dir().iterdir():
                if not p.is_file() or str(p) in known:
                    continue
                st = p.stat()
                # UTC, same naive "YYYY-MM-DD HH:MM:SS" shape SQLite's CURRENT_TIMESTAMP
                # produces for the tracked rows above, so the two sort and format together.
                mtime_utc = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
                items.append({
                    "id": None,
                    "user_id": None,
                    "quarantine_path": str(p),
                    "original_path": None,
                    "replaced_by_path": None,
                    "artist": None,
                    "title": p.name.split("__", 1)[-1] if "__" in p.name else p.name,
                    "file_size": st.st_size,
                    "quarantined_at": mtime_utc.strftime("%Y-%m-%d %H:%M:%S"),
                    "restorable": False,
                })
        except OSError:
            pass
        items.sort(key=lambda x: x["quarantined_at"], reverse=True)

    return items


def restore_from_quarantine(user_id: str | None, entry_id: int, is_admin: bool = False) -> dict:
    """Undo one upgrade: move the quarantined file back to where it lived, and
    quarantine whatever the upgrade put there instead of deleting it outright.
    """
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM upgrade_quarantine WHERE id=?", (entry_id,)).fetchone()
    if row is None or (not is_admin and row["user_id"] != _norm_user(user_id)):
        return {"status": "error", "reason": "Quarantine entry not found"}

    quarantined = Path(row["quarantine_path"])
    original = Path(row["original_path"])
    replaced_by = Path(row["replaced_by_path"])

    if not quarantined.exists():
        with db_conn() as conn:
            conn.execute("DELETE FROM upgrade_quarantine WHERE id=?", (entry_id,))
            conn.commit()
        return {"status": "error", "reason": "Quarantined file no longer exists on disk"}

    import shutil

    # Whatever the upgrade put in its place gets bumped into quarantine itself
    # (a format-changing upgrade, e.g. mp3 -> flac, means this is a different
    # file from "original" below, so it needs clearing out of the way either way).
    bumped_path = None
    if replaced_by.exists():
        bumped_path = _quarantine_path_for(replaced_by.name)
        shutil.move(str(replaced_by), str(bumped_path))

    if original != replaced_by and original.exists():
        # Something unrelated is squatting on the restore target. Put the
        # bumped file back and bail rather than guess what to do with either.
        if bumped_path is not None:
            shutil.move(str(bumped_path), str(replaced_by))
        return {"status": "error",
                "reason": f"Restore target already occupied, sort this out manually: {original}"}

    try:
        original.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(quarantined), str(original))
    except Exception as e:
        if bumped_path is not None:
            shutil.move(str(bumped_path), str(replaced_by))
        return {"status": "error", "reason": f"Restore failed: {e}"}

    with db_conn() as conn:
        conn.execute("DELETE FROM upgrade_quarantine WHERE id=?", (entry_id,))
        if bumped_path is not None:
            conn.execute(
                """INSERT INTO upgrade_quarantine
                   (user_id, quarantine_path, original_path, replaced_by_path,
                    artist, title, file_size)
                   VALUES (?,?,?,?,?,?,?)""",
                (row["user_id"], str(bumped_path), str(replaced_by), str(bumped_path),
                 row["artist"], row["title"], bumped_path.stat().st_size),
            )
        conn.commit()

    # Both ends of the undo. The quarantine sits under /data, outside every
    # library root, so the index reads these as one departure and one arrival,
    # which is exactly what they are.
    if bumped_path is not None:
        library_index.move_file(replaced_by, bumped_path)
    library_index.move_file(quarantined, original)
    _fix_m3u_references(row["user_id"] or None, replaced_by, original)

    scan_user_library(row["user_id"])
    return {"status": "restored", "path": str(original)}


def delete_quarantine_entry(user_id: str | None, entry_id: int, is_admin: bool = False) -> dict:
    """Permanently discard a quarantined file. No undo past this point."""
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM upgrade_quarantine WHERE id=?", (entry_id,)).fetchone()
    if row is None or (not is_admin and row["user_id"] != _norm_user(user_id)):
        return {"status": "error", "reason": "Quarantine entry not found"}

    try:
        path = Path(row["quarantine_path"])
        if path.exists():
            path.unlink()
    except OSError as e:
        return {"status": "error", "reason": f"Could not delete file: {e}"}

    with db_conn() as conn:
        conn.execute("DELETE FROM upgrade_quarantine WHERE id=?", (entry_id,))
        conn.commit()
    return {"status": "deleted"}


def delete_orphaned_quarantine_file(filename: str) -> dict:
    """Admin-only cleanup for a quarantine-folder file with no tracking row
    (predates this table, or was dropped in by hand): no known original
    location, so deletion is the only safe action.
    """
    path = _quarantine_dir() / filename
    try:
        if path.parent.resolve() != _quarantine_dir().resolve() or not path.is_file():
            return {"status": "error", "reason": "File not found"}
        path.unlink()
    except OSError as e:
        return {"status": "error", "reason": f"Could not delete file: {e}"}
    return {"status": "deleted"}
