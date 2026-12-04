"""
MusicGrabber - Year in review

One account's calendar year, added up: what it downloaded and from where, what
quality actually arrived, what it searched for, what it played, and (if it has
ListenBrainz connected) what it listened to everywhere else. Numbers only; the
sarcasm is the page's job.

Only the asking account's rows are counted, admins included. An admin also
gets the legacy rows with no owner, because Stats already treats those as the
admin's history from before there were accounts.
"""

import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone

import sources
from core.constants import LISTENBRAINZ_API_URL
from core.db import db_conn
from core.settings import get_setting
from toolkit import listenbrainz

_DONE = "status IN ('completed', 'completed_with_errors')"
_LOSSLESS = ("FLAC", "ALAC", "WAV", "AIFF")
_PLAYS = "FROM plays WHERE user_id IS ? AND played_at >= ? AND played_at < ?"
_KBPS = re.compile(r"(\d+)\s*kbps", re.I)


def default_year(now: datetime | None = None) -> int:
    """This year, except in January, when last year is the one worth reviewing."""
    now = now or datetime.now(timezone.utc)
    return now.year - 1 if now.month == 1 else now.year


def _label(source_id: str) -> tuple[str, str]:
    """The id and label to show a source under. Amazon is a road into Zarz, so
    it counts as Zarz; a retired source keeps its old name."""
    source = sources.get(source_id)
    if source is None:
        return source_id, source_id.capitalize()
    if source.route_of:
        source = sources.get(source.route_of) or source
    return source.id, source.label


def _quality(rows: list[tuple[str | None, int]]) -> dict:
    """Sort what arrived into lossless, lossy, fakes, and unknowns.

    A label reads like `FLAC 44.1kHz 16bit, checked: probable mp3 transcode` or
    `OPUS 256kbps (from AAC)`: the delivered format first, where it came from in
    brackets, and the lossless check's verdict after a comma.
    """
    lossless = lossy = unknown = fake = from_lossless = 0
    formats: Counter = Counter()
    by_delivered: Counter = Counter()
    lowest: tuple[int, str] | None = None
    for label, count in rows:
        if not label:
            unknown += count
            continue
        delivered = label.split("(")[0].split(",")[0].strip()
        by_delivered[delivered] += count
        fmt = delivered.split()[0].upper() if delivered else ""
        formats[fmt] += count
        if "transcode" in label.lower():
            fake += count
        elif fmt in _LOSSLESS:
            lossless += count
        else:
            lossy += count
            if "(from FLAC" in label or "(from ALAC" in label:
                from_lossless += count
        kbps = _KBPS.search(delivered)
        if kbps and (lowest is None or int(kbps.group(1)) < lowest[0]):
            lowest = (int(kbps.group(1)), delivered)
    top_format = formats.most_common(1)[0] if formats else None
    return {
        "lossless": lossless,
        "lossy": lossy,
        "unknown": unknown,
        "fake_lossless": fake,
        "converted_from_lossless": from_lossless,
        "top_format": {"format": top_format[0], "count": top_format[1]} if top_format else None,
        "lowest": {"quality": lowest[1], "count": by_delivered[lowest[1]]} if lowest else None,
    }


def _listenbrainz(user_id: str | None, year: int, today: datetime) -> list[dict] | None:
    """Top artists from listenbrainz.org for this year (or last year, which its
    statistics call `year`). None when there is nothing to ask or no answer."""
    username = get_setting("listenbrainz_user", "", user_id=user_id)
    server = (get_setting("listenbrainz_url", "", user_id=user_id) or "").strip().rstrip("/")
    if not username or (server and server != LISTENBRAINZ_API_URL.rstrip("/")):
        return None
    stats_range = {today.year: "this_year", today.year - 1: "year"}.get(year)
    if stats_range is None:
        return None
    try:
        artists = listenbrainz.top_artists(username, 5, stats_range=stats_range)
    except Exception:
        return None
    return [{"artist": artist, "listens": listens} for artist, listens in artists] or None


def build(user_id: str | None, year: int, include_legacy: bool = False,
          now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    start, end = f"{year:04d}-01-01", f"{year + 1:04d}-01-01"
    owner = "(user_id = ? OR user_id IS NULL)" if include_legacy else "user_id IS ?"
    jobs = f"FROM jobs WHERE {owner} AND created_at >= ? AND created_at < ?"
    # The catalogue (artists, sources, quality) is what is still in the library:
    # a download binned since, or a test that tidied up after itself, is gone.
    done = f"{jobs} AND {_DONE}"
    kept = f"{done} AND COALESCE(file_deleted, 0) = 0"
    logs = f"FROM search_logs WHERE {owner} AND created_at >= ? AND created_at < ?"
    window = (user_id, start, end)

    with db_conn() as conn:
        conn.row_factory = sqlite3.Row

        statuses = {r["status"]: r["n"] for r in conn.execute(
            f"SELECT status, COUNT(*) AS n {jobs} GROUP BY status", window)}
        still_here = conn.execute(f"SELECT COUNT(*) AS n {kept}", window).fetchone()["n"]
        first = conn.execute(f"SELECT artist, title, created_at {done} ORDER BY created_at LIMIT 1", window).fetchone()
        by_month = {int(r["m"]): r["n"] for r in conn.execute(
            f"SELECT strftime('%m', created_at) AS m, COUNT(*) AS n {done} GROUP BY m", window)}
        hour = conn.execute(f"SELECT CAST(strftime('%H', created_at) AS INTEGER) AS h, COUNT(*) AS n "
                  f"{done} GROUP BY h ORDER BY n DESC LIMIT 1", window).fetchone()
        day = conn.execute(f"SELECT DATE(created_at) AS d, COUNT(*) AS n {done} "
                 "GROUP BY d ORDER BY n DESC LIMIT 1", window).fetchone()

        source_counts: Counter = Counter()
        labels = {}
        for r in conn.execute(f"SELECT COALESCE(source, 'youtube') AS s, COUNT(*) AS n {kept} GROUP BY s", window):
            sid, label = _label(r["s"])
            source_counts[sid] += r["n"]
            labels[sid] = label

        # Artists by download, grouped case-insensitively, each with the source
        # that brought most of them in.
        per_artist: dict[str, Counter] = defaultdict(Counter)
        spelling: dict[str, Counter] = defaultdict(Counter)
        for r in conn.execute(f"SELECT artist, COALESCE(source, 'youtube') AS s, COUNT(*) AS n {kept} "
                    "AND artist IS NOT NULL AND artist != '' GROUP BY artist, s", window):
            key = r["artist"].casefold()
            sid, label = _label(r["s"])
            labels[sid] = label
            per_artist[key][sid] += r["n"]
            spelling[key][r["artist"]] += r["n"]
        ranked = sorted(per_artist, key=lambda k: -sum(per_artist[k].values()))[:5]
        top_artists = [{
            "artist": spelling[k].most_common(1)[0][0],
            "count": sum(per_artist[k].values()),
            "source": labels[per_artist[k].most_common(1)[0][0]],
        } for k in ranked]

        quality = _quality([(r["q"], r["n"]) for r in conn.execute(
            f"SELECT audio_quality AS q, COUNT(*) AS n {kept} GROUP BY q", window)])

        searched = conn.execute(f"SELECT COUNT(*) AS total, SUM(result_count = 0) AS empty {logs}", window).fetchone()
        searched_artist = conn.execute(f"SELECT MAX(artist) AS artist, COUNT(*) AS n {logs} "
                             "AND artist IS NOT NULL AND artist != '' "
                             "GROUP BY lower(artist) ORDER BY n DESC LIMIT 1", window).fetchone()
        nothing = conn.execute(f"SELECT query {logs} AND result_count = 0 "
                     "ORDER BY created_at DESC LIMIT 1", window).fetchone()

        heard = (user_id, start, end)
        play_total = conn.execute("SELECT COUNT(*) AS n, COALESCE(SUM(listened_seconds), 0) AS s "
                        f"{_PLAYS}", heard).fetchone()
        players = {r["player"]: r["n"] for r in conn.execute(
            f"SELECT player, COUNT(*) AS n {_PLAYS} GROUP BY player", heard)}
        top_track = conn.execute(f"SELECT MAX(artist) AS artist, MAX(title) AS title, COUNT(*) AS n {_PLAYS} "
                       "AND artist != '' AND title != '' "
                       "GROUP BY lower(artist), lower(title) ORDER BY n DESC LIMIT 1", heard).fetchone()
        top_played = conn.execute(f"SELECT MAX(artist) AS artist, COUNT(*) AS n {_PLAYS} AND artist != '' "
                        "GROUP BY lower(artist) ORDER BY n DESC LIMIT 1", heard).fetchone()

    completed = statuses.get("completed", 0) + statuses.get("completed_with_errors", 0)
    return {
        "year": year,
        "complete": year < now.year,
        "downloads": {
            "completed": completed,
            "still_here": still_here,
            "failed": statuses.get("failed", 0),
            "cancelled": statuses.get("cancelled", 0),
            "first": dict(first) if first else None,
            "by_month": [by_month.get(m, 0) for m in range(1, 13)],
            "busiest_hour": {"hour": hour["h"], "count": hour["n"]} if hour else None,
            "busiest_day": {"date": day["d"], "count": day["n"]} if day else None,
        },
        "top_artists": top_artists,
        "sources": [{"id": sid, "label": labels[sid], "count": n} for sid, n in source_counts.most_common()],
        "quality": quality,
        "searches": {
            "total": searched["total"] or 0,
            "found_nothing": searched["empty"] or 0,
            "top_artist": dict(searched_artist) if searched_artist else None,
            "last_empty": nothing["query"] if nothing else None,
        },
        "plays": {
            "count": play_total["n"],
            "hours": round(play_total["s"] / 3600, 1),
            "players": players,
            "top_track": dict(top_track) if top_track else None,
            "top_artist": dict(top_played) if top_played else None,
        },
        "listenbrainz": _listenbrainz(user_id, year, now),
    }
