"""
MusicGrabber - Silence, made rather than found

MusicBrainz titles a track that is nothing but silence "[silence]" and gives
its length: Nine Inch Nails' Broken has 91 of them, a second apiece, between
"Gave Up" and "Physical". Searching for one finds somebody's "Silence", or
nothing, and the best copy a search could ever turn up is worse than the one
ffmpeg writes here: digital silence of exactly that length, lossless, and from
nobody's upload. So an album track MusicBrainz calls "[silence]" is made here,
then checked, tagged, named, converted and filed like any download.
"""

import subprocess

from core.constants import TIMEOUT_FFMPEG_CONVERT
from downloads.audio import probe_audio_quality
from downloads.checks import _silence_is_the_track, _validate_audio_integrity
from downloads.finish import (
    _complete_single_job, _destination, _fail_job, _finish_track, _load_track_job,
)
from downloads.jobs import _job_was_cancelled, _update_job
from downloads.staging import _clear_staging_dir, _make_staging_dir

# What a made track's job is filed under, in the queue, the ledger and the stats.
SOURCE = "silence"


def candidate(title: str, seconds) -> dict | None:
    """The candidate for an album track that is nothing but silence, else None.

    The title must be exactly "[silence]" and the length known: a title that
    merely includes it ("Pig / [silence] / [unknown]") has a song in it, which
    only a search will find. MusicBrainz lengths arrive in whole seconds, which
    is exact for Broken and within half a second for anything else.
    """
    if not _silence_is_the_track(title) or not seconds or int(seconds) <= 0:
        return None
    seconds = int(seconds)
    return {"source": SOURCE, "video_id": "", "source_url": f"silence:{seconds}",
            "title": title, "channel": "MusicGrabber", "duration": seconds}


def _seconds_of(source_url: str) -> int:
    try:
        seconds = int((source_url or "").removeprefix("silence:"))
    except ValueError:
        seconds = 0
    if seconds <= 0:
        raise ValueError(f"No length to make silence to ({source_url!r})")
    return seconds


def make_silence(job_id: str, source_url: str, artist: str, title: str,
                 convert_audio: bool = True, *,
                 playlist_name: str | None = None, use_playlists_dir: bool = False,
                 user_id: str | None = None, override_dir: str | None = None,
                 custom_subdir: str | None = None) -> None:
    """Write the track's silence, check it like a download, finish it like one.

    A failure leaves the job failed, the way a worker's does, for the
    acquisition cycle to read.
    """
    if _job_was_cancelled(job_id):
        return
    job = _load_track_job(
        job_id, user_id=user_id, convert_audio=convert_audio,
        playlist_name=playlist_name, use_playlists_dir=use_playlists_dir,
        custom_subdir=custom_subdir, override_dir=override_dir, skip_dupe_check=True,
    )
    title = job.album.get("track_title") or title
    staging = None
    try:
        seconds = _seconds_of(source_url)
        _update_job(job_id, status="downloading", title=title, artist=artist, uploader=artist,
                    progress_stage="Making silence")
        _folder, safe_title = _destination(job, artist, title, stem_fallback=job_id)
        staging = _make_staging_dir(job_id, user_id=user_id)
        path = staging / f"{safe_title}.flac"
        made = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
             "-i", "anullsrc=r=44100:cl=stereo", "-t", str(seconds),
             "-c:a", "flac", "-sample_fmt", "s16", str(path)],
            capture_output=True, text=True, timeout=TIMEOUT_FFMPEG_CONVERT,
        )
        if made.returncode:
            raise Exception(f"ffmpeg could not make {seconds}s of silence: "
                            f"{(made.stderr or '').strip()[:200] or 'no reason given'}")
        # The same check as any download; the job's MusicBrainz title is what lets it pass.
        ok, reason, duration = _validate_audio_integrity(path, mb_title=job.mb_title)
        if not ok:
            raise Exception(f"The silence MusicGrabber made failed its own check: {reason}")

        source_format_info = None
        if convert_audio:
            raw_quality, raw_bitrate = probe_audio_quality(path)
            source_format_info = (raw_quality.split()[0] if raw_quality else "FLAC", raw_bitrate)

        done = _finish_track(
            job, path,
            artist=artist, title=title, source=SOURCE,
            result_id=None, uploader=None, duration_secs=duration,
            stem_fallback=job_id, source_format_info=source_format_info,
            source_url=source_url, look_up=False,
        )
        if _complete_single_job(job, done, SOURCE):
            print(f"Silence: made {seconds}s of it for {done.artist} - {done.title}")
    except Exception as e:
        print(f"Silence for {artist} - {title} failed: {e}")
        _fail_job(job_id, str(e))
    finally:
        _clear_staging_dir(staging)
