"""
MusicGrabber - Download checks

Is this file any good, and is it the right recording? Integrity, mid-track
silence, length against MusicBrainz and the chosen result, manual-pick
completeness, unwanted versions (live, remix, karaoke), whether a watched
playlist's track is the one it asked for, and the blacklist entry written when
a result fails one of them.
"""

import html
import re
import subprocess
import unicodedata
from pathlib import Path
from typing import Optional

from core.constants import (
    AUDIO_EXTENSIONS, MAX_AUDIO_START_OFFSET_SECS, MB_DURATION_TOLERANCE,
    PLAYLIST_DURATION_TOLERANCE_RATIO, PLAYLIST_DURATION_TOLERANCE_SECS,
    SELECTED_RESULT_DURATION_TOLERANCE, SELECTED_RESULT_MIN_SHORTFALL_SECS,
    SILENCE_DETECT_DURATION, SILENCE_DETECT_NOISE, SILENCE_DETECT_MIN_START,
    SILENCE_DETECT_MAX_END_FRAC,
)
from core.db import db_conn
from core.settings import get_setting, get_setting_bool
from core.utils import duplicate_album_key, move_to_trash
from downloads.audio import probe_audio_quality
from metadata.versions import (
    acoustid_names_another_song, verify_recording, parse_reject_keywords, title_has_version_annotation,
)
from toolkit.audio_length import verify_length
from toolkit.ffprobe import ProbeError, ffprobe_json
from toolkit.matching import words_only


_AUDIO_RECHECK_MAX_ATTEMPTS = 2


def _find_downloaded_audio_or_raise(artist_dir: Path, sanitized_title: str) -> Path:
    """Find downloaded audio file by expected base name, or raise with useful context."""
    for ext in AUDIO_EXTENSIONS:
        candidate = artist_dir / f"{sanitized_title}{ext}"
        if candidate.exists():
            return candidate

    seen_files = []
    try:
        seen_files = [p.name for p in artist_dir.iterdir() if p.is_file()][:8]
    except OSError:
        pass
    raise Exception(
        f"Download completed but expected '{sanitized_title}' audio file not found in {artist_dir}. "
        f"Found files: {', '.join(seen_files) if seen_files else 'none'}"
    )


def _validate_audio_integrity(file_path: Path, mb_title: str | None = None) -> tuple[bool, str, float]:
    """Validate that a downloaded audio file is decodable and non-empty.

    Uses ffprobe to ensure at least one audio stream exists and the start offset
    is not suspiciously large (preview segment indicator), then decodes it to the
    end: nothing decoding, nothing audible, or less than the header promises,
    fails it, and a header that undersells the audio is rewritten to match
    (verify_length). *mb_title* is the track's title on its MusicBrainz release,
    when the job knows it; a title that lists a deliberate silence excuses the
    mid-track silence check, one that is nothing but "[silence]" lets a file
    with no sound in it through as well, and neither excuses anything else.

    Returns (ok, reason, actual_duration_secs). Duration is 0.0 on failure.
    """
    if not file_path.exists():
        return False, "File not found after download", 0.0
    try:
        if file_path.stat().st_size <= 0:
            return False, "Downloaded file is empty", 0.0
    except OSError as e:
        return False, f"Unable to stat file: {e}", 0.0

    try:
        info = ffprobe_json(
            file_path, "format=size,start_time:stream=codec_type,codec_name", audio_only=False, timeout=15,
        )
    except ProbeError as e:
        return False, str(e), 0.0

    streams = info.get("streams") or []
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not audio_streams:
        return False, "No audio stream found", 0.0

    fmt = info.get("format") or {}
    # The header's length is a claim, and ffprobe takes it on trust: a FLAC
    # encoded to a pipe claims no length at all, one cut off halfway claims the
    # whole song. What decodes is the length every later check is held to.
    whole, length_reason, duration = verify_length(file_path, silent_ok=_silence_is_the_track(mb_title))
    if not whole:
        return False, length_reason, 0.0

    # A start_time well above zero means this is a preview segment, not a full track.
    # Normal encoder delay is a few milliseconds; anything above the threshold is a red flag.
    start_raw = fmt.get("start_time")
    if start_raw not in (None, "", "N/A"):
        try:
            start_time = float(start_raw)
            if start_time > MAX_AUDIO_START_OFFSET_SECS:
                return False, f"Audio start offset is {start_time:.1f}s - likely a preview segment, not a full track", 0.0
        except (TypeError, ValueError):
            pass  # Unparseable start_time: give it the benefit of the doubt

    # Check for mid-track silence: the Content ID fraud special.
    # Someone uploads a track the right length, pads a chunk of it with silence in the
    # middle, and monetises the confused views. We only scan the first 60% of the track
    # so legitimate hidden/secret tracks on album closers don't get caught.
    if _silence_on_the_tracklist(mb_title):
        print(f"Silence check stood down for {file_path.name}: MusicBrainz lists '{mb_title}'")
    else:
        silence_reason = _check_mid_track_silence(file_path, duration)
        if silence_reason:
            return False, silence_reason, duration

    return True, "", duration


def verify_downloaded_audio(file_path: Path) -> tuple[bool, str]:
    """Is this real audio, or a very confident 404 page? (ok, detail) for a person.

    The same integrity verdict an ordinary download gets, packaged for the
    Settings diagnostics, which hand it to a source rather than letting the
    source reach back into this module for it.
    """
    ok, reason, duration = _validate_audio_integrity(file_path)
    if not ok:
        return False, reason
    quality_label, _bitrate = probe_audio_quality(file_path)
    return True, f"{quality_label or 'audio'}, {int(duration // 60)}m {int(duration % 60):02d}s"


def _silence_on_the_tracklist(mb_title: str | None) -> bool:
    """Does MusicBrainz say this track goes quiet on purpose?

    MusicBrainz writes a stretch of deliberate nothing as "[silence]", alone or
    between a song and the hidden track after it (Coal Chamber's "Pig /
    [silence] / [unknown]"). Only a MusicBrainz title gets a say: a title from
    an upload or a filename is exactly where a fraud upload would put it.
    """
    return "[silence]" in (mb_title or "").casefold()


def _silence_is_the_track(mb_title: str | None) -> bool:
    """Does MusicBrainz say this track is nothing but silence?

    Then its title is "[silence]" and nothing else, as on the 91 one-second
    tracks between "Gave Up" and "Physical" on Nine Inch Nails' Broken. A title
    that merely includes it ("Pig / [silence] / [unknown]") still has a song in
    it somewhere, so a file with no sound at all is still refused.
    """
    return (mb_title or "").strip().casefold() == "[silence]"


def _check_mid_track_silence(file_path: Path, duration: float) -> str | None:
    """Return an error string if suspicious mid-track silence is detected, else None.

    Scans only the first SILENCE_DETECT_MAX_END_FRAC of the track so hidden/secret
    tracks (a proud 90s CD tradition) don't get wrongly rejected.
    """
    if duration < SILENCE_DETECT_MIN_START * 2:
        return None  # Track too short to have a meaningful mid-section to check

    scan_end = duration * SILENCE_DETECT_MAX_END_FRAC
    try:
        result = subprocess.run(
            [
                "ffmpeg", "-y",
                "-i", str(file_path),
                "-t", str(scan_end),
                "-af", f"silencedetect=noise={SILENCE_DETECT_NOISE}dB:d={SILENCE_DETECT_DURATION}",
                "-f", "null", "-",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        stderr = result.stderr or ""
        # silencedetect writes to stderr: "silence_start: 47.3" / "silence_end: 82.1"
        for line in stderr.splitlines():
            if "silence_start:" not in line:
                continue
            try:
                silence_start = float(line.split("silence_start:")[-1].strip())
            except (ValueError, IndexError):
                continue
            if silence_start >= SILENCE_DETECT_MIN_START:
                return (
                    f"Suspicious silence detected at {silence_start:.1f}s "
                    f"(>{SILENCE_DETECT_DURATION:.0f}s of silence in the first "
                    f"{SILENCE_DETECT_MAX_END_FRAC*100:.0f}% of the track), "
                    f"possible Content ID fraud upload"
                )
    except Exception as e:
        # If ffmpeg fails for any reason, don't block the download, just warn
        print(f"Silence detection skipped for {file_path.name}: {e}")
    return None


def _check_duration_against_mb(actual_secs: float, mb_metadata: Optional[dict], artist: str, title: str,
                               job_id: str | None = None) -> tuple[bool, str]:
    """Compare the downloaded file's duration against the MusicBrainz expected duration.

    Returns (ok, reason). ok=True means the duration is within MB_DURATION_TOLERANCE
    of the expected value, or MB didn't return a duration (in which case we can't check).
    This is a no-op when MusicBrainz is disabled, since lookup_metadata returns None.

    Manual downloads (those with a search_token, i.e. the user deliberately picked this
    specific result) bypass the check; they made their choice, we respect it.
    """
    if not mb_metadata:
        return True, ""
    expected = mb_metadata.get("expected_duration_secs")
    if not expected or expected <= 0:
        return True, ""
    low = expected * (1 - MB_DURATION_TOLERANCE)
    high = expected * (1 + MB_DURATION_TOLERANCE)
    if low <= actual_secs <= high:
        return True, ""
    # User manually selected this track from search results; trust their judgement.
    if _picked_by_hand(job_id):
        print(f"Duration mismatch for {artist} - {title} ({actual_secs:.0f}s vs {expected:.0f}s expected)"
              f"; manual download, keeping anyway")
        return True, ""
    return (
        False,
        f"Duration mismatch for {artist} - {title}: got {actual_secs:.0f}s, "
        f"MusicBrainz expects {expected:.0f}s "
        f"(tolerance ±{MB_DURATION_TOLERANCE*100:.0f}%, allowed {low:.0f}s-{high:.0f}s)"
    )


def _picked_by_hand(job_id: str | None) -> bool:
    """Whether the user chose this exact result from search (it has a search_token)."""
    if not job_id:
        return False
    with db_conn() as conn:
        row = conn.execute("SELECT search_token FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return bool(row and row[0])


def job_playlist_duration(job_id: str | None) -> float | None:
    """The exact length the playlist gave for this job's track, or None.

    Guarded, because an older or hand-built jobs table may not have the column,
    and not knowing a length is no reason to fail a download.
    """
    if not job_id:
        return None
    try:
        with db_conn() as conn:
            row = conn.execute(
                "SELECT playlist_duration_secs FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
    except Exception:
        return None
    value = row[0] if row else None
    return float(value) if isinstance(value, (int, float)) and value > 0 else None


def _check_duration_against_playlist(actual_secs: float, expected_secs: float | None,
                                     artist: str, title: str,
                                     job_id: str | None = None) -> tuple[bool, str]:
    """Compare the downloaded file's length with the one its playlist states.

    Far tighter than the MusicBrainz check, because this is not a guess: the
    playlist says exactly how long the saved version runs, and a live take or a
    different edit that MusicBrainz's ±10% waves through is what this catches.
    A few seconds either way still passes, for fades, trimmed silence and
    encoder padding. A result the user picked by hand is kept regardless.
    """
    if not expected_secs or expected_secs <= 0:
        return True, ""
    allowed = max(PLAYLIST_DURATION_TOLERANCE_SECS, expected_secs * PLAYLIST_DURATION_TOLERANCE_RATIO)
    low, high = expected_secs - allowed, expected_secs + allowed
    if low <= actual_secs <= high:
        return True, ""
    if _picked_by_hand(job_id):
        print(f"Duration mismatch for {artist} - {title} ({actual_secs:.0f}s vs the playlist's "
              f"{expected_secs:.0f}s); manual download, keeping anyway")
        return True, ""
    return (
        False,
        f"Duration mismatch for {artist} - {title}: got {actual_secs:.0f}s, "
        f"the playlist says {expected_secs:.0f}s "
        f"(tolerance ±{allowed:.0f}s, allowed {low:.0f}s-{high:.0f}s)"
    )


def _check_duration_against_selected_result(
    actual_secs: float,
    selected_secs: float | None,
) -> tuple[bool, str]:
    """Reject bytes substantially shorter than the result the user clicked.

    This deliberately checks only a shortfall. A live version, extended mix or
    edit can disagree wildly with MusicBrainz and is still the user's chosen
    result; its downloaded bytes should nevertheless be close to the duration
    that result advertised. CDN previews typically arrive as a perfectly valid
    30-second audio file, so codec/container integrity checks cannot spot them.
    """
    try:
        actual = float(actual_secs)
        selected = float(selected_secs or 0)
    except (TypeError, ValueError):
        return True, ""
    if actual <= 0 or selected <= 0:
        return True, ""

    allowed_shortfall = max(
        SELECTED_RESULT_MIN_SHORTFALL_SECS,
        selected * SELECTED_RESULT_DURATION_TOLERANCE,
    )
    shortfall = selected - actual
    if shortfall <= allowed_shortfall:
        return True, ""
    return (
        False,
        f"Manual download appears incomplete: got {actual:.0f}s, but the selected "
        f"search result advertised {selected:.0f}s (short by {shortfall:.0f}s). "
        "The source may have returned a preview/sample or a truncated file."
    )


def _check_manual_download_completeness(
    actual_secs: float,
    job_id: str | None,
) -> tuple[bool, str]:
    """Apply the selected-result duration gate only to authenticated manual picks."""
    if not job_id:
        return True, ""
    try:
        with db_conn() as conn:
            row = conn.execute(
                """SELECT search_token, selected_duration_secs, download_type
                   FROM jobs WHERE id = ?""",
                (job_id,),
            ).fetchone()
        if not row or not row[0] or row[2] != "single":
            return True, ""
        return _check_duration_against_selected_result(actual_secs, row[1])
    except Exception:
        # Old/test schemas may not have the new column. Absence of evidence is
        # not evidence of a sample, so retain the existing integrity checks.
        return True, ""


def _note_blacklist_entry(
    *,
    source: str,
    reason: str,
    note: str,
    job_id: str | None = None,
    video_id: str | None = None,
    uploader: str | None = None,
) -> None:
    """Write/update a blacklist entry for known-bad files/sources."""
    src = (source or "").strip().lower() or "youtube"
    vid = (video_id or "").strip() or None
    upl = (uploader or "").strip() or None
    if vid:
        match_sql, match_args = "video_id = ? AND source = ?", (vid, src)
    elif upl:
        match_sql = "lower(uploader) = ? AND source = ? AND (video_id IS NULL OR video_id = '')"
        match_args = (upl.lower(), src)
    else:
        return
    try:
        with db_conn() as conn:
            existing = conn.execute(f"SELECT id FROM blacklist WHERE {match_sql}", match_args).fetchone()
            if existing:
                conn.execute(
                    "UPDATE blacklist SET reason = ?, note = ?, job_id = COALESCE(?, job_id) WHERE id = ?",
                    (reason, note, job_id, existing[0]),
                )
            else:
                conn.execute(
                    "INSERT INTO blacklist (video_id, uploader, source, reason, note, job_id) VALUES (?, ?, ?, ?, ?, ?)",
                    (vid, upl, src, reason, note, job_id),
                )
            conn.commit()
        try:
            from search.engine import clear_automated_search_cache
            clear_automated_search_cache()
        except Exception:
            pass
    except Exception as e:
        print(f"Blacklist write skipped: {e}")


def _unwanted_keyword_verdict(
    mb_metadata: dict,
    requested_title: str,
    user_id: str | None,
) -> str | None:
    """Return the user keyword this recording trips, or None.

    The user's own keyword list from Settings, matched only inside a version
    annotation on the AcoustID-identified title. If they asked for the acoustic
    version by name, they get the acoustic version; refusing to deliver what
    somebody explicitly typed would be a special kind of rude.
    """
    keywords = parse_reject_keywords(get_setting("reject_version_keywords", "", user_id=user_id))
    if not keywords:
        return None

    # Whole words only, same as the annotation matcher. A plain substring test
    # meant asking for "Demolition Man" quietly switched off "demo", which is
    # precisely the song the feature promises to protect from it.
    wanted = (requested_title or "").lower()
    keywords = [
        kw for kw in keywords
        if not re.search(rf'(?<!\w){re.escape(kw)}(?!\w)', wanted)
    ]
    if not keywords:
        return None

    identified_title = (mb_metadata.get("title") or "")
    return title_has_version_annotation(identified_title, keywords)


def _reject_if_unwanted_version(
    job_id: str,
    audio_file,
    mb_metadata: dict | None,
    *,
    artist: str,
    title: str,
    video_id: str | None,
    source: str,
    user_id: str | None,
    bin_as: Path | None = None,
    selected_album: str = "",
    acoustid_contrary: list | None = None,
) -> str | None:
    """Layer 3 single-flow backstop for unwanted versions.

    Returns a short reason when the file was rejected (the caller must then fail
    the job and stop), or None to carry on. Conservative by design: it only ever
    acts on a confident AcoustID fingerprint identification of a recording the
    user did not ask for. Anything uncertain keeps the file; the asymmetry is
    the whole safety of the feature. See docs/isrc-anchored-album-download.md,
    Part 1.5, Layer 3.

    Two opt-in flavours share that gate: the original live-version check, and
    the user's own keyword list (GitLab #96). A third, stricter matching, works
    from the other side of it: *acoustid_contrary*, the recordings of a sure
    fingerprint that matched nothing asked for (see `lookup_metadata`).

    *bin_as* is where a rejected file would have lived, for a file still in
    staging: it is binned there, so Restore returns it to its library path.
    """
    stranger = None
    if (
        acoustid_contrary
        and get_setting_bool("reject_wrong_songs", False, user_id=user_id)
        # Chosen from search by hand: the user looked at it and said "that one".
        and not _picked_by_hand(job_id)
    ):
        stranger = acoustid_names_another_song(artist, title, acoustid_contrary)
    if stranger:
        identified = (stranger.get("title") or "").strip() or "unknown"
        credit = ", ".join(name for name in stranger.get("artists") or [] if name) or "unknown"
        note = (
            f"AcoustID identified this as '{identified}' by {credit} "
            f"(fingerprint {stranger.get('fp_score', 0):.2f}); we wanted '{title}' by {artist}"
        )
        if video_id:
            _note_blacklist_entry(
                source=source, reason="wrong_recording", note=note, job_id=job_id, video_id=video_id,
            )
        move_to_trash(audio_file, user_id=user_id, as_path=bin_as)
        print(f"Rejected {source} download for {artist} - {title}: {note}; file binned")
        return f"Rejected as a different song: AcoustID says '{identified}' by {credit}"

    # Only act when AcoustID actually fingerprinted the file. Text-search or
    # Deezer metadata is not a reliable identification, so we do not gamble.
    if not (mb_metadata and mb_metadata.get("metadata_source") == "acoustid_fingerprint"):
        return None

    verdict = None
    selected_album_key = duplicate_album_key(selected_album)
    picked_album = selected_album_key and selected_album_key == duplicate_album_key(mb_metadata.get("album") or "")
    if not picked_album and get_setting_bool("reject_live_versions", False, user_id=user_id):
        # Single-flow: no expected recording MBID, so verify_recording only ever
        # returns 'reject_live' or 'ok'/'uncertain'. 'uncertain' means keep.
        recording_verdict = verify_recording(
            mb_metadata,
            expected_recording_mbid=None,
            query=f"{artist} - {title}".strip(" -"),
        )
        if recording_verdict in ("reject_live", "reject_wrong"):
            verdict = recording_verdict

    keyword = None
    if verdict is None:
        keyword = _unwanted_keyword_verdict(mb_metadata, title, user_id=user_id)
        if keyword:
            verdict = "reject_keyword"

    if verdict is None:
        return None

    reason = {
        "reject_live": "live_version",
        "reject_wrong": "wrong_recording",
        "reject_keyword": "unwanted_version",
    }[verdict]
    identified = (mb_metadata.get("title") or "").strip() or "unknown"
    if keyword:
        note = (
            f"AcoustID identified this as '{identified}', which matches your "
            f"reject keyword '{keyword}'; we wanted '{title}'"
        )
    else:
        note = f"AcoustID identified this as '{identified}' ({verdict}); we wanted '{title}'"
    # Blacklist only when we have a precise per-result id (web sources), so a retry
    # skips this exact result. slskd has no stable per-file id, and blacklisting the
    # peer would punish their whole catalogue for one mislabelled track, so there we
    # just bin and fail; a retry may re-grab it, which is the lesser evil.
    if video_id:
        _note_blacklist_entry(
            source=source,
            reason=reason,
            note=note,
            job_id=job_id,
            video_id=video_id,
        )
    move_to_trash(audio_file, user_id=user_id, as_path=bin_as)
    print(
        f"Rejected {source} download for {artist} - {title}: {verdict} "
        f"(AcoustID said '{identified}'); file binned and blacklisted"
    )
    return (
        f"Rejected unwanted version, keyword '{keyword}' (AcoustID)"
        if keyword
        else "Rejected live version (AcoustID)"
    )


def _normalise_watched_match_text(text: str) -> str:
    """Normalise artist/title text for strict watched-track match checks."""
    # Decoded first: rows stored before importers were decoded still say "I&#39;m".
    raw = html.unescape(text or "")
    # Strip mixtape/album prefixes like "STONEHENGE - GEEKED UP" → "GEEKED UP".
    # Some streaming services namespace track titles under a project name in ALL CAPS.
    # Only strip when: prefix is 3+ chars, contains NO lowercase letters, and is
    # followed by a space-dash-space before a letter/digit (i.e. a real title follows).
    if re.match(r"^[A-Z0-9][A-Z0-9 ]{2,} - [A-Za-z0-9]", raw):
        raw = re.sub(r"^[A-Z0-9][A-Z0-9 ]{2,} - ", "", raw)
    t = raw.lower()
    t = t.replace("\u2019", "’").replace("\u2018", "’").replace("`", "’")
    # Normalise fullwidth punctuation that YouTube loves to use instead of ASCII
    # (e.g. ｜ U+FF5C for pipes, － U+FF0D for dashes). The regex comparisons below
    # all use ASCII forms, so map them before anything else.
    t = t.replace("\uff5c", "|").replace("\uff0d", "-").replace("\u00d7", "x")
    # Map decorated Latin letters to their ASCII base so e.g. "JAŸ-Z" matches "Jay-Z".
    # NFKD decomposes precomposed chars (Ÿ → Y + combining diaeresis), then we drop
    # the combining marks, leaving bare ASCII equivalents.
    # Chars that NFKD won't decompose (distinct letters in their scripts) need an
    # explicit mapping first; otherwise "BYØRN" stays "byørn" after NFKD.
    t = (t.replace("ø", "o").replace("ł", "l").replace("ð", "d")
          .replace("þ", "th").replace("æ", "ae").replace("œ", "oe")
          .replace("ß", "ss").replace("ŋ", "n"))
    t = unicodedata.normalize("NFKD", t)
    t = "".join(c for c in t if not unicodedata.combining(c))
    # Strip Spotify-style dash suffixes before bracket stripping, e.g.
    # "Better Now - Acoustic", "Fly - Acoustic", "Forever Young - From NBC’s Parenthood"
    # These are version/context qualifiers Spotify encodes as ‘ - Suffix’ but YouTube
    # puts in brackets or omits entirely. Strip them so both sides normalise to the
    # bare title. Live/session variants are deliberately not stripped here because
    # watched playlists should treat them as different recordings. Guard: only strip
    # if the suffix contains a known qualifier word or looks like a "From <Show>"
    # clause; bare words like artist names must not be eaten.
    t = re.sub(
        r"\s+-\s+(?:acoustic|demo|instrumental|a\s+cappella|unplugged|remix|"
        r"radio edit|extended|extended mix|original mix|club mix|vip mix|vip|"
        r"acoustic version|from\s+.+|anniversary edition|deluxe edition|special edition)\s*$",
        "",
        t,
    )
    # Strip × / x -separated translation/annotation suffixes that YouTube appends to
    # official titles in non-English markets: "Manly Man × TRADUÇÃO", "Song x Translation"
    t = re.sub(r"\s+x\s+(?:tradu[cç][aã]o|translation|traduzione|traduccion|traducao|letras?)\b.*$", "", t)
    # Strip pipe-separated promo suffixes, but keep live/session markers so watched
    # playlist mismatch detection can reject performance variants.
    t = re.sub(
        r"\s*\|\s*(?:(?:official\s+)?(?:music\s+)?(?:audio|video)|"
        r"lyric(?:\s+video|s)?|visuali[sz]er|a\s+colors?\s+show|colors?\s+show)\s*$",
        "",
        t,
    )
    # Strip bracketed clauses: (feat. X), [feat. X], (Acoustic), (From NBC’s Parenthood), etc.
    # Before the colon rule, or "(from GTAVI: The Album)" loses its closing
    # bracket to it and "from gtavi" is left stuck on the title.
    t = re.sub(r"\s*[\(\[].*?[\)\]]", "", t)
    # Strip colon-introduced subtitles: "This Land: Theme from Borderlands 4" -> "This Land".
    # Spotify stores these as "(Theme from Borderlands 4)" which is stripped above, so we
    # need to strip the colon form too before both sides can match. Guard: only strip when
    # there’s at least one word before the colon (avoid nuking "A: Track" artist prefixes).
    t = re.sub(r"(?<=\w)\s*:\s+\S.*$", "", t)
    # Strip inline feat./ft./featuring clauses not in brackets, e.g. "Track feat. Artist"
    t = re.sub(r"\s+(?:feat|ft|featuring)\.?\s+.*$", "", t)
    # Strip trailing junk keywords and everything after them
    t = re.sub(
        r"\b(remaster(?:ed)?|radio edit|album version|single version|single edit|explicit|clean|"
        r"official|(?:music\s+)?(?:video|audio)|lyric(?:\s+video|s)?|visuali[sz]er|"
        r"a\s+colors?\s+show|colors?\s+show)\b.*$",
        "",
        t,
    )
    # Close up dotted initialisms before the punctuation squash turns them into
    # loose letters: "Fontaines D.C." must meet "Fontaines DC" as "dc", not as
    # "d c", or a perfectly good download is binned as a mismatch and the track
    # goes round the acquisition loop forever (R.E.M., B.o.B and friends too).
    t = re.sub(
        r"\b[^\W\d_](?:\.[^\W\d_])+\b\.?", lambda m: m.group(0).replace(".", ""), t
    )
    t = words_only(t)
    return re.sub(r"\s+", " ", t).strip()


_REMIX_INDICATOR_WORDS = frozenset({
    "remix", "mix", "edit", "version", "bootleg", "rework", "flip", "refix", "vip",
})

_ARTIST_NOISE_WORDS = frozenset({"feat", "ft", "featuring", "with", "vs", "x", "and", "the"})


def _artist_words(artist_norm: str) -> set:
    """Split a normalised artist string into a set of significant words.

    Single-character words are kept because some artist names are nothing but
    single chars after normalisation (e.g. B.o.B → 'b o b'). The noise word
    set handles the actual junk (feat, vs, x, the, etc.).
    """
    words = {w for w in artist_norm.split() if w not in _ARTIST_NOISE_WORDS}
    # If filtering noise words wiped everything, fall back to the raw split
    # so we always have something to compare against.
    return words or set(artist_norm.split())


def _has_remix_suffix(extra: str) -> bool:
    """Return True if the extra words on a longer title end in a remix indicator."""
    words = extra.strip().split()
    return bool(words) and words[-1] in _REMIX_INDICATOR_WORDS


def _watched_track_matches_expected(expected_artist: str, expected_title: str, actual_artist: str, actual_title: str) -> bool:
    """Return True when downloaded metadata matches watched-track expectation.

    Handles several real-world drift patterns:
    - Remaster/version suffix drift (e.g. 'The Chain 2004 Remaster' vs 'The Chain')
    - Remix suffix drift: Spotify stores 'Track - Remixer Remix' as the title (dash
      becomes a space after normalisation), while YouTube brackets get stripped, leaving
      just 'Track'. We accept the expected title as a prefix of got_title when the extra
      words end in a remix indicator AND the remix direction is from expected (Spotify).
    - Artist field remix additions: Spotify appends the remixer to the artist list
      ('KH, Four Tet, MPH'), YouTube only tags primary artists ('KH, Four Tet').
    - Collaborator separator differences: comma vs feat. vs x vs & all normalise.
    - Artist order swaps: handled by set-based word comparison.
    """
    exp_artist = _normalise_watched_match_text(expected_artist)
    exp_title = _normalise_watched_match_text(expected_title)
    got_artist = _normalise_watched_match_text(actual_artist)
    got_title = _normalise_watched_match_text(actual_title)

    def _strip_version_suffix(t: str) -> str:
        t = re.sub(r"\b\d{4}\s*remaster(?:ed)?\b", "", t)
        t = re.sub(r"\bremaster(?:ed)?\s*\d{4}\b", "", t)
        t = re.sub(r"\b(remaster(?:ed)?|radio edit|single edit|single version|album version)\b$", "", t)
        t = re.sub(r"\s+", " ", t).strip()
        parts = t.split()
        if len(parts) > 1 and re.fullmatch(r"\d{4}", parts[-1]):
            t = " ".join(parts[:-1]).strip()
        return t

    if not exp_title or not got_title:
        return False

    # Detect swapped artist/title fields; yt-dlp occasionally reads the video title
    # as the artist and the channel/uploader as the title. If the got fields match the
    # expected fields in the opposite order, accept it rather than failing the whole track.
    if got_artist == exp_title and got_title == exp_artist:
        return True

    et, gt = _strip_version_suffix(exp_title), _strip_version_suffix(got_title)
    title_ok = (et == gt)

    if not title_ok:
        # Remix-suffix prefix match: Spotify title has 'Track - Remixer Remix' which
        # after normalisation becomes 'track remixer remix'. YouTube strips the brackets
        # so the got_title is just 'track'. Accept when exp_title starts with got_title
        # and the extra exp_title words end in a remix indicator. We only allow this in
        # the expected->got direction (not got->expected) to avoid accepting a downloaded
        # remix as a match for a plain original.
        if et.startswith(gt) and et[len(gt):len(gt)+1] in (" ", ""):
            extra = et[len(gt):].strip()
            if extra and (
                _has_remix_suffix(extra)
                # Spotify writes "Title - VariantLabel" with a dash; other sources may
                # store the same thing as "Title (VariantLabel)" which the normaliser strips.
                # Accept when the extra is a single compound word (e.g. "TechnoBack",
                # "Hardstyle") since it can only be a variant label, not a whole extra track.
                or len(extra.split()) == 1
            ):
                title_ok = True

    if not title_ok:
        return False
    if not exp_artist:
        return True

    # Artist matching: Spotify often appends the remixer to the artist list and/or
    # uses different collaborator separators (comma vs feat. vs x vs &).
    # Strategy: treat the smaller set of significant artist words as a subset of the larger.
    # A remixer added to the Spotify artist field makes exp_artist a superset of got_artist,
    # which passes the subset check. Order differences are naturally handled by set ops.
    exp_words = _artist_words(exp_artist)
    got_words = _artist_words(got_artist)
    if not got_words:
        return False
    return got_words.issubset(exp_words) or exp_words.issubset(got_words)
