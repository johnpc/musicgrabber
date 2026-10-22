"""
MusicGrabber - Prowlarr Source

Whole albums from the user's Usenet indexers. Prowlarr finds the releases and
hands the chosen one to SABnzbd; MusicGrabber watches SABnzbd until the files
land, works out which file is which track, and each track then travels the
direct pipeline like any other download.

Albums only: it never answers the track search. Opt-in, and it needs Prowlarr,
SABnzbd, and SABnzbd's completed folder mounted where MusicGrabber can see it.

Nothing is ever deleted from SABnzbd: not a job, not a history entry, not a
file. A track that is imported is moved out of SABnzbd's folder; everything
else in there (the nfo, the sfv, the sleeve scan, a track the album did not
want) stays exactly where SABnzbd put it.
"""

import errno
import hashlib
import os
import shutil
import threading
import time
from pathlib import Path
from urllib.parse import quote, unquote

import httpx

from core.constants import (
    AUDIO_EXTENSIONS, PROWLARR_GRAB_APPEAR_SECONDS, PROWLARR_MAX_ATTEMPTS, PROWLARR_MIN_TRACK_SHARE,
    PROWLARR_POLL_SECONDS, TIER_LOSSLESS, TIER_LOSSY_320, TIMEOUT_PROWLARR_DOWNLOAD, kbps_to_tier,
)
from core.settings import get_setting
from toolkit import sabnzbd
from toolkit.matching import core_string
from toolkit.prowlarr import grab, prowlarr_configured, prowlarr_version, rank_releases, search_releases
from toolkit.release_files import audio_files, match_tracklist, read_track
from toolkit.slskd import verify_copy
from sources.base import Source, declared_kbps, scheme

_SCHEME = "prowlarr://"

# SABnzbd jobs already spoken for, so two attempts at identically named posts
# (common: the same release posted twice) never both claim the first one.
_claimed: set[str] = set()
_claimed_lock = threading.Lock()


class _Cancelled(Exception):
    """The import was cancelled while we were busy on its behalf."""


class _GrabRefused(Exception):
    """The indexer would not hand the release over. Costs no download, so it is
    not one of the album's attempts."""


class _AttemptFailed(Exception):
    """A release was grabbed and did not give us the album."""


# ---------------------------------------------------------------------------
# Where SABnzbd's files are, as MusicGrabber sees them
# ---------------------------------------------------------------------------

def _downloads_root() -> Path | None:
    raw = (get_setting("sabnzbd_downloads_path") or "").strip()
    return Path(raw) if raw else None


def _safely_inside(root: Path, path: Path) -> bool:
    """path is strictly inside root, and no folder on the way is a symlink.

    The rule for anything we take files out of: a symlink in SABnzbd's folder
    pointing at /music or /etc must not turn an import into a raid.
    """
    try:
        relative = path.relative_to(root)
    except ValueError:
        return False
    if not relative.parts or ".." in relative.parts:
        return False
    here = root
    for part in relative.parts:
        here = here / part
        if here.is_symlink():
            return False
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _local_folder(storage: str) -> Path | None:
    """SABnzbd's finished folder, found from where MusicGrabber can see it.

    Mounted at the same path on both sides (the easy way), SABnzbd's own path
    works as it is. Otherwise the release folder, or category/release folder,
    is looked for under SABnzbd's completed folder as set in Settings.
    """
    root = _downloads_root()
    if not (root and storage):
        return None
    reported = Path(storage)
    candidates = [reported] + [
        root.joinpath(*reported.parts[-depth:])
        for depth in (1, 2) if len(reported.parts) > depth
    ]
    for candidate in candidates:
        if _safely_inside(root, candidate) and candidate.is_dir():
            return candidate
    return None


# ---------------------------------------------------------------------------
# Grabbing a release and waiting for SABnzbd
# ---------------------------------------------------------------------------

def _claim(job: sabnzbd.SabJob) -> bool:
    with _claimed_lock:
        if job.nzo_id in _claimed:
            return False
        _claimed.add(job.nzo_id)
        return True


def _already_there(title: str) -> sabnzbd.SabJob | None:
    """This release already in SABnzbd, from a run a restart interrupted.

    Picked up rather than grabbed again, as long as it is still going or its
    files are still waiting. A failed one, or one whose files have gone, is not.
    """
    for job in sabnzbd.jobs_named(title):
        if job.state == "failed":
            continue
        if job.state == "completed":
            folder = _local_folder(job.storage)
            if not (folder and audio_files(folder)):
                continue
        if _claim(job):
            return job
    return None


def _wait_for_new_job(title: str, before: set[str], report) -> sabnzbd.SabJob:
    """The job a grab just created: a name match that was not there before."""
    deadline = time.monotonic() + PROWLARR_GRAB_APPEAR_SECONDS
    while time.monotonic() < deadline:
        for job in sabnzbd.jobs_named(title):
            if job.nzo_id not in before and _claim(job):
                return job
        report(f"Usenet: waiting for SABnzbd to pick up {title}")
        time.sleep(PROWLARR_POLL_SECONDS)
    raise _AttemptFailed(
        f"SABnzbd never showed it after {PROWLARR_GRAB_APPEAR_SECONDS}s "
        "(a duplicate it was told to discard, or Prowlarr sent it to another client)"
    )


def _stage(job: sabnzbd.SabJob, title: str) -> str:
    if job.state == "downloading":
        return f"Usenet: downloading {title}, {job.percentage}%"
    if job.state == "queued":
        return f"Usenet: {title} is {job.detail.lower() or 'queued'} in SABnzbd"
    return f"Usenet: SABnzbd is checking and unpacking {title} ({job.detail.lower()})"


def _download_release(release: dict, report, attempt: str) -> Path:
    """Grab one release and wait for its files. Returns the finished folder."""
    title = release["title"]
    label = release["described"]["label"]

    job = _already_there(title)
    if job is not None:
        print(f"Prowlarr: picking up {title} already in SABnzbd ({job.state})")
    else:
        before = {j.nzo_id for j in sabnzbd.jobs_named(title)}
        report(f"Usenet{attempt}: grabbing {title} ({label}) from {release.get('indexer', 'an indexer')}")
        try:
            grab(release)
        except httpx.HTTPStatusError as exc:
            raise _GrabRefused(f"{release.get('indexer', 'the indexer')} refused it (HTTP {exc.response.status_code})")
        except httpx.HTTPError as exc:
            raise _GrabRefused(f"Prowlarr could not be reached ({exc})")
        job = _wait_for_new_job(title, before, report)

    deadline = time.monotonic() + TIMEOUT_PROWLARR_DOWNLOAD
    while True:
        try:
            current = sabnzbd.job(job.nzo_id)
        except (httpx.HTTPError, RuntimeError) as exc:
            # SABnzbd restarting, or a blip: the job is still its business.
            print(f"Prowlarr: could not ask SABnzbd about {title}: {exc}")
            current = job
        if current is None:
            raise _AttemptFailed("SABnzbd has lost track of it (removed from its queue and history?)")
        if current.state == "completed":
            break
        if current.state == "failed":
            raise _AttemptFailed(current.fail_message or "SABnzbd could not complete it")
        report(_stage(current, title) + attempt)
        if time.monotonic() > deadline:
            raise _AttemptFailed(
                f"still not finished after {TIMEOUT_PROWLARR_DOWNLOAD // 60} minutes; "
                "it is left in SABnzbd to finish on its own"
            )
        job = current
        time.sleep(PROWLARR_POLL_SECONDS)

    folder = _local_folder(current.storage)
    if folder is None:
        raise _AttemptFailed(
            f"SABnzbd put it in {current.storage}, which MusicGrabber cannot see. "
            "Check SABnzbd's completed folder in Settings, Connections"
        )
    return folder


# ---------------------------------------------------------------------------
# From a finished folder to tracks
# ---------------------------------------------------------------------------

def _results(folder: Path, release: dict, artist: str, titles: list[str]) -> dict[int, dict]:
    """{index: result} for the tracks this release holds, or {} when it is not
    the album: too few of its tracks, or nothing but a single file per side."""
    files = audio_files(folder)
    if not files:
        print(f"Prowlarr: no audio files in {folder} (still archived, or not music at all)")
        return {}
    picks = match_tracklist([read_track(path, artist) for path in files], titles)
    if len(picks) <= PROWLARR_MIN_TRACK_SHARE * len(titles):
        print(
            f"Prowlarr: {release['title']} matched {len(picks)} of {len(titles)} tracks; "
            "not this album, or not this edition of it"
        )
        return {}

    root = _downloads_root()
    described = release["described"]
    channel = f"{release.get('indexer', 'Usenet')} · {described['label']}"
    results = {}
    for index, (track, confidence) in picks.items():
        url = _SCHEME + quote(str(track["path"].relative_to(root)))
        file_id = "prowlarr_" + hashlib.md5(url.encode()).hexdigest()[:12]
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
            "score_breakdown": ["via=usenet-release", f"release={release['title']}"],
            "match_confidence": round(confidence, 3),
            "source": "prowlarr",
            "duration": f"{seconds // 60}:{seconds % 60:02d}" if seconds else "",
            "thumbnail": "",
            "size": track["path"].stat().st_size,
            "source_url": url,
        }
    print(
        f"Prowlarr: {release['title']} holds {len(results)} of {len(titles)} tracks "
        f"({described['label']})"
    )
    return results


def fetch_album(artist: str, album_title: str, titles: list[str], *,
                alone: bool = False, progress=None) -> dict[int, dict]:
    """Download the best release of this album and say which file is which track.

    Releases are tried best first (see toolkit.prowlarr.rank_releases). One
    that fails to download or turns out not to be the album is an attempt;
    after PROWLARR_MAX_ATTEMPTS of those the album goes to the other sources,
    unless there are none, in which case every release gets its turn. An
    indexer refusing a grab costs nothing, so is not an attempt, but its other
    releases are skipped. A name that has already failed goes to the back.
    """
    if not (prowlarr_configured() and sabnzbd.sabnzbd_configured() and _downloads_root()):
        print("Prowlarr: needs Prowlarr, SABnzbd and SABnzbd's completed folder all set in Settings")
        return {}

    def report(text: str) -> None:
        if progress is not None and progress(text) is False:
            raise _Cancelled()

    try:
        report(f"Usenet: asking Prowlarr for {artist} - {album_title}")
        releases = rank_releases(search_releases(f"{artist} {album_title}"), artist, album_title)
    except _Cancelled:
        return {}
    except Exception as exc:
        print(f"Prowlarr: search for '{artist} - {album_title}' failed: {exc}")
        return {}
    if not releases:
        print(f"Prowlarr: no Usenet release of '{artist} - {album_title}'")
        return {}

    limit = None if alone else PROWLARR_MAX_ATTEMPTS
    attempts = 0
    failed_names: set[str] = set()
    refusing: set = set()
    remaining = list(releases)
    try:
        while remaining and (limit is None or attempts < limit):
            release = next((r for r in remaining if core_string(r["title"]) not in failed_names), remaining[0])
            remaining.remove(release)
            if release.get("indexerId") in refusing:
                continue
            attempt = f" (attempt {attempts + 1} of {limit})" if limit else f" (attempt {attempts + 1})"
            try:
                folder = _download_release(release, report, attempt)
            except _GrabRefused as exc:
                refusing.add(release.get("indexerId"))
                print(f"Prowlarr: {release['title']}: {exc}; skipping that indexer for this album")
                continue
            except _AttemptFailed as exc:
                attempts += 1
                failed_names.add(core_string(release["title"]))
                print(f"Prowlarr: {release['title']} failed: {exc}")
                continue
            attempts += 1
            report(f"Usenet: matching {release['title']} to the tracklist")
            results = _results(folder, release, artist, titles)
            if results:
                return results
            failed_names.add(core_string(release["title"]))
    except _Cancelled:
        print(f"Prowlarr: '{artist} - {album_title}' cancelled; anything in SABnzbd is left to finish")
        return {}

    print(f"Prowlarr: no release of '{artist} - {album_title}' worked after {attempts} attempt(s)")
    return {}


# ---------------------------------------------------------------------------
# One track out of SABnzbd's folder
# ---------------------------------------------------------------------------

def _release_path(source_url: str) -> Path:
    """The file a prowlarr:// handle names, refused unless it is an audio file
    inside SABnzbd's completed folder."""
    root = _downloads_root()
    if root is None:
        raise Exception("SABnzbd's completed folder is not set in Settings")
    relative = Path(unquote((source_url or "")[len(_SCHEME):]))
    path = root / relative
    if relative.is_absolute() or path.suffix.lower() not in AUDIO_EXTENSIONS or not _safely_inside(root, path):
        raise Exception(f"{source_url} is not a track in SABnzbd's completed folder")
    if not path.is_file():
        raise Exception(f"{path.name} is no longer in SABnzbd's folder")
    return path


def download(source_url: str, output_path: Path, artist: str = "", title: str = "") -> None:
    """Move the track from SABnzbd's folder into this job's staging folder.

    A rename where both are on one filesystem. Across filesystems (separate
    Docker mounts count), a copy checked by size and SHA-256, and only then is
    SABnzbd's copy removed; if the check fails it stays where it was.
    """
    source = _release_path(source_url)
    output_path = Path(output_path)
    try:
        os.replace(source, output_path)
        print(f"Prowlarr: moved {source.name} into staging")
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            print(f"Prowlarr: rename refused ({exc}), copying and checking instead")

    shutil.copy2(source, output_path)
    verified, reason = verify_copy(source, output_path)
    if not verified:
        output_path.unlink(missing_ok=True)
        raise Exception(f"copy of {source.name} failed its check ({reason}); left in SABnzbd's folder")
    try:
        source.unlink()
        print(f"Prowlarr: moved {source.name} into staging (copied, checked, original removed)")
    except OSError as exc:
        print(f"Prowlarr: copied {source.name} into staging but could not remove SABnzbd's copy: {exc}")


def _download_ext(source_url: str) -> str:
    return Path(unquote(source_url or "")).suffix.lower() or ".flac"


def _search(_query: str, _limit: int = 10) -> list[dict]:
    return []  # albums only; never part of the track search


def _health() -> tuple[bool, str]:
    """Off is simply out of play. On, both services must answer."""
    if not (prowlarr_configured() and sabnzbd.sabnzbd_configured()):
        return True, ""
    try:
        prowlarr_version()
    except Exception as exc:
        return False, f"Prowlarr unreachable ({exc})"
    try:
        sabnzbd.list_jobs()
    except Exception as exc:
        return False, f"SABnzbd unreachable ({exc})"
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
    id="prowlarr",
    label="Prowlarr",
    badge="NZB",
    colour="#e66000",
    pipeline="direct",
    search=_search,
    health=_health,
    owns_url=scheme("prowlarr"),
    expected_hosts="a prowlarr:// handle",
    estimate_tier=_estimate_tier,
    max_per_search=0,
    default_enabled=False,
    quick=False,
    download=download,
    download_ext_of=_download_ext,
    fetch_album=fetch_album,
    albums_only=True,
)
