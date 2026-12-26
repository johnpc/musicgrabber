"""
MusicGrabber - Torrents Source

Whole albums from the user's torrent indexers. Prowlarr finds the releases and
hands the chosen one to qBittorrent; MusicGrabber watches qBittorrent until
every file is there, works out which file is which track, and each track then
travels the direct pipeline like any other download.

Copied, never moved: the torrent carries on seeding exactly as it was. Nothing
in qBittorrent is ever stopped, removed or deleted by MusicGrabber, a torrent
it gives up on included. That one is left to finish (or not) in its own time,
and asking for the album again picks it up then, for nothing.

Albums only and opt-in, and asked after Usenet and a whole Soulseek folder,
because a torrent can take hours where those take seconds. A dead swarm is
given up on in minutes; a slow one gets TORRENT_MAX_HOURS. It needs Prowlarr,
qBittorrent, and qBittorrent's download folder mounted where MusicGrabber can
see it (read-only is best: then copying is all it can do).
"""

import hashlib
import shutil
import time
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote

import httpx

from core.constants import (
    INCOMING_AUDIO_EXTENSIONS, PROWLARR_GRAB_APPEAR_SECONDS, PROWLARR_MAX_ATTEMPTS, TIER_LOSSLESS, TIER_LOSSY_320,
    TORRENT_INCOMPLETE_SWARM_MINUTES, TORRENT_MAX_HOURS, TORRENT_METADATA_MINUTES, TORRENT_POLL_SECONDS,
    TORRENT_STALL_MINUTES, kbps_to_tier,
)
from core.settings import get_setting
from toolkit import cue, qbittorrent
from toolkit.files import verify_copy
from toolkit.prowlarr import grab, prowlarr_configured, rank_releases, release_preference, search_album
from toolkit.release_files import NotTheAlbum, album_tracks, check_file_names, safely_inside, track_size
from sources.base import Source, declared_kbps, scheme

_SCHEME = "torrent://"
# States where qBittorrent itself is holding the torrent back (its queue is
# full, or somebody stopped it): not the swarm's fault, so not a stall.
_HELD_BACK = {"queuedDL", "stoppedDL", "pausedDL"}


class _Cancelled(Exception):
    """The import was cancelled while we were busy on its behalf."""


class _GrabRefused(Exception):
    """The indexer would not hand the torrent over. Costs nothing, so it is
    not one of the album's attempts."""


class _AttemptFailed(Exception):
    """A torrent did not give us the album. The message says why, worded to
    follow its name ("... found nobody to download it from ...")."""


# ---------------------------------------------------------------------------
# Where qBittorrent's files are, as MusicGrabber sees them
# ---------------------------------------------------------------------------

def _downloads_root() -> Path | None:
    raw = (get_setting("qbittorrent_downloads_path") or "").strip()
    return Path(raw) if raw else None


def _local_path(content_path: str) -> Path | None:
    """A torrent's files (its folder, or its one file), found from where
    MusicGrabber can see them.

    qBittorrent says where they are from inside its own container ("/downloads/
    Album"). Mounted at the same path on both sides, that works as it is.
    Otherwise it is looked for under the folder set in Settings, relative to
    qBittorrent's own save folder, then by its last one or two parts.
    """
    root = _downloads_root()
    if not (root and content_path):
        return None
    reported = PurePosixPath(content_path)
    candidates = [Path(reported)]
    try:
        candidates.append(root / reported.relative_to(qbittorrent.save_path()))
    except (ValueError, httpx.HTTPError, RuntimeError):
        pass
    candidates += [root.joinpath(*reported.parts[-depth:]) for depth in (1, 2) if len(reported.parts) > depth]
    for candidate in candidates:
        if safely_inside(root, candidate) and candidate.exists():
            return candidate
    return None


# ---------------------------------------------------------------------------
# Grabbing a torrent and waiting for qBittorrent
# ---------------------------------------------------------------------------

def _ranked(found: list[dict], artist: str, album_title: str, titles: list[str], various: bool,
            other_titles: tuple[str, ...] = (), atmos: bool = False) -> list[dict]:
    """The album's torrents in the order to try them: best quality first, more
    seeders first within it, and any reporting no seeders at all after the
    rest (not never: The Pirate Bay's counts are often stale). One with fewer
    files than the album has tracks is a disc image, which is only any use with
    a cue sheet, so it goes after the torrents of the same quality that have a
    file per track. One without a sheet is turned down from its file names
    seconds after the grab, which costs an attempt but not a download."""
    ranked = rank_releases(found, artist, album_title, various=various, other_titles=other_titles, atmos=atmos)
    return sorted(ranked, key=lambda r: (
        not r.get("seeders"), release_preference(r["described"]),
        bool(r.get("files") and r["files"] < len(titles)), -(r.get("seeders") or 0),
    ))


def _find_new_torrent(info_hash: str, title: str, report) -> qbittorrent.Torrent:
    deadline = time.monotonic() + PROWLARR_GRAB_APPEAR_SECONDS
    while time.monotonic() < deadline:
        try:
            found = qbittorrent.torrent(info_hash)
        except (httpx.HTTPError, RuntimeError) as exc:
            print(f"Torrents: could not ask qBittorrent about {title}: {exc}")
            found = None
        if found is not None:
            return found
        report(f"Torrents: waiting for qBittorrent to pick up {title}")
        time.sleep(TORRENT_POLL_SECONDS / 5)
    raise _AttemptFailed(
        f"never turned up in qBittorrent within {PROWLARR_GRAB_APPEAR_SECONDS}s "
        "(check Prowlarr sends torrents to qBittorrent)"
    )


def _stage(current: qbittorrent.Torrent, title: str) -> str:
    if current.fetching_metadata:
        return f"Torrents: asking the swarm what {title} holds"
    if current.state == "queuedDL":
        return f"Torrents: {title} is waiting in qBittorrent's queue"
    if current.state in ("stoppedDL", "pausedDL"):
        return f"Torrents: {title} is stopped in qBittorrent, waiting for it to be started"
    percent = int(current.progress * 100)
    seeds = f"{current.seeds} seed{'' if current.seeds == 1 else 's'}"
    speed = f"{current.dlspeed / 1_000_000:.1f} MB/s" if current.dlspeed >= 100_000 else f"{current.dlspeed // 1000} kB/s"
    left = f", about {max(1, current.eta // 60)} min left" if 0 < current.eta < 8_640_000 else ""
    return f"Torrents: downloading {title}, {percent}%, {seeds}, {speed}{left}"


def _download_release(release: dict, info_hash: str, existing: qbittorrent.Torrent | None,
                      artist: str, titles: list[str], report, attempt: str) -> qbittorrent.Torrent:
    """Grab one torrent, unless it is already in qBittorrent, and wait for all
    of it. Returns the finished torrent. Every way out but success leaves the
    torrent in qBittorrent, untouched."""
    title = release["title"]
    if existing is not None:
        print(f"Torrents: picking up {title} already in qBittorrent ({existing.state})")
        current = existing
    else:
        seeders = release.get("seeders")
        seeds = f", {seeders} seeder{'' if seeders == 1 else 's'}" if seeders is not None else ""
        report(f"Torrents{attempt}: grabbing {title} ({release['described']['label']}{seeds}) "
               f"from {release.get('indexer', 'an indexer')}")
        try:
            grab(release)
        except httpx.HTTPStatusError as exc:
            raise _GrabRefused(f"{release.get('indexer', 'the indexer')} refused it (HTTP {exc.response.status_code})")
        except httpx.HTTPError as exc:
            raise _GrabRefused(f"Prowlarr could not be reached ({exc})")
        current = _find_new_torrent(info_hash, title, report)

    names_checked = False
    last_downloaded, last_arrival = current.downloaded, time.monotonic()
    incomplete_since = None
    while True:
        if current.finished:
            return current
        if current.state in ("error", "missingFiles"):
            raise _AttemptFailed(f"stopped with an error in qBittorrent ({current.state}), and is left there")
        age = time.time() - current.added_on
        held_back = current.state in _HELD_BACK
        if current.fetching_metadata:
            if age > TORRENT_METADATA_MINUTES * 60:
                raise _AttemptFailed(
                    f"found nobody to download it from in {TORRENT_METADATA_MINUTES} minutes, "
                    "and is left in qBittorrent in case somebody turns up"
                )
        elif not names_checked:
            try:
                check_file_names(qbittorrent.files(current.hash), artist, titles)
            except NotTheAlbum as exc:
                raise _AttemptFailed(f"{exc}, and is left in qBittorrent")
            except (httpx.HTTPError, RuntimeError) as exc:
                print(f"Torrents: could not read {title}'s file list: {exc}")
            else:
                names_checked = True

        if current.downloaded > last_downloaded or held_back:
            last_downloaded, last_arrival = current.downloaded, time.monotonic()
        elif not current.fetching_metadata and time.monotonic() - last_arrival > TORRENT_STALL_MINUTES * 60:
            raise _AttemptFailed(
                f"received nothing for {TORRENT_STALL_MINUTES} minutes at {int(current.progress * 100)}%, "
                "and is left in qBittorrent in case it picks up"
            )
        if 0 <= current.availability < 1 and not (current.fetching_metadata or held_back):
            incomplete_since = incomplete_since or time.monotonic()
            if time.monotonic() - incomplete_since > TORRENT_INCOMPLETE_SWARM_MINUTES * 60:
                raise _AttemptFailed(
                    f"had nobody with all of it for {TORRENT_INCOMPLETE_SWARM_MINUTES} minutes, so could "
                    "never finish, and is left in qBittorrent in case a whole copy turns up"
                )
        else:
            incomplete_since = None
        if age > TORRENT_MAX_HOURS * 3600:
            raise _AttemptFailed(
                f"was still at {int(current.progress * 100)}% after {TORRENT_MAX_HOURS} hours, "
                "and is left in qBittorrent to finish on its own"
            )

        report(_stage(current, title) + attempt)
        time.sleep(TORRENT_POLL_SECONDS)
        try:
            latest = qbittorrent.torrent(current.hash)
        except (httpx.HTTPError, RuntimeError) as exc:
            # qBittorrent restarting, or the VPN in front of it having a moment.
            print(f"Torrents: could not ask qBittorrent about {title}: {exc}")
            continue
        if latest is None:
            raise _AttemptFailed("vanished from qBittorrent (removed by hand?)")
        current = latest


# ---------------------------------------------------------------------------
# From a finished torrent to tracks
# ---------------------------------------------------------------------------

def _results(current: qbittorrent.Torrent, release: dict, artist: str, titles: list[str],
             lengths: list[int | None] | None) -> dict[int, dict]:
    """{index: result} for the tracks this torrent holds. Raises _AttemptFailed,
    saying what it turned out to be, when it is not the album."""
    location = _local_path(current.content_path)
    if location is None:
        raise _AttemptFailed(
            f"finished in {current.content_path}, which MusicGrabber cannot see. "
            "Check qBittorrent's download folder in Settings, Connections"
        )
    try:
        picks = album_tracks(location, artist, titles, lengths)
    except NotTheAlbum as exc:
        if exc.kind == "packed":
            raise _AttemptFailed("arrived packed in archives, which MusicGrabber does not unpack")
        raise _AttemptFailed(str(exc))

    root = _downloads_root()
    described = release["described"]
    channel = f"{release.get('indexer', 'Torrent')} · {described['label']}"
    results = {}
    for index, (track, confidence) in picks.items():
        url = _SCHEME + quote(str(track["path"].relative_to(root)))
        if "start" in track:
            # One of the tracks a cue sheet finds in an image, cut out when it downloads.
            url = cue.handle(url, track["start"], track["end"])
        file_id = "torrent_" + hashlib.md5(url.encode(), usedforsecurity=False).hexdigest()[:12]
        seconds = track["seconds"]
        results[index] = {
            "id": file_id,
            "video_id": file_id,
            "title": track["title"] or titles[index],
            "artist": artist,
            "album": track["album"],
            "year": track["year"],
            "channel": channel,
            "quality": track["quality"],
            # Pinned as part of a whole release, like a Soulseek album folder.
            "relevance_score": 1000,
            "score_breakdown": ["via=torrent-release", f"release={release['title']}"],
            "match_confidence": round(confidence, 3),
            "source": "torrents",
            "duration": f"{seconds // 60}:{seconds % 60:02d}" if seconds else "",
            "thumbnail": "",
            "size": track_size(track),
            "source_url": url,
        }
    print(f"Torrents: {release['title']} holds {len(results)} of {len(titles)} tracks ({described['label']})")
    return results


def fetch_album(artist: str, album_title: str, titles: list[str], *,
                lengths: list[int | None] | None = None, alone: bool = False,
                various: bool = False, other_titles: tuple[str, ...] = (), progress=None,
                atmos: bool = False) -> dict[int, dict]:
    """Download the best torrent of this album and say which file is which track.

    Torrents are tried in _ranked's order. Each grab is an attempt, whether
    the swarm turns out dead or the torrent is not the album; after
    PROWLARR_MAX_ATTEMPTS of those the album goes track by track, unless
    nothing else could fetch it. A torrent already in qBittorrent (an earlier
    try that was given up on, then finished) is looked at again for nothing.
    An album with another name (other_titles) is searched for under each, as
    one list of torrents and one set of attempts. atmos fetches its Dolby Atmos
    release instead (see toolkit.prowlarr.describe_release).
    """
    if not (prowlarr_configured() and qbittorrent.qbittorrent_configured() and _downloads_root()):
        print("Torrents: needs Prowlarr, qBittorrent and qBittorrent's download folder all set in Settings")
        return {}

    def report(text: str) -> None:
        if progress is not None and progress(text) is False:
            raise _Cancelled()

    try:
        wanted = f"{artist} - {album_title}" + (" (Dolby Atmos)" if atmos else "")
        report(f"Torrents: asking Prowlarr for {wanted}")
        found = search_album(artist, [album_title, *other_titles], "torrent", various, atmos=atmos)
        releases = _ranked(found, artist, album_title, titles, various, other_titles, atmos=atmos)
    except _Cancelled:
        return {}
    except Exception as exc:
        print(f"Torrents: search for '{artist} - {album_title}' failed: {exc}")
        return {}
    if not releases:
        print(f"Torrents: no torrent of '{artist} - {album_title}'")
        return {}

    limit = None if alone else PROWLARR_MAX_ATTEMPTS
    attempts = 0
    refusing: set = set()
    last_reason = ""
    try:
        for release in releases:
            if limit is not None and attempts >= limit:
                break
            title = release["title"]
            info_hash = qbittorrent.hash_of(release)
            if release.get("indexerId") in refusing:
                continue
            if not info_hash:
                # Without its hash there is no telling which torrent in
                # qBittorrent is this one, so it is not grabbed blind.
                print(f"Torrents: skipping {title}: Prowlarr gave no hash for it")
                continue
            attempt = f" (attempt {attempts + 1} of {limit})" if limit else f" (attempt {attempts + 1})"
            if last_reason:
                attempt += f"; the last one {last_reason}"
            try:
                existing = qbittorrent.torrent(info_hash)
            except (httpx.HTTPError, RuntimeError) as exc:
                print(f"Torrents: qBittorrent could not be asked ({exc}), so torrents stop here")
                return {}
            try:
                current = _download_release(release, info_hash, existing, artist, titles, report, attempt)
                report(f"Torrents: matching {title} to the tracklist")
                return _results(current, release, artist, titles, lengths)
            except _GrabRefused as exc:
                refusing.add(release.get("indexerId"))
                print(f"Torrents: {title}: {exc}; skipping that indexer for this album")
            except _AttemptFailed as exc:
                attempts += existing is None
                last_reason = str(exc)
                print(f"Torrents: {title} {exc}")
    except _Cancelled:
        print(f"Torrents: '{artist} - {album_title}' cancelled; anything in qBittorrent is left as it is")
        return {}
    print(f"Torrents: no torrent of '{artist} - {album_title}' worked after {attempts} attempt(s)")
    return {}


# ---------------------------------------------------------------------------
# One track copied out of qBittorrent's folder
# ---------------------------------------------------------------------------

def _release_path(source_url: str) -> Path:
    """The file a torrent:// handle names, refused unless it is an audio file
    inside qBittorrent's download folder."""
    root = _downloads_root()
    if root is None:
        raise Exception("qBittorrent's download folder is not set in Settings")
    relative = Path(unquote(cue.split_handle(source_url)[0][len(_SCHEME):]))
    path = root / relative
    if relative.is_absolute() or path.suffix.lower() not in INCOMING_AUDIO_EXTENSIONS or not safely_inside(root, path):
        raise Exception(f"{source_url} is not a track in qBittorrent's download folder")
    if not path.is_file():
        raise Exception(f"{path.name} is no longer in qBittorrent's folder")
    return path


def download(source_url: str, output_path: Path, artist: str = "", title: str = "") -> None:
    """Copy the track into this job's staging folder, checked by size and
    SHA-256. Never a move: qBittorrent's copy stays put and keeps seeding.
    A track a cue sheet found in an image is cut out of it, the image only read."""
    source = _release_path(source_url)
    output_path = Path(output_path)
    segment = cue.split_handle(source_url)[1]
    if segment:
        cue.cut(source, *segment, output_path)
        print(f"Torrents: cut track {cue.describe(segment)} out of {source.name} into staging (the torrent keeps seeding)")
        return
    shutil.copy2(source, output_path)
    verified, reason = verify_copy(source, output_path)
    if not verified:
        output_path.unlink(missing_ok=True)
        raise Exception(f"copy of {source.name} failed its check ({reason})")
    print(f"Torrents: copied {source.name} into staging (checked; the torrent keeps seeding)")


def _download_ext(source_url: str) -> str:
    image, segment = cue.split_handle(source_url)
    if segment:
        return ".flac"  # cut out of its image as FLAC, whatever the image is
    return Path(unquote(image)).suffix.lower() or ".flac"


def _search(_query: str, _limit: int = 10) -> list[dict]:
    return []  # albums only; never part of the track search


def _health() -> tuple[bool, str]:
    """Off is simply out of play. On, both services must answer."""
    if not (prowlarr_configured() and qbittorrent.qbittorrent_configured()):
        return True, ""
    try:
        qbittorrent.save_path()
    except Exception as exc:
        return False, f"qBittorrent unreachable ({exc})"
    return True, ""


def _estimate_tier(result: dict) -> tuple[int, bool]:
    """Read from the file itself, so believed."""
    quality = (result.get("quality") or "").upper()
    if quality.startswith(("FLAC", "ALAC", "WAV")):
        return TIER_LOSSLESS, True
    kbps = declared_kbps(quality)
    if kbps:
        return kbps_to_tier(kbps), True
    return TIER_LOSSY_320, False


SOURCE = Source(
    id="torrents",
    label="Torrents",
    badge="TOR",
    colour="#a16207",
    pipeline="direct",
    search=_search,
    health=_health,
    owns_url=scheme("torrent"),
    expected_hosts="a torrent:// handle",
    estimate_tier=_estimate_tier,
    max_per_search=0,
    default_enabled=False,
    services=("prowlarr", "qbittorrent"),
    quick=False,
    download=download,
    download_ext_of=_download_ext,
    fetch_album=fetch_album,
    fetch_album_last=True,
    whole_release=lambda _handle: True,
    albums_only=True,
)
