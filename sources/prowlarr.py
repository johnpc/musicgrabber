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
import re
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote

import httpx

from core.constants import (
    INCOMING_AUDIO_EXTENSIONS, PROWLARR_GRAB_APPEAR_SECONDS, PROWLARR_MAX_ATTEMPTS,
    PROWLARR_POLL_SECONDS, TIER_LOSSLESS, TIER_LOSSY_320, TIMEOUT_PROWLARR_DOWNLOAD, kbps_to_tier,
)
from core.settings import get_setting
from toolkit import cue, sabnzbd
from toolkit.files import verify_copy
from toolkit.matching import core_string
from toolkit.prowlarr import (
    grab, main_artist, prowlarr_configured, prowlarr_version, rank_releases, rank_singles, search_album,
    song_title, usenet_resting_until,
)
from toolkit.release_files import NotTheAlbum, album_tracks, audio_files, safely_inside, track_size
from sources.base import Source, declared_kbps, scheme

_SCHEME = "prowlarr://"
# A track from a single: its own file, like an album's, but checked against
# MusicBrainz's length after it lands, as any single is. quote() escapes ":",
# so this can never be the start of a path.
_SINGLE_SCHEME = _SCHEME + "single:"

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
    """A release did not give us the album. The message says what it turned
    out to be, worded to follow its name ("... failed in SABnzbd")."""


class _NotUnpacked(_AttemptFailed):
    """SABnzbd finished a release without unpacking it, because of how its
    category is set up. Every release would arrive the same way."""


# ---------------------------------------------------------------------------
# Where SABnzbd's files are, as MusicGrabber sees them
# ---------------------------------------------------------------------------

def _downloads_root() -> Path | None:
    raw = (get_setting("sabnzbd_downloads_path") or "").strip()
    return Path(raw) if raw else None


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
        if safely_inside(root, candidate) and candidate.is_dir():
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
        f"never turned up in SABnzbd within {PROWLARR_GRAB_APPEAR_SECONDS}s "
        "(a duplicate it was told to discard, or Prowlarr sent it to another client)"
    )


def _stage(job: sabnzbd.SabJob, title: str) -> str:
    if job.queue_paused and job.state in ("queued", "downloading"):
        return f"Usenet: SABnzbd's queue is paused, so {title} waits until it is resumed"
    if job.state == "downloading":
        return f"Usenet: downloading {title}, {job.percentage}%"
    if job.state == "queued":
        return f"Usenet: {title} is {job.detail.lower() or 'queued'} in SABnzbd"
    return f"Usenet: SABnzbd is checking and unpacking {title} ({job.detail.lower()})"


def _sab_reason(message: str) -> str:
    """SABnzbd's failure message without the link to its help page."""
    return re.split(r"\s+-\s+https?://", message or "")[0].strip() or "no reason given"


def _download_release(release: dict, job: sabnzbd.SabJob | None, report, attempt: str) -> sabnzbd.SabJob:
    """Grab one release, unless job is it already in SABnzbd, and wait for its
    files. Returns the finished job."""
    title = release["title"]
    label = release["described"]["label"]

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
            raise _AttemptFailed("vanished from SABnzbd (removed from its queue and history?)")
        if current.state == "completed":
            return current
        if current.state == "failed":
            raise _AttemptFailed(f"failed in SABnzbd ({_sab_reason(current.fail_message)})")
        if current.state == "held":
            # A password, a duplicate, a file it was told not to want: SABnzbd
            # is waiting for a human, and could wait for ever.
            raise _AttemptFailed(f"was held by SABnzbd ({current.detail}), and is left paused there")
        report(_stage(current, title) + attempt)
        if time.monotonic() > deadline:
            raise _AttemptFailed(
                f"was still downloading after {TIMEOUT_PROWLARR_DOWNLOAD // 60} minutes, "
                "and is left in SABnzbd to finish on its own"
            )
        job = current
        time.sleep(PROWLARR_POLL_SECONDS)


# ---------------------------------------------------------------------------
# From a finished folder to tracks
# ---------------------------------------------------------------------------

def _results(job: sabnzbd.SabJob, release: dict, artist: str, titles: list[str],
             lengths: list[int | None] | None, single: bool = False) -> dict[int, dict]:
    """{index: result} for the tracks this release holds.

    Raises _AttemptFailed, saying what the release turned out to be, when it
    is not the album: a fake, still packed, a format we do not import, one
    file per side, or too few of the tracks (at the right length, when the
    lengths are known). Nothing is taken from a release that fails.
    """
    folder = _local_folder(job.storage)
    if folder is None:
        raise _AttemptFailed(
            f"landed in {job.storage}, which MusicGrabber cannot see. "
            "Check SABnzbd's completed folder in Settings, Connections"
        )
    try:
        picks = album_tracks(folder, artist, titles, lengths)
    except NotTheAlbum as exc:
        if exc.kind != "packed":
            raise _AttemptFailed(str(exc))
        if not job.unpacked:
            raise _NotUnpacked("arrived packed, because SABnzbd's category for it is set not to unpack")
        raise _AttemptFailed("arrived packed, and SABnzbd could not unpack it")

    root = _downloads_root()
    described = release["described"]
    channel = f"{release.get('indexer', 'Usenet')} · {described['label']}"
    results = {}
    for index, (track, confidence) in picks.items():
        url = (_SINGLE_SCHEME if single else _SCHEME) + quote(str(track["path"].relative_to(root)))
        if "start" in track:
            # One of the tracks a cue sheet finds in an image, cut out when it downloads.
            url = cue.handle(url, track["start"], track["end"])
        file_id = "prowlarr_" + hashlib.md5(url.encode(), usedforsecurity=False).hexdigest()[:12]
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
            "size": track_size(track),
            "source_url": url,
        }
    print(
        f"Prowlarr: {release['title']} holds {len(results)} of {len(titles)} tracks "
        f"({described['label']})"
    )
    return results


def _resting_note() -> str:
    """": Prowlarr's Usenet indexers are all resting ..." when that is why a
    search found nothing, else ""."""
    try:
        until = usenet_resting_until()
    except Exception as exc:
        print(f"Prowlarr: could not ask about its indexers: {exc}")
        return ""
    if until is None:
        return ""
    minutes = max(1, round((until - datetime.now(timezone.utc)).total_seconds() / 60))
    wait = f"{minutes} minute{'' if minutes == 1 else 's'}" if minutes < 90 else f"{round(minutes / 60)} hours"
    return f": Prowlarr's Usenet indexers are all resting after errors, for about another {wait}"


def _dead_posts() -> set[str]:
    try:
        return sabnzbd.failed_links()
    except Exception as exc:
        print(f"Prowlarr: could not read SABnzbd's failed history: {exc}")
        return set()


def fetch_album(artist: str, album_title: str, titles: list[str], *,
                lengths: list[int | None] | None = None, alone: bool = False,
                various: bool = False, other_titles: tuple[str, ...] = (), progress=None,
                atmos: bool = False) -> dict[int, dict]:
    """Download the best release of this album and say which file is which track.

    Releases are tried best first (see toolkit.prowlarr.rank_releases). Each
    grab is an attempt, whether it fails to download or turns out not to be
    the album; after PROWLARR_MAX_ATTEMPTS of those the album goes to the other
    sources, unless there are none, in which case every release gets its turn.

    Some releases cost nothing, so are not attempts: one already sitting in
    SABnzbd is looked at again rather than grabbed, an indexer refusing a grab
    has its other releases skipped, and a post SABnzbd's history already shows
    as failed is skipped outright. A name that has failed goes to the back,
    though a repost under it still gets its turn, because reposts often live.

    A compilation (various) is searched for by its title alone: it is posted
    as "VA-Deep_And_Chilled_Euphoria_(Mixed_By_Red_Jerry)", and indexers find
    nothing for "Red Jerry Deep & Chilled Euphoria". An album with another
    name (other_titles) is searched for under each, and its releases tried as
    one list, so a second name never buys a second set of attempts. atmos
    fetches its Dolby Atmos release instead (see toolkit.prowlarr.describe_release).
    """
    if not (prowlarr_configured() and sabnzbd.sabnzbd_configured() and _downloads_root()):
        print("Prowlarr: needs Prowlarr, SABnzbd and SABnzbd's completed folder all set in Settings")
        return {}

    def report(text: str) -> None:
        if progress is not None and progress(text) is False:
            raise _Cancelled()

    try:
        wanted = f"{artist} - {album_title}" + (" (Dolby Atmos)" if atmos else "")
        report(f"Usenet: asking Prowlarr for {wanted}")
        found = search_album(artist, [album_title, *other_titles], various=various, atmos=atmos)
        if not found:
            note = _resting_note()
            if note:
                report(f"Usenet: nothing found{note}")
            print(f"Prowlarr: no Usenet release of '{artist} - {album_title}'{note}")
            return {}
        releases = rank_releases(found, artist, album_title, various=various, other_titles=other_titles, atmos=atmos)
    except _Cancelled:
        return {}
    except Exception as exc:
        print(f"Prowlarr: search for '{artist} - {album_title}' failed: {exc}")
        return {}
    if not releases:
        print(f"Prowlarr: no Usenet release of '{artist} - {album_title}'")
        return {}

    limit = None if alone else PROWLARR_MAX_ATTEMPTS
    return _try_releases(releases, artist, titles, lengths, limit, report, f"'{artist} - {album_title}'")


def _try_releases(releases: list[dict], artist: str, titles: list[str], lengths: list[int | None] | None,
                  limit: int | None, report, what: str, single: bool = False) -> dict[int, dict]:
    """Grab and wait for releases best first until one holds the tracks:
    {index: result}, or {} when none did. See fetch_album for what counts as
    an attempt and what is free."""
    attempts = 0
    dead = _dead_posts()
    failed_names: set[str] = set()
    refusing: set = set()
    remaining = list(releases)
    last_reason = ""
    try:
        while remaining and (limit is None or attempts < limit):
            release = next((r for r in remaining if core_string(r["title"]) not in failed_names), remaining[0])
            remaining.remove(release)
            title = release["title"]
            if release.get("indexerId") in refusing:
                continue
            if {release.get("infoUrl"), release.get("guid")} & dead:
                print(f"Prowlarr: skipping {title}: SABnzbd has already failed this exact post")
                continue
            attempt = f" (attempt {attempts + 1} of {limit})" if limit else f" (attempt {attempts + 1})"
            if last_reason:
                attempt += f"; the last one {last_reason}"
            job = _already_there(title)
            grabbed = job is None
            try:
                job = _download_release(release, job, report, attempt)
                report(f"Usenet: matching {title} to the tracklist")
                return _results(job, release, artist, titles, lengths, single=single)
            except _GrabRefused as exc:
                refusing.add(release.get("indexerId"))
                print(f"Prowlarr: {title}: {exc}; skipping that indexer for {what}")
            except _NotUnpacked as exc:
                print(
                    f"Prowlarr: {title} {exc}. Set that category's Processing to +Unpack (or +Delete) "
                    "in SABnzbd; until then every release would arrive the same way, so Usenet stops here"
                )
                report(f"Usenet: {title} {exc}, so Usenet stops here")
                return {}
            except _AttemptFailed as exc:
                attempts += grabbed
                failed_names.add(core_string(title))
                last_reason = str(exc)
                print(f"Prowlarr: {title} {exc}")
        if last_reason:
            report(f"Usenet: nothing worked; the last one {last_reason}")
    except _Cancelled:
        print(f"Prowlarr: {what} cancelled; anything in SABnzbd is left to finish")
        return {}

    print(f"Prowlarr: no release of {what} worked after {attempts} attempt(s)")
    return {}


def find_single(artist: str, title: str) -> list[dict]:
    """This track's singles, EPs and CD singles on Usenet, best first: one
    quick search, nothing grabbed. [] if there are none, or Prowlarr is not
    set up. Searched by the title as asked and by the song it is a version
    of, since "Waves (Robin Schulz Radio Edit)" is posted as "Waves"."""
    if not (prowlarr_configured() and sabnzbd.sabnzbd_configured() and _downloads_root()):
        return []
    wanted = " ".join(re.sub(r"[()\[\]{}!?/]", " ", title or "").split())
    try:
        found = search_album(main_artist(artist), list(dict.fromkeys([wanted, song_title(title)])))
        return rank_singles(found, artist, title)
    except Exception as exc:
        print(f"Prowlarr: single search for '{artist} - {title}' failed: {exc}")
        return []


def fetch_single(artist: str, title: str, releases: list[dict], *, progress=None) -> dict | None:
    """Download find_single's releases in turn until one holds this track, and
    return a result for its file, or None. Same rules as an album's: up to
    PROWLARR_MAX_ATTEMPTS grabs, dead posts skipped, nothing deleted from
    SABnzbd. The file is matched by its title, so a single's extended mix
    never stands in for the radio edit, nor the other way round."""
    def report(text: str) -> None:
        if progress is not None and progress(text) is False:
            raise _Cancelled()

    found = _try_releases(releases, artist, [title], None, PROWLARR_MAX_ATTEMPTS, report,
                          f"the single '{artist} - {title}'", single=True)
    return found.get(0)


# ---------------------------------------------------------------------------
# One track out of SABnzbd's folder
# ---------------------------------------------------------------------------

def _release_path(source_url: str) -> Path:
    """The file a prowlarr:// handle names, refused unless it is an audio file
    inside SABnzbd's completed folder."""
    root = _downloads_root()
    if root is None:
        raise Exception("SABnzbd's completed folder is not set in Settings")
    relative = Path(unquote(_without_scheme(cue.split_handle(source_url)[0])))
    path = root / relative
    if relative.is_absolute() or path.suffix.lower() not in INCOMING_AUDIO_EXTENSIONS or not safely_inside(root, path):
        raise Exception(f"{source_url} is not a track in SABnzbd's completed folder")
    if not path.is_file():
        raise Exception(f"{path.name} is no longer in SABnzbd's folder")
    return path


def download(source_url: str, output_path: Path, artist: str = "", title: str = "") -> None:
    """Move the track from SABnzbd's folder into this job's staging folder.

    A rename where both are on one filesystem. Across filesystems (separate
    Docker mounts count), a copy checked by size and SHA-256, and only then is
    SABnzbd's copy removed; if the check fails it stays where it was.

    A track a cue sheet found in an image is cut out of it instead, and the
    image is left in SABnzbd's folder, whole, for the rest of the album.
    """
    source = _release_path(source_url)
    output_path = Path(output_path)
    segment = cue.split_handle(source_url)[1]
    if segment:
        cue.cut(source, *segment, output_path)
        print(f"Prowlarr: cut track {cue.describe(segment)} out of {source.name} into staging (the image stays put)")
        return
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


def _without_scheme(source_url: str) -> str:
    for prefix in (_SINGLE_SCHEME, _SCHEME):
        if source_url.startswith(prefix):
            return source_url[len(prefix):]
    return source_url


def _whole_release(source_url: str) -> bool:
    """Every track but a single's is one rip of a whole album, matched as a set."""
    return not (source_url or "").startswith(_SINGLE_SCHEME)


def _download_ext(source_url: str) -> str:
    image, segment = cue.split_handle(source_url)
    if segment:
        return ".flac"  # cut out of its image as FLAC, whatever the image is
    return Path(unquote(image)).suffix.lower() or ".flac"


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
    colour="#be185d",
    pipeline="direct",
    search=_search,
    health=_health,
    owns_url=scheme("prowlarr"),
    expected_hosts="a prowlarr:// handle",
    estimate_tier=_estimate_tier,
    max_per_search=0,
    default_enabled=False,
    services=("prowlarr", "sabnzbd"),
    quick=False,
    download=download,
    download_ext_of=_download_ext,
    fetch_album=fetch_album,
    find_single=find_single,
    fetch_single=fetch_single,
    whole_release=_whole_release,
    albums_only=True,
)
