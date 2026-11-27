"""
MusicGrabber - Made for you

A weekly list of tracks the account does not have, built from what it plays.
Built on the first visit of an ISO week and kept until the next one, so the page
stops reshuffling every time somebody looks at it; nothing downloads until a
human clicks.

Two kinds of track, mixed through the list:

- **New artist** (about two thirds): artists like the ones the account plays
  that it does not own, one track each, by way of `discovery.artist_taster`
  (which already prefers a track the library lacks).
- **Missing** (about a third): popular tracks by artists the account already
  plays that the library has not got. This is where "never offer what is already
  owned" does the most work, so it only runs when the library index can answer
  for certain; "the index could not look" must never be read as "they own none
  of it".

Design notes:

1. **A list that repeats itself is a list nobody opens.** Everything offered in
   the last eight weeks is remembered (`made_for_you`, whatever its status), and
   "Not for me" is remembered for good (`made_for_you_dismissed`). A dismissed
   *new artist* bans the artist; a dismissed *missing track* bans only that
   track, because nobody wants a favourite band struck off for one weak song.

2. **Ownership is checked again on every read.** A track grabbed on Tuesday is
   in the library by Wednesday, and the list says so rather than offering it twice.

3. **A failed build is not stored.** An empty answer, because Deezer was down or
   there was nothing to go on, is returned but not remembered, so the next visit
   tries again instead of showing a blank list for a week.

4. **A dead upstream is a shorter list.** A failed build can be retried.

5. **Rebuild builds before it replaces.** The old list still counts as "already
   offered" while the new one is drawn, so a rebuild never hands back what was
   just thrown away, and a rebuild that finds nothing leaves the old list alone.
"""

import logging
import re
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

from core.constants import (
    MUSIC_DIR,
    WEEKLY_PICKS_MISSING,
    WEEKLY_PICKS_MISSING_SEEDS,
    WEEKLY_PICKS_PER_ARTIST,
    WEEKLY_PICKS_REMEMBER_DAYS,
    WEEKLY_PICKS_SEEDS,
    WEEKLY_PICKS_SIMILAR,
    WEEKLY_PICKS_SIZE,
    WEEKLY_PICKS_TOP_DEPTH,
    WEEKLY_PICKS_WORKERS,
)
from core.db import db_conn
from core.settings import get_setting
from core.utils import artist_credit_lookup_variants, bare_title_key
from library import discovery, library_index
from toolkit import deezer

KIND_NEW = "new_artist"
KIND_MISSING = "missing"

# A remaster can carry a different title without being a different recording.
# Strip only the remaster annotation, preserving a live version or radio edit.
_REMASTER_SUFFIX_RE = re.compile(
    r"(?:\s+[-\u2013\u2014]\s+|\s*[\[(])(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?[\])]?$",
    re.IGNORECASE,
)
# A bracket or dash suffix that names a different take of the song, not just a
# different cut of the same studio recording. Edits, mixes, versions, and
# remasters fold together (owning "Cola (Dark Matter edit)" is owning Cola);
# these stay apart, so the studio song is still offered to someone who has
# only the live one.
_DISTINCT_TAKES = (
    ("live", r"live|concert"),
    ("acoustic", r"acoustic|unplugged|stripped"),
    ("demo", r"demo|rough cut"),
    ("instrumental", r"instrumental|karaoke"),
    ("acappella", r"a\s?capp?ella|acc?app?ella|vocals? only|isolated vocals"),
    ("remix", r"remix|rmx"),
    ("altered", r"slowed|reverb|sped up|speed up|nightcore|8d audio|bass boosted"),
    ("medley", r"medley"),
)
_DISTINCT_TAKE_RES = tuple((name, re.compile(rf"\b(?:{pattern})\b", re.IGNORECASE)) for name, pattern in _DISTINCT_TAKES)
_TITLE_EXTRAS_RE = re.compile(r"[\(\[]([^\)\]]*)[\)\]]|\s+[-\u2013\u2014]\s+(.*)$")
_log = logging.getLogger(__name__)

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(user_id: str | None) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(user_id or "", threading.Lock())


def _today() -> date:
    """Split out so tests can move the calendar."""
    return date.today()


def week_key(day: date | None = None) -> str:
    """The ISO week a list belongs to: "2026-W48". Monday starts it."""
    iso = (day or _today()).isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _week_number(week: str) -> int:
    return int(week.rsplit("W", 1)[1])


def dismissal_keys(artist: str, title: str) -> tuple[str, str]:
    """Library index identities, with remasters grouped by recording."""
    artist_key, title_key = library_index._tag_keys(artist, _without_remaster(title))
    return artist_key or "", title_key or ""


def _artist_key(artist: str) -> str:
    return library_index._tag_keys(artist, "x")[0] or ""


def _without_remaster(title: str) -> str:
    return _REMASTER_SUFFIX_RE.sub("", title).rstrip() or title


def _song_key(title: str) -> tuple[str, tuple[str, ...]]:
    """The song a title names, and which distinct takes of it, if any.

    "Choose Life (Original 12'' Mix)" and "Choose Life" are the same song;
    "Losing My Religion (Live / Acoustic)" is ("losing my religion", ("acoustic",
    "live")), which is not. Only the brackets and dash suffix are read for takes,
    so "Live and Let Die" is not mistaken for a concert recording.
    """
    extras = " ".join(a or b or "" for a, b in _TITLE_EXTRAS_RE.findall(title or ""))
    takes = tuple(name for name, pattern in _DISTINCT_TAKE_RES if pattern.search(extras))
    return bare_title_key(title), takes


def _owned(root: str, artist: str, title: str) -> bool | None:
    """Whether the library holds this song. None means the index cannot say."""
    credits = artist_credit_lookup_variants(artist) or [artist]
    hits = library_index.find_by_tags(root, credits, title)
    if hits is None:
        return None
    if hits:
        return True
    # Any studio cut of the song counts, under any credit the artist shares:
    # "CamelPhat & Elderbrook - Cola (Dark Matter edit)" owns CamelPhat's Cola.
    # The near-miss lookup matches the credit by normalised key, which catches
    # spellings a plain LIKE would not ("Beyonce" for "Beyoncé").
    shared = library_index.titles_by_credit(root, artist)
    near = library_index.find_near_misses(root, credits, title)
    if shared is None or near is None:
        return None
    titles = [*shared, *(hit["title"] for hit in near)]
    wanted = _song_key(title)
    return bool(wanted[0]) and any(_song_key(owned) == wanted for owned in titles)


def _music_root(user_id: str | None) -> str:
    return str(Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id)))


# ── What not to offer ───────────────────────────────────────────────────

def dismissed(user_id: str | None) -> tuple[set[str], set[tuple[str, str]]]:
    """Return permanently dismissed artist keys and recording key pairs."""
    artists = set()
    tracks = set()
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT artist_key, title_key FROM made_for_you_dismissed WHERE user_id IS ?",
            (user_id,),
        ).fetchall()
    for artist_key, title_key in rows:
        if title_key:
            tracks.add((artist_key, title_key))
        else:
            artists.add(artist_key)
    return artists, tracks


class _Avoid:
    """Everything this account has said no to, or been shown lately."""

    def __init__(self, user_id: str | None):
        self.artists, self.tracks = dismissed(user_id)
        self.recent_artists: set[str] = set()   # recent new-artist suggestions
        with db_conn() as conn:
            conn.row_factory = sqlite3.Row
            for row in conn.execute(
                """SELECT artist_key, title_key, kind FROM made_for_you
                   WHERE user_id IS ? AND created_at >= datetime('now', ?)""",
                (user_id, f"-{WEEKLY_PICKS_REMEMBER_DAYS} days"),
            ).fetchall():
                self.tracks.add((row["artist_key"], row["title_key"]))
                if row["kind"] == KIND_NEW:
                    self.recent_artists.add(row["artist_key"])

    def remember(self, row: dict) -> None:
        """Count a track picked during this build, so it is not picked twice."""
        self.tracks.add((row["artist_key"], row["title_key"]))
        if row["kind"] == KIND_NEW:
            self.recent_artists.add(row["artist_key"])


# ── Building ────────────────────────────────────────────────────────────

def _row(kind: str, seed: dict, artist: str, title: str, reason: str, **extra) -> dict:
    artist_key, title_key = dismissal_keys(artist, title)
    return {
        "kind": kind,
        "artist": artist,
        "title": title,
        "artist_key": artist_key,
        "title_key": title_key,
        "seed": seed["artist"],
        "reason": reason,
        **extra,
    }


def _missing_tracks(seeds: list[dict], root: str, avoid: _Avoid, want: int) -> tuple[list[dict], bool]:
    """Tracks by artists the account plays that the library has not got.

    Returns the tracks and whether the index could not answer, in which case the
    part is abandoned: without a reliable "do they own it" there is no such thing
    as a missing track, only a guess.
    """
    if want <= 0:
        return [], False
    if not library_index.is_ready(root):
        return [], True

    def tops(seed):
        artist = discovery.resolve_artist(seed["artist"])
        if not artist or not artist.get("id"):
            return seed, None, []
        try:
            return seed, artist, deezer.artist_top_tracks(artist["id"], WEEKLY_PICKS_TOP_DEPTH)
        except Exception:
            return seed, artist, []

    with ThreadPoolExecutor(max_workers=WEEKLY_PICKS_WORKERS) as pool:
        fetched = list(pool.map(tops, seeds[:WEEKLY_PICKS_MISSING_SEEDS]))

    picked: list[dict] = []
    seen_artists = set()
    seen_songs = set()  # one version of a song per list
    for seed, artist, tracks in fetched:
        if not tracks:
            continue
        name = artist["name"]
        artist_key = _artist_key(name)
        if not artist_key or artist_key in avoid.artists or artist_key in seen_artists:
            continue
        seen_artists.add(artist_key)
        taken = 0
        for track in tracks:
            title = (track.get("title") or "").strip()
            if not title or not track.get("preview"):
                continue
            keys = dismissal_keys(name, title)
            if not all(keys) or keys in avoid.tracks:
                continue
            song = (artist_key, _song_key(title))
            if song in seen_songs:
                continue
            owned = _owned(root, name, title)
            if owned is None:
                return [], True
            if owned:
                continue
            row = _row(
                KIND_MISSING, seed, name, title,
                reason=f"You play {name}, but you have not got this one",
                deezer_artist_id=artist.get("id"),
                deezer_track_id=track.get("id"),
                preview_url=track.get("preview") or None,
                cover_url=(track.get("album") or {}).get("cover_medium"),
                duration=track.get("duration"),
            )
            picked.append(row)
            avoid.remember(row)
            seen_songs.add(song)
            taken += 1
            if taken >= WEEKLY_PICKS_PER_ARTIST or len(picked) >= want:
                break
        if len(picked) >= want:
            break
    return picked, False


def _new_artist_tracks(seeds: list[dict], user_id: str | None, root: str, avoid: _Avoid, want: int) -> list[dict]:
    """One track each from artists like the seeds that the account does not own."""
    if want <= 0:
        return []
    known_artists = (library_index.known_artists(root) or set()) | {_artist_key(seed["artist"]) for seed in seeds}
    excluded_artists = known_artists | avoid.artists | avoid.recent_artists

    def similar(seed):
        try:
            return seed, discovery.similar_artists(
                seed["artist"], limit=WEEKLY_PICKS_SIMILAR, user_id=user_id)
        except Exception:
            return seed, []

    with ThreadPoolExecutor(max_workers=WEEKLY_PICKS_WORKERS) as pool:
        per_seed = list(pool.map(similar, seeds))

    # Round-robin across seeds, so the first seed's six lookalikes do not take the
    # whole list while the seeds further down get nothing.
    queue: list[tuple[dict, dict, str]] = []
    seen: set[str] = set()
    for depth in range(WEEKLY_PICKS_SIMILAR):
        for seed, entries in per_seed:
            if depth >= len(entries):
                continue
            entry = entries[depth]
            key = _artist_key(entry["artist"])
            if not key or key in excluded_artists or key in seen:
                continue
            seen.add(key)
            queue.append((seed, entry, key))

    def taster(item):
        _seed, entry, _key = item
        try:
            return discovery.artist_taster(
                entry["artist"], deezer_id=entry.get("deezer_id"), user_id=user_id)
        except Exception:
            return None

    picked: list[dict] = []
    with ThreadPoolExecutor(max_workers=WEEKLY_PICKS_WORKERS) as pool:
        # In waves, so a full list stops asking Deezer about artists nobody will see.
        for start in range(0, len(queue), WEEKLY_PICKS_WORKERS):
            wave = queue[start:start + WEEKLY_PICKS_WORKERS]
            for (seed, entry, _key), found in zip(wave, pool.map(taster, wave)):
                if len(picked) >= want:
                    break
                if not found or not found.get("preview_url") or not (found.get("title") or "").strip():
                    continue
                name = found.get("artist") or entry["artist"]
                row = _row(
                    KIND_NEW, seed, name, found["title"].strip(),
                    reason=seed.get("reason") or f"Because you listen to {seed['artist']}",
                    deezer_artist_id=found.get("deezer_id"),
                    deezer_track_id=found.get("track_id"),
                    preview_url=found.get("preview_url"),
                    cover_url=found.get("cover"),
                    duration=found.get("duration"),
                )
                keys = (row["artist_key"], row["title_key"])
                if not all(keys) or keys in avoid.tracks or keys[0] in excluded_artists:
                    continue
                owned = _owned(root, name, row["title"])
                if owned or (owned is None and found.get("owned")):
                    continue
                picked.append(row)
                excluded_artists.add(keys[0])
                avoid.remember(row)
            if len(picked) >= want:
                break
    return picked


def _interleave(fresh: list[dict], missing: list[dict]) -> list[dict]:
    """Spread the missing tracks evenly through the list rather than in a block."""
    total = len(fresh) + len(missing)
    out: list[dict] = []
    f = m = 0
    for i in range(total):
        if m < len(missing) and (m + 0.5) / len(missing) <= (i + 0.5) / total:
            out.append(missing[m])
            m += 1
        elif f < len(fresh):
            out.append(fresh[f])
            f += 1
        else:
            out.append(missing[m])
            m += 1
    return out


def _build(user_id: str | None) -> tuple[list[dict], str, bool]:
    """A fresh list, the signal its seeds came from, and whether the missing part had to be skipped."""
    seeds, signal = discovery.taste_seeds(user_id=user_id, limit=WEEKLY_PICKS_SEEDS)
    if not seeds:
        return [], signal, False

    root = _music_root(user_id)
    avoid = _Avoid(user_id)
    missing, skipped = _missing_tracks(seeds, root, avoid, WEEKLY_PICKS_MISSING)
    fresh = _new_artist_tracks(seeds, user_id, root, avoid, WEEKLY_PICKS_SIZE - len(missing))
    return _interleave(fresh, missing), signal, skipped


# ── Storing ─────────────────────────────────────────────────────────────

def _week_rows(user_id: str | None, week: str) -> tuple[bool, list[dict]]:
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT id, kind, artist, title, reason, seed, deezer_artist_id, deezer_track_id,
                      preview_url, cover_url, duration, status
                FROM made_for_you
                WHERE user_id IS ? AND week = ? AND status IN ('live', 'dismissed')
                ORDER BY position, id""",
            (user_id, week),
        ).fetchall()
    tracks = [dict(row) for row in rows if row["status"] == "live"]
    for track in tracks:
        del track["status"]
    return bool(rows), tracks


def _store(user_id: str | None, week: str, rows: list[dict]) -> bool:
    """Make `rows` the live list for the week, retiring whatever was live."""
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # The account may have been deleted while its tracks were being fetched.
        if user_id is not None and not conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone():
            return False
        conn.execute(
            "UPDATE made_for_you SET status = 'replaced' WHERE user_id IS ? AND week = ? AND status = 'live'",
            (user_id, week),
        )
        conn.executemany(
            """INSERT INTO made_for_you
               (user_id, week, position, kind, artist, title, artist_key, title_key, reason, seed,
                deezer_artist_id, deezer_track_id, preview_url, cover_url, duration)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (user_id, week, position, r["kind"], r["artist"], r["title"], r["artist_key"],
                 r["title_key"], r["reason"], r["seed"], r.get("deezer_artist_id"),
                 r.get("deezer_track_id"), r.get("preview_url"), r.get("cover_url"), r.get("duration"))
                for position, r in enumerate(rows)
            ],
        )
        conn.execute(
            "DELETE FROM made_for_you WHERE created_at < datetime('now', ?)",
            (f"-{WEEKLY_PICKS_REMEMBER_DAYS} days",),
        )
        conn.commit()
        return True


def _present(user_id: str | None, week: str, rows: list[dict], **extra) -> dict:
    """Rows as the route returns them, each marked if it has since arrived in the library."""
    root = _music_root(user_id)
    tracks = [{**row, "owned": bool(_owned(root, row["artist"], row["title"]))} for row in rows]
    return {"week": week, "week_number": _week_number(week), "tracks": tracks, **extra}


# ── Public API ──────────────────────────────────────────────────────────

def weekly(user_id: str | None) -> dict:
    """This week's list for the account, built now if this is its first look.

    `signal` and `missing_skipped` are only known to the build that has just run,
    so they are None when the list was simply read back.
    """
    week = week_key()
    exists, rows = _week_rows(user_id, week)
    if exists:
        return _present(user_id, week, rows, signal=None, missing_skipped=None)

    with _lock_for(user_id):
        exists, rows = _week_rows(user_id, week)  # a second tab may have just built it
        if exists:
            return _present(user_id, week, rows, signal=None, missing_skipped=None)
        built, signal, skipped = _safe_build(user_id)
        if built and _store(user_id, week, built):
            _, rows = _week_rows(user_id, week)
    return _present(user_id, week, rows, signal=signal, missing_skipped=skipped)


def rebuild(user_id: str | None) -> dict:
    """Throw this week's list away and draw another.

    `rebuilt` is False when the draw found nothing, in which case the old list is
    still the answer rather than being swapped for an empty one.
    """
    week = week_key()
    with _lock_for(user_id):
        built, signal, skipped = _safe_build(user_id)
        rebuilt = bool(built) and _store(user_id, week, built)
        _, rows = _week_rows(user_id, week)
    return _present(user_id, week, rows, signal=signal, missing_skipped=skipped, rebuilt=rebuilt)


def _safe_build(user_id: str | None) -> tuple[list[dict], str, bool]:
    """`_build`, with an upstream or database failure reported as the signal "error"."""
    try:
        return _build(user_id)
    except Exception:
        _log.exception("Could not build the weekly recommendations")
        return [], "error", False


def dismiss(user_id: str | None, row_id: int) -> bool:
    """"Not for me". False when the row is not this account's, or is not on its list."""
    if not 0 < row_id <= 2**63 - 1:
        return False
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """SELECT kind, artist_key, title_key FROM made_for_you
               WHERE id = ? AND user_id IS ? AND week = ? AND status = 'live'""",
            (row_id, user_id, week_key()),
        ).fetchone()
        if not row:
            return False
        # Dismissing a new artist bans the artist; a missing track bans only itself.
        title_key = row["title_key"] if row["kind"] == KIND_MISSING else ""
        exists = conn.execute(
            """SELECT 1 FROM made_for_you_dismissed
               WHERE user_id IS ? AND artist_key = ? AND title_key = ?""",
            (user_id, row["artist_key"], title_key),
        ).fetchone()
        if not exists:
            conn.execute(
                "INSERT INTO made_for_you_dismissed (user_id, artist_key, title_key) VALUES (?, ?, ?)",
                (user_id, row["artist_key"], title_key),
            )
        conn.execute("UPDATE made_for_you SET status = 'dismissed' WHERE id = ?", (row_id,))
        conn.commit()
    return True
