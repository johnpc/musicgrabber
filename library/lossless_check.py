"""
MusicGrabber - The lossless check: is this FLAC really lossless?

A FLAC is a lossless container, not a lossless recording. An MP3 converted to
FLAC is a 30 MB file of 320 kbps audio wearing a very convincing waistcoat, and
nothing in its tags or its bitrate will say so. This asks the FLAC Verifier by
FraysKosher (https://github.com/FraysKosher/flac-verifier, AGPL-3.0-or-later
since v2.10.6), which reads the audio itself: the cut-off a lossy encoder
leaves, the quantisation lattice MP3, AAC and Opus stamp on everything they
touch, 16-bit audio padded out to look like 24, and a good deal more. The
Dockerfile installs the release's static binary, pinned to one version, and it
runs unmodified as a separate process. When the pin changes, the background
pass checks the files again. The previous verdict stays visible while its file is unchanged, until
the new engine replaces it.

Its verdict is evidence, not proof, and is used as such:

- the Audit shows it beside a file's recorded provenance, never instead of it;
- a probable transcode, with a lossy codec named as the reason, makes a FLAC in
  Singles or Playlists a Track Upgrades candidate, tagged by us or not;
- a lossless download is checked as it lands, before any conversion, and a
  probable transcode has the detected codec recorded as its origin in place of
  whatever the source claimed. The engine reads only FLAC, so a WAV, AIFF,
  APE, WavPack, or ALAC download is checked through a throwaway FLAC when
  its decoded samples can be stored in FLAC without losing precision.

Off by default (`lossless_check_enabled`): two or three seconds of CPU a file,
which across a big library is an evening, not a coffee.
"""

from __future__ import annotations

import json
import sqlite3
import zlib
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from core.constants import (
    LOSSLESS_CHECK_BINARY,
    LOSSLESS_CHECK_ENGINE_VERSION,
    LOSSLESS_CHECK_TIMEOUT_SECONDS,
    LOSSLESS_CHECK_WORKERS,
    LOSSLESS_TO_FLAC_EXTENSIONS,
    TIMEOUT_FFMPEG_CONVERT,
)
from core.settings import get_setting, get_setting_bool
from core.utils import spawn_daemon_thread
from library import audio_probe, audio_provenance, library_index
from toolkit.ffprobe import probe_stream

# What the engine says, in our words.
_VERDICTS = {
    "GENUINE LOSSLESS": "genuine",
    "PROBABLY LOSSLESS": "probably_genuine",
    "SUSPICIOUS": "suspicious",
    "PROBABLE UPSCALE": "upscale",
}
LABELS = {
    "genuine": "Genuine lossless",
    "probably_genuine": "Probably lossless",
    "suspicious": "Suspicious",
    "transcode": "Probable lossy transcode",
    "padded": "Padded hi-res",
    "unreadable": "Could not check",
}
# The engine's evidence families that point at a lossy source. spectral_envelope
# (Engine 17) is a harmonic exciter or AI bandwidth extension painting treble
# back onto audio that had lost it, which no genuine lossless master needs. The
# odd one out, bit_depth_container, is 16-bit audio dressed as 24-bit: still
# lossless, just not as hi-res as it claims, so it never counts as a transcode.
LOSSY_FAMILIES = {
    "spectral_cutoff", "filterbank_lattice", "temporal_modulation", "stereo_collapse", "spectral_envelope",
}
# Which codec a transform lattice names ("PQMF-576 (MP3)", "MDCT-1024
# (Vorbis/AAC)", "CELT-960 (Opus)"). The MDCT-1024 lattice cannot tell Vorbis
# from AAC, so it is named as both: calling it AAC got 17 of 17 Vorbis fakes wrong.
_LATTICE_CODECS = (("MP3", "mp3"), ("OPUS", "opus"), ("VORBIS/AAC", "vorbis/aac"))
# How a codec reads in a label, where its plain upper case would not do.
_CODEC_NAMES = {"vorbis/aac": "Vorbis/AAC"}
# The verifier has emitted typed findings since v2.10.3. In a trial of about 300
# files, sfb21 islands and the unopposed 20 kHz shelf identified some MP3 and
# Opus samples, respectively. The SBR hits were of unknown origin, and none of
# the three known HE-AAC samples raised the code.
# sbr_replica is AAC on Karl's say-so (2026-11-23); if a known non-AAC file ever
# raises it, take it out of this map.
_CODE_CODECS = {"mp3_sfb21_islands": "mp3", "sbr_replica": "aac", "opus_20k_cutoff": "opus"}
_SHARED_SHELF_CODE = "opus_20k_cutoff"
# A hi-res file whose content stops at CD bandwidth was upsampled from a CD-quality
# master: lossless, just not hi-res. The engine files that under a codec cut-off,
# but every lossy encoder in the trial cut at or below 20.1 kHz.
_CD_CEILING_HZ = 21000
_CD_NYQUIST_HZ = 24000
BATCH = 50
# Album mode: tracks under these folders are judged with the rest of their album
# (the engine's album coherence), so a quiet track on an otherwise clean album is
# not flagged for being quiet. Singles and playlist folders are mixed bags where
# the neighbours vouch for nothing. One folder is one album: a multi-disc set's
# CD 01 and CD 02 are judged apart, as the engine itself groups them.
# The Albums folder is whatever ALBUMS_SUBDIR says; Artists is the usual home of
# a Lidarr-style library kept alongside. An Albums folder of "." (albums loose
# in the music folder, next to Singles and Playlists) gets no album mode of its
# own, since there is no telling an album folder from a singles artist's.
_ARTISTS_ROOT = "Artists/"
_roots_cache: tuple[float, tuple[str, str]] | None = None
# What the engine appends to a track its album rescued.
_ALBUM_RESCUE_NOTE = "validated by album-level master consistency"

# Older engines that speak the same protocol, and the verdicts of theirs the
# pinned one would only repeat. Those stand; anything else they said is asked
# again, so 9,000 FLACs need not queue up for the sake of a few. v4.1.4 only
# added a false-positive fix for 24-bit 44.1 and 48 kHz analogue tape masters,
# so v4.1.3's flagged files were asked again. v4.2.2 keeps Engine 17.6 and every
# verdict, but now reads FLACs that v4.1.x could not (a stray ID3 tag, a Rice
# escape), so only what those called Could not check is asked again.
_STILL_CURRENT = {
    "flac-verifier 4.1.3": ("genuine", "probably_genuine"),
    "flac-verifier 4.1.4": ("genuine", "probably_genuine", "suspicious", "transcode", "padded"),
}
# "(c.engine = ? AND c.verdict IN (?, ...)) OR ...": one bracket per entry of
# the fixed table above, with its values bound from _STANDS_ARGS.
_STANDS = " OR ".join(
    f"(c.engine = ? AND c.verdict IN ({', '.join('?' * len(verdicts))}))"
    for verdicts in _STILL_CURRENT.values()
)
_STANDS_ARGS = tuple(arg for engine, verdicts in _STILL_CURRENT.items() for arg in (engine, *verdicts))

_table_ready_for: str | None = None
_table_lock = threading.Lock()
_pass_lock = threading.Lock()
_passes: dict[str, dict] = {}


class EngineUnavailable(RuntimeError):
    """The engine itself failed, as opposed to a file it could not judge."""


def available() -> bool:
    return Path(LOSSLESS_CHECK_BINARY).is_file()


def enabled() -> bool:
    return get_setting_bool("lossless_check_enabled", False)


def _codec_for(spectrum: dict) -> str:
    named = (spectrum.get("mdct_lattice_family") or "").upper()
    if named:
        # Keep unsupported lattice families, such as Musepack, generic.
        return next((codec for marker, codec in _LATTICE_CODECS if marker in named), "lossy")
    found = {code for code in (spectrum.get("finding_codes") or ()) if code in _CODE_CODECS}
    # The shelf can accompany other codecs. A harmonic exciter finding can also
    # suppress the verifier's SBR code while leaving its SBR flag set.
    if len(found) > 1 or spectrum.get("sbr_qmf_detectado"):
        found.discard(_SHARED_SHELF_CODE)
    named_codecs = {_CODE_CODECS[code] for code in found}
    return named_codecs.pop() if len(named_codecs) == 1 else "lossy"


def interpret(raw: dict) -> dict:
    """One engine result line, as a verdict we can store and act on."""
    if raw.get("error") or not raw.get("veredicto"):
        return {
            "verdict": "unreadable", "score": None, "codec": None,
            "detail": str(raw.get("error") or "The checker gave no verdict"),
        }
    if raw["veredicto"] == "indeterminate":
        # Nothing measurable (audio too short, say): no verdict, which is not
        # the same as a suspicious one.
        why = raw.get("problemas") or raw.get("notes") or raw.get("evidencias_forenses") or []
        return {
            "verdict": "unreadable", "score": None, "codec": None,
            "detail": "; ".join(str(item) for item in why)[:600] or "The checker could not judge this file",
        }
    esp = raw.get("esp") or {}
    families = set(esp.get("familias_evidencia_lossy") or [])
    verdict = _VERDICTS.get(raw["veredicto"], "suspicious")
    # Album coherence can convict a borderline track because the rest of its
    # album is lossy, without adding a lossy evidence family of its own; left to
    # the branches below, it would come out as Padded hi-res. (A hi-res upscale
    # conviction is a lossless master padded up, which Padded already is.)
    convicted = verdict == "upscale" and (
        raw.get("album_coherence_action") == "convicted_lossy"
        or "album_lossy_consistency" in (esp.get("finding_codes") or ()))
    if convicted:
        verdict = "transcode"
    elif verdict in ("upscale", "suspicious") and families == {"bit_depth_container"}:
        verdict = "padded"
    elif verdict == "upscale" and families & LOSSY_FAMILIES == {"spectral_cutoff"} and (
        (esp.get("nyquist") or 0) > _CD_NYQUIST_HZ and (esp.get("techo_hz") or 0) >= _CD_CEILING_HZ
    ):
        verdict = "padded"
    elif verdict == "upscale":
        verdict = "transcode" if families & LOSSY_FAMILIES else "padded"
    reasons = [str(item) for item in raw.get("problemas") or []]
    if not reasons:
        reasons = [str(item) for item in raw.get("evidencias_forenses") or []][:2]
    if any(_ALBUM_RESCUE_NOTE in str(note) for note in raw.get("notes") or []):
        reasons.insert(0, "Quiet or low-treble, but the rest of its album shows it comes from the same "
                          "genuine lossless master")
    if convicted:
        reasons.insert(0, "Borderline on its own, but the rest of its album is lossy, so this is too")
    return {
        "verdict": verdict,
        "score": raw.get("score"),
        "codec": _codec_for(esp) if verdict == "transcode" else None,
        "detail": "; ".join(reasons)[:600],
    }


def _timed_out() -> dict:
    return {"verdict": "unreadable", "score": None, "codec": None,
            "detail": f"The check took longer than {LOSSLESS_CHECK_TIMEOUT_SECONDS} seconds"}


def check_file(path: Path) -> dict:
    """Ask the engine about one FLAC. Raises EngineUnavailable if it cannot answer at all."""
    raw = engine_result(path)
    return _timed_out() if raw is None else interpret(raw)


def engine_result(path: Path) -> dict | None:
    """The engine's own result line for one FLAC, or None if it took too long.

    Raises EngineUnavailable if it cannot answer at all.
    """
    if path.suffix.lower() != ".flac":
        # FLAC in an .m4a or .ogg. The engine goes by the name and calls anything else an
        # invalid path, exactly as it would if it were broken, which stopped the pass.
        return _repacked_result(path)
    try:
        proc = subprocess.run(
            ["nice", "-n", "19", LOSSLESS_CHECK_BINARY,
             "--path", str(path), "--no-cache", "--workers", "1"],
            capture_output=True, text=True, timeout=LOSSLESS_CHECK_TIMEOUT_SECONDS,
            cwd=tempfile.gettempdir(),
        )
    except subprocess.TimeoutExpired:
        return None
    except OSError as exc:
        raise EngineUnavailable(str(exc)) from exc
    for line in proc.stdout.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if item.get("tipo") == "resultado":
            return item
    tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or ["no output"]
    raise EngineUnavailable(f"exit {proc.returncode}: {tail[0][:300]}")


def _repacked_result(path: Path) -> dict | None:
    """engine_result for FLAC in another container: the same stream, moved to a throwaway .flac."""
    with tempfile.TemporaryDirectory(prefix="lossless-check-") as scratch:
        flac = Path(scratch) / "audio.flac"
        try:
            proc = subprocess.run(
                ["nice", "-n", "19", "ffmpeg", "-y", "-v", "error", "-i", str(path),
                 "-map", "0:a:0", "-map_metadata", "-1", "-c:a", "copy", str(flac)],
                capture_output=True, text=True, errors="replace", timeout=TIMEOUT_FFMPEG_CONVERT,
            )
        except subprocess.TimeoutExpired:
            return None
        except OSError as exc:
            raise EngineUnavailable(str(exc)) from exc
        if proc.returncode != 0 or not flac.is_file():
            # This file's trouble, not the engine's, so the pass carries on.
            return {"error": "Its FLAC audio could not be read out of the file"}
        result = engine_result(flac)
        # The album check finds its files again by the path in here.
        return {**result, "ruta": str(path)} if result else result


def label(check: dict | None) -> str:
    if not check:
        return "Not checked"
    text = LABELS.get(check["verdict"], check["verdict"])
    if check["verdict"] == "transcode" and check.get("codec") not in (None, "lossy"):
        name = _CODEC_NAMES.get(check["codec"], check["codec"].upper())
        text = f"Probable {name} transcode"
    return text


def is_transcode(check: dict | None) -> bool:
    return bool(check) and check.get("verdict") == "transcode"


# =============================================================================
# Verdicts, kept in the index database beside the files they describe
# =============================================================================

_TABLE = """
CREATE TABLE IF NOT EXISTS lossless_checks (
    root_path     TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    size_bytes    INTEGER NOT NULL,
    mtime_ns      INTEGER NOT NULL,
    verdict       TEXT NOT NULL,
    score         REAL,
    codec         TEXT,
    detail        TEXT,
    engine        TEXT NOT NULL,
    checked_at    TEXT NOT NULL,
    raw           BLOB,
    album         INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (root_path, relative_path)
)
"""
# Added for album mode. raw is the engine's own result line for a track under
# album_roots(), zlib-compressed, kept so a new track can be judged alone and its
# album re-scored from what is already known; b"" when there was nothing to keep
# (the file had gone, the check timed out). NULL means not yet checked in album
# mode, which is how every album track is re-checked once after the upgrade.
# album is 1 once the verdict has been through album coherence.
_ADDED_COLUMNS = (("raw", "BLOB"), ("album", "INTEGER NOT NULL DEFAULT 0"))
# A verdict counts only while the file is the one that was checked: same path,
# same size, same modification time. Anything else and it is checked again.
# One from an older engine still shows until the new engine replaces it (see
# pending), so the Audit is never blank whilst a new version catches up.
_MATCHES = (
    "c.root_path = f.root_path AND c.relative_path = f.relative_path "
    "AND c.size_bytes = f.size_bytes AND c.mtime_ns = f.mtime_ns"
)


def _ensure_table() -> bool:
    """Create the verdicts table in the index database, once per database."""
    global _table_ready_for
    database = str(library_index.LIBRARY_INDEX_DB_PATH)
    if _table_ready_for == database:
        return True
    with _table_lock:
        if _table_ready_for == database:
            return True
        if not library_index.init_index():
            return False
        with library_index.index_conn() as conn:
            conn.execute(_TABLE)
            have = {row[1] for row in conn.execute("PRAGMA table_info(lossless_checks)")}
            for name, kind in _ADDED_COLUMNS:
                if name not in have:
                    conn.execute(f"ALTER TABLE lossless_checks ADD COLUMN {name} {kind}")
            conn.commit()
        _table_ready_for = database
        return True


def current(root: Path | str) -> dict[str, dict]:
    """Every verdict still true of its file under this root, by relative path.

    Empty if the index cannot answer: the daily report asks for these, and a
    locked index is no reason to fail the whole report over a column of it.
    """
    try:
        if not _ensure_table():
            return {}
        with library_index.index_conn() as conn:
            rows = conn.execute(
                f"""SELECT c.relative_path, c.verdict, c.score, c.codec, c.detail, c.album
                    FROM lossless_checks c JOIN library_files f ON {_MATCHES}
                    WHERE c.root_path = ?""",
                (str(root),),
            ).fetchall()
    except sqlite3.Error as exc:
        print(f"Lossless check: could not read verdicts for {root}: {exc}")
        return {}
    found = {
        rel: {"verdict": verdict, "score": score, "codec": codec, "detail": detail, "album": bool(album)}
        for rel, verdict, score, codec, detail, album in rows
    }
    for check in found.values():
        check["label"] = label(check)
    return found


def transcodes(root: Path | str) -> dict[str, str]:
    """Relative path to detected codec, for every FLAC currently judged a probable transcode."""
    return {rel: check["codec"] or "lossy" for rel, check in current(root).items() if is_transcode(check)}


def pending(root: Path | str, limit: int = BATCH) -> list[tuple[str, int, int]]:
    """FLACs still to check with the pinned engine, as (path, size, mtime)."""
    try:
        if not _ensure_table():
            return []
        with library_index.index_conn() as conn:
            return conn.execute(
                f"""SELECT f.relative_path, f.size_bytes, f.mtime_ns
                    FROM library_files f LEFT JOIN lossless_checks c ON {_MATCHES}
                    WHERE f.root_path = ? AND f.codec = 'flac' AND f.size_bytes > 0
                      AND f.mtime_ns >= 0
                      AND (c.relative_path IS NULL
                           OR (c.engine != ? AND NOT ({_STANDS}))
                           OR (c.raw IS NULL AND (substr(f.relative_path, 1, length(?)) = ?
                                                  OR substr(f.relative_path, 1, length(?)) = ?)))
                    ORDER BY f.relative_path LIMIT ?""",
                (str(root), LOSSLESS_CHECK_ENGINE_VERSION, *_STANDS_ARGS,
                 *(part for folder in album_roots() for part in (folder, folder)), limit),
            ).fetchall()
    except sqlite3.Error as exc:
        print(f"Lossless check: could not list unchecked FLACs under {root}: {exc}")
        return []


def record(root: Path | str, rel: str, size: int, mtime_ns: int, check: dict,
           raw: bytes | None = None) -> None:
    with library_index.index_conn() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO lossless_checks
               (root_path, relative_path, size_bytes, mtime_ns, verdict, score,
                codec, detail, engine, checked_at, raw, album)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
            (str(root), rel, size, mtime_ns, check["verdict"], check.get("score"),
             check.get("codec"), check.get("detail"), LOSSLESS_CHECK_ENGINE_VERSION,
             datetime.now(timezone.utc).isoformat(timespec="seconds"), raw),
        )
        conn.commit()


# =============================================================================
# Album mode
# =============================================================================

def album_roots() -> tuple[str, str]:
    """The two folders album mode covers, relative and with a trailing slash.

    Always two, so the SQL that uses them stays fixed; with nothing to add
    beyond Artists, it is simply named twice.
    """
    global _roots_cache
    # Asked once per file when upgrades walks every verdict: a minute's memory
    # spares the settings table thousands of identical questions.
    if _roots_cache and time.monotonic() - _roots_cache[0] < 60:
        return _roots_cache[1]
    subdir = (get_setting("albums_subdir", "Albums") or "").strip().strip("/")
    albums = f"{subdir}/" if subdir and subdir != "." else _ARTISTS_ROOT
    _roots_cache = (time.monotonic(), (albums, _ARTISTS_ROOT))
    return _roots_cache[1]


def in_album_root(rel: str) -> bool:
    return rel.startswith(album_roots())


def album_folder(rel: str) -> str | None:
    """The album a FLAC belongs to, as its folder's relative path, or None.

    Only for a FLAC inside an album under album_roots(), never one loose in the
    root folder itself. One folder, one album.
    """
    folder, _, name = rel.rpartition("/")
    if not name.lower().endswith(".flac") or not in_album_root(rel) or "/" not in folder:
        return None
    return folder


def _pack(raw: dict | None) -> bytes:
    return zlib.compress(json.dumps(raw, separators=(",", ":")).encode()) if raw else b""


def _album_rows(conn, root: str, folder: str) -> list[tuple] | None:
    """(rel, size, mtime, raw) for every FLAC in the folder, or None while one still waits for a check."""
    rows = conn.execute(
        f"""SELECT f.relative_path, f.size_bytes, f.mtime_ns, c.raw, c.engine
            FROM library_files f LEFT JOIN lossless_checks c ON {_MATCHES}
            WHERE f.root_path = ? AND f.codec = 'flac' AND f.size_bytes > 0
              AND substr(f.relative_path, 1, ?) = ?
              AND instr(substr(f.relative_path, ?), '/') = 0""",
        (root, len(folder) + 1, folder + "/", len(folder) + 2),
    ).fetchall()
    known = (LOSSLESS_CHECK_ENGINE_VERSION, *_STILL_CURRENT)
    if any(raw is None or engine not in known for _rel, _size, _mtime, raw, engine in rows):
        return None
    return [row[:4] for row in rows]


def _coherence(results: list[dict]) -> list[dict]:
    """The engine's album pass over results we already hold: no audio is read."""
    try:
        proc = subprocess.run(
            [LOSSLESS_CHECK_BINARY, "--phase2-coherence"], input=json.dumps(results),
            capture_output=True, text=True, timeout=LOSSLESS_CHECK_TIMEOUT_SECONDS,
            cwd=tempfile.gettempdir(),
        )
        return json.loads(proc.stdout)["results"]
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as exc:
        raise EngineUnavailable(f"album coherence: {exc}") from exc


def judge_album(root: str, folder: str) -> bool:
    """Re-score an album's stored verdicts together. False if it is not ready yet.

    Every track is judged alone first and its raw result kept; this only asks the
    engine to weigh them against each other, which takes milliseconds. A track
    that changes is told to the Audit, and Track Upgrades hears the album is done.
    """
    with library_index.index_conn() as conn:
        rows = _album_rows(conn, root, folder)
    if rows is None:
        return False
    held = {}
    for rel, _size, _mtime, raw in rows:
        if raw:
            held[rel] = json.loads(zlib.decompress(raw))
    by_path = {str(Path(root) / rel): rel for rel in held}
    scored = {}
    if len(held) >= 2:
        for result in _coherence(list(held.values())):
            rel = by_path.get(str(result.get("ruta")))
            if rel:
                scored[rel] = result
    changed = []
    with library_index.index_conn() as conn:
        for rel, size, mtime_ns, raw in rows:
            if rel in scored:
                check = interpret(scored[rel])
                before = conn.execute(
                    "SELECT verdict FROM lossless_checks WHERE root_path = ? AND relative_path = ?",
                    (root, rel)).fetchone()
                conn.execute(
                    """UPDATE lossless_checks SET verdict = ?, score = ?, codec = ?, detail = ?, album = 1
                       WHERE root_path = ? AND relative_path = ? AND size_bytes = ? AND mtime_ns = ?""",
                    (check["verdict"], check.get("score"), check.get("codec"), check.get("detail"),
                     root, rel, size, mtime_ns))
                if before and before[0] != check["verdict"]:
                    changed.append((rel, check))
            else:
                # Alone in its folder, or nothing usable to weigh: the verdict
                # it has is as good as album mode gets.
                conn.execute(
                    """UPDATE lossless_checks SET album = 1
                       WHERE root_path = ? AND relative_path = ? AND size_bytes = ? AND mtime_ns = ?""",
                    (root, rel, size, mtime_ns))
        conn.commit()
    for rel, check in changed:
        audio_provenance.note_lossless_check(root, rel, check["verdict"], label(check), check.get("detail"))
    _tell_upgrades(root, folder)
    return True


def _tell_upgrades(root: str, folder: str) -> None:
    # Imported here: upgrades imports this module. A no-op until it listens.
    try:
        from library import upgrades
        hook = getattr(upgrades, "album_judged", None)
        if hook is not None:
            hook(root, folder)
    except Exception as exc:
        print(f"Lossless check: Track Upgrades could not take {folder}: {exc}")


def _judge_albums(root: str, folders: set[str]) -> None:
    for folder in sorted(folders):
        try:
            judge_album(root, folder)
        except EngineUnavailable as exc:
            # Each track keeps its own verdict; the album is weighed next time it changes.
            print(f"Lossless check: could not weigh {folder} as an album ({exc})")
        except sqlite3.Error as exc:
            print(f"Lossless check: could not weigh {folder} as an album ({exc})")


def status(root: Path | str) -> dict:
    """What the Audit shows about the check: on or off, how far through, what it found."""
    info = {
        "enabled": enabled(), "available": available(), "running": str(root) in _passes,
        "checked_this_pass": (_passes.get(str(root)) or {}).get("checked", 0),
        "flac_files": 0, "checked": 0, "counts": {},
    }
    try:
        if not _ensure_table():
            return info
        with library_index.index_conn() as conn:
            info["flac_files"] = conn.execute(
                "SELECT COUNT(*) FROM library_files WHERE root_path = ? AND codec = 'flac' AND size_bytes > 0",
                (str(root),),
            ).fetchone()[0]
    except sqlite3.Error:
        return info
    counts: dict[str, int] = {}
    for check in current(root).values():
        counts[check["verdict"]] = counts.get(check["verdict"], 0) + 1
    info["counts"] = counts
    info["checked"] = sum(counts.values())
    return info


# =============================================================================
# The background pass over a library
# =============================================================================

def start_pass(root: Path | str) -> bool:
    """Check this library's unchecked FLACs in the background. False if off, busy or done."""
    key = str(root)
    if not (enabled() and available()) or not pending(key, 1):
        return False
    with _pass_lock:
        if key in _passes:
            return False
        _passes[key] = {"checked": 0, "started": time.time()}
    spawn_daemon_thread(_run_pass, key)
    return True


def _check_one(root: str, item: tuple[str, int, int]) -> tuple[tuple[str, int, int], dict, bytes | None]:
    """One file's verdict, and its raw result to keep if it belongs to an album."""
    keep = in_album_root(item[0])
    path = Path(root) / item[0]
    if not path.is_file():
        # Gone since the index last looked. The engine would call that an
        # invalid path, which is indistinguishable from the engine itself
        # breaking, so it is not asked. The index drops the row on its next pass.
        return item, {"verdict": "unreadable", "score": None, "codec": None,
                      "detail": "The file has gone"}, b"" if keep else None
    if not keep:
        return item, check_file(path), None
    raw = engine_result(path)
    return item, _timed_out() if raw is None else interpret(raw), _pack(raw)


def _run_pass(root: str) -> None:
    started = time.time()
    done = 0
    try:
        # Asked again every batch, so switching the setting off stops a pass
        # within a batch rather than at the end of the library.
        while enabled():
            batch = pending(root)
            if not batch:
                break
            recorded = 0
            albums = set()
            with ThreadPoolExecutor(max_workers=max(1, LOSSLESS_CHECK_WORKERS)) as pool:
                for (rel, size, mtime_ns), check, raw in pool.map(lambda item: _check_one(root, item), batch):
                    record(root, rel, size, mtime_ns, check, raw)
                    audio_provenance.note_lossless_check(root, rel, check["verdict"], label(check), check.get("detail"))
                    recorded += 1
                    _passes[root]["checked"] += 1
                    if folder := album_folder(rel):
                        albums.add(folder)
            # An album that is not fully checked yet waits for its last track.
            _judge_albums(root, albums)
            done += recorded
            if not recorded:
                break
    except EngineUnavailable as exc:
        print(f"Lossless check: the checker could not run, stopping ({exc})")
    except Exception as exc:
        print(f"Lossless check: pass over {root} failed after {done} files: {exc}")
    finally:
        with _pass_lock:
            _passes.pop(root, None)
    if done:
        print(f"Lossless check: {done} FLACs checked under {root} in {time.time() - started:.0f}s")


# =============================================================================
# Downloads
# =============================================================================

def checkable(path: Path) -> bool:
    """Whether a download is lossless audio the check can be asked about.

    FLAC as it is, WAV, AIFF, APE, and WavPack by their extension, and an .m4a only
    if it holds ALAC, since AAC wears the same extension and is lossy already.
    """
    suffix = path.suffix.lower()
    if suffix == ".flac" or suffix in LOSSLESS_TO_FLAC_EXTENSIONS:
        return True
    if suffix == ".m4a":
        return (audio_probe.probe_file(path) or {}).get("codec") == "alac"
    return False


def _check_as_flac(path: Path) -> dict | None:
    """Check a non-FLAC lossless file through a throwaway FLAC copy of it.

    The copy goes in its own folder beside the source, as the conversion's own
    scratch file does, and the folder goes with it whatever happens. None if
    ffmpeg would not make one, which says nothing about the audio either way.
    """
    stream = probe_stream(path, "sample_fmt") or {}
    # FLAC stores integer PCM up to 32 bits. FFmpeg would quantise floating-point
    # samples or truncate wider integers, which could change the evidence.
    if stream.get("sample_fmt") not in ("u8", "u8p", "s16", "s16p", "s32", "s32p"):
        print(f"Lossless check: could not copy {path.name}'s audio to FLAC without changing its samples")
        return None

    with tempfile.TemporaryDirectory(prefix=".lossless-check-", dir=path.parent) as scratch:
        flac = Path(scratch) / "audio.flac"
        try:
            proc = subprocess.run(
                ["nice", "-n", "19", "ffmpeg", "-y", "-v", "error", "-xerror", "-i", str(path),
                 "-map", "0:a:0", "-map_metadata", "-1", "-c:a", "flac",
                 # FFmpeg 7 otherwise truncates 32-bit PCM to 24 bits.
                 "-strict", "experimental", str(flac)],
                capture_output=True, text=True, errors="replace", timeout=TIMEOUT_FFMPEG_CONVERT,
            )
        except subprocess.TimeoutExpired:
            print(f"Lossless check: could not make a FLAC of {path.name} to check (timed out)")
            return None
        except OSError as exc:
            print(f"Lossless check: could not make a FLAC of {path.name} to check ({exc})")
            return None
        if proc.returncode != 0 or not flac.is_file():
            reason = (proc.stderr or "").strip().splitlines()[-1:] or [f"exit {proc.returncode}"]
            print(f"Lossless check: could not make a FLAC of {path.name} to check ({reason[0][:300]})")
            return None
        return check_file(flac)


def check_download(path: Path, *, on_check: Callable[[], None] | None = None) -> dict | None:
    """The verdict on a lossless download as it lands, or None if not asked for.

    Never raises: a download is not failed because its quality check could not
    run. The caller decides what the verdict changes; nothing is rejected here.
    Call on_check to report progress once the file is eligible and the engine
    is available. The download itself is only ever read.
    """
    if not (enabled() and available()) or not checkable(path):
        return None
    if on_check is not None:
        on_check()
    try:
        check = check_file(path) if path.suffix.lower() == ".flac" else _check_as_flac(path)
    except (EngineUnavailable, OSError) as exc:
        # OSError: nowhere to put the throwaway FLAC, which is no fault of the audio.
        print(f"Lossless check: could not check {path.name} ({exc})")
        return None
    if check is None:
        return None
    print(f"Lossless check: {path.name}: {label(check)}")
    return check
