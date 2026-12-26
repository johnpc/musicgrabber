"""The shared finishing stages every download worker now hands its file to.

Each of these used to be true for some workers and not others, which is the
whole reason there is now one copy of them.
"""

from pathlib import Path

import pytest

from package_view import downloads
from downloads.finish import FinishedTrack, TrackJob, UnwantedVersion, WrongRecording


@pytest.fixture
def stages(monkeypatch, tmp_path):
    """Stub every external step of _finish_track and record what it was asked."""
    calls = {"updates": [], "tags": [], "blacklist": [], "trash": [], "planned": [], "placed": [], "lyrics": []}
    mb = {"value": None}

    def _set(name, fn):
        monkeypatch.setattr(downloads, name, fn)

    _set("_check_manual_download_completeness", lambda secs, job_id: (True, ""))
    _set("_normalise_loudness", lambda *a, **k: None)
    _set("set_file_permissions", lambda *a, **k: None)
    _set("probe_audio_quality", lambda *a, **k: ("FLAC 44.1kHz 16bit", 900))
    _set("get_setting_int", lambda *a, **k: 0)
    _set("lookup_metadata", lambda *a, **k: mb["value"])
    _set("lookup_musicbrainz_by_isrc", lambda isrc, **k: calls.setdefault("isrc", isrc) and None)
    _set("_check_duration_against_mb", lambda secs, meta, *a, **k: (secs < 1000, "Duration mismatch: 1200s vs 240s"))
    _set("move_to_trash", lambda path, **k: calls["trash"].append(path))
    _set("_note_blacklist_entry", lambda **k: calls["blacklist"].append(k))
    _set("fetch_cover_art", lambda *a, **k: None)
    _set("_resolve_track_number", lambda *a, **k: (None, None))
    _set("apply_metadata_to_file", lambda path, artist, title, album, year, **k: calls["tags"].append((artist, title, album, year)))
    # Where files go is staging.plan_final_path's business (see test_staging_placement);
    # here we only care that it is asked, and that the track is placed where it says.
    def _plan(job, staged, **k):
        calls["planned"].append(k)
        return job.dest_dir / f"{job.stem}{staged.suffix}", None, None
    _set("plan_final_path", _plan)
    _set("place_in_library", lambda staged, final, user_id=None: calls["placed"].append((staged, final)) or final)
    _set("ensure_album_cover_files", lambda *a, **k: None)
    _set("_update_job", lambda job_id, **fields: calls["updates"].append(fields))
    _set("_reject_if_unwanted_version", lambda *a, **k: None)
    _set("fetch_lyrics", lambda artist, title: calls["lyrics"].append((artist, title)) or None)
    _set("_apply_replaygain", lambda *a, **k: None)

    audio = tmp_path / ".mg_staging" / "job-1" / "radiohead - airbag.flac"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"audio")
    return calls, mb, audio


def _finish(audio, job=None, **overrides):
    job = job or TrackJob(job_id="job-1", convert_audio=False)
    job.dest_dir = job.dest_dir or audio.parent.parent.parent / "Singles" / "radiohead"
    job.stem = job.stem or "airbag"
    kwargs = dict(
        artist="radiohead", title="airbag", source="monochrome",
        result_id="mono_123", uploader="radiohead",
        duration_secs=284.0, stem_fallback="job-1",
    )
    kwargs.update(overrides)
    return downloads._finish_track(job, audio, **kwargs)


def test_a_metadata_match_is_recorded_as_one_not_as_a_guess(stages):
    """The direct worker read a "source" key nobody sets, so every Monochrome
    download with a perfect AcoustID match was filed as monochrome_guessed."""
    calls, mb, audio = stages
    mb["value"] = {"artist": "Radiohead", "title": "Airbag", "album": "OK Computer",
                   "year": "1997", "metadata_source": "acoustid_fingerprint"}

    done = _finish(audio)

    assert done.metadata_source == "acoustid_fingerprint"
    assert calls["tags"] == [("Radiohead", "Airbag", "OK Computer", "1997")]


def test_no_match_is_labelled_a_guess_from_its_own_source(stages):
    _calls, _mb, audio = stages
    assert _finish(audio).metadata_source == "monochrome_guessed"


def test_an_isrc_asks_musicbrainz_the_exact_question_first(stages):
    calls, _mb, audio = stages
    _finish(audio, isrc="GBAYE9700070")
    assert calls["isrc"] == "GBAYE9700070"


def test_the_planner_is_told_both_the_requested_and_the_identified_artist(stages):
    """Following MusicBrainz's spelling of the artist is the planner's job, and it
    can only do it if it is handed both spellings."""
    calls, mb, audio = stages
    mb["value"] = {"artist": "Radiohead", "title": "Airbag", "metadata_source": "musicbrainz_text"}

    _finish(audio)

    assert calls["planned"][0]["artist"] == "radiohead"
    assert calls["planned"][0]["tag_artist"] == "Radiohead"


def test_the_track_is_placed_last_and_the_result_is_where_it_ended_up(stages, tmp_path):
    calls, mb, audio = stages
    mb["value"] = {"artist": "Radiohead", "title": "Airbag", "metadata_source": "musicbrainz_text"}

    done = _finish(audio)

    final = tmp_path / "Singles" / "radiohead" / "airbag.flac"
    assert calls["placed"] == [(audio, final)]
    assert done.path == final


def test_nothing_is_placed_when_the_track_is_rejected(stages, monkeypatch):
    calls, _mb, audio = stages
    with pytest.raises(WrongRecording):
        _finish(audio, duration_secs=1200.0)
    monkeypatch.setattr(downloads, "_reject_if_unwanted_version", lambda *a, **k: "live_version")
    with pytest.raises(UnwantedVersion):
        _finish(audio)
    assert calls["placed"] == []


def test_wrong_length_is_binned_blacklisted_and_handed_back(stages):
    calls, _mb, audio = stages

    with pytest.raises(WrongRecording, match="Duration mismatch"):
        _finish(audio, duration_secs=1200.0)

    assert calls["trash"] == [audio]
    assert [b["reason"] for b in calls["blacklist"]] == ["wrong_duration"]
    assert calls["blacklist"][0]["video_id"] == "mono_123"
    assert calls["tags"] == []  # nothing tagged on the way to the bin


@pytest.mark.parametrize("source", ["prowlarr", "torrents"])
def test_a_track_from_a_whole_release_is_not_held_to_the_recordings_length(stages, source):
    """One rip of one pressing, matched to the album as a set: a DJ mix's
    109-second edit of a 200-second recording is still that album's track."""
    calls, _mb, audio = stages

    _finish(audio, duration_secs=1200.0, source=source)

    assert calls["trash"] == [] and calls["blacklist"] == []


def test_a_playlist_mismatch_rejects_the_download_without_globally_blocking_it(stages, monkeypatch):
    calls, _mb, audio = stages
    asked = {"mb": 0, "playlist": []}

    def mb_check(*a, **k):
        asked["mb"] += 1
        return True, ""

    def playlist_check(secs, expected, *a, **k):
        asked["playlist"].append((secs, expected))
        return False, "Duration mismatch: the playlist says 240s"

    monkeypatch.setattr(downloads, "_check_duration_against_mb", mb_check)
    monkeypatch.setattr(downloads, "_check_duration_against_playlist", playlist_check)
    job = TrackJob(job_id="job-1", convert_audio=False, playlist_duration_secs=240.0)

    with pytest.raises(WrongRecording, match="the playlist says"):
        _finish(audio, job=job)

    assert asked == {"mb": 0, "playlist": [(284.0, 240.0)]}
    assert calls["trash"] == [audio]
    assert calls["blacklist"] == []


def test_without_a_playlist_length_musicbrainz_still_decides(stages, monkeypatch):
    _calls, _mb, audio = stages
    monkeypatch.setattr(downloads, "_check_duration_against_playlist",
                        lambda *a, **k: pytest.fail("there is no playlist length to hold it to"))
    with pytest.raises(WrongRecording):
        _finish(audio, duration_secs=1200.0)


def test_wrong_length_without_a_result_id_blacklists_nobody(stages):
    """No id would mean an uploader-wide entry: a Soulseek peer, or worse, an artist."""
    calls, _mb, audio = stages
    with pytest.raises(WrongRecording):
        _finish(audio, duration_secs=1200.0, result_id=None, source="soulseek", uploader="peer")
    assert calls["blacklist"] == []


def test_an_unwanted_version_stops_before_lyrics(stages, monkeypatch):
    calls, _mb, audio = stages
    monkeypatch.setattr(downloads, "_reject_if_unwanted_version", lambda *a, **k: "live_version")

    with pytest.raises(UnwantedVersion) as rejected:
        _finish(audio)

    assert str(rejected.value) == "live_version"
    # The file never left staging; the exception says where it would have lived.
    assert rejected.value.path == audio.parent.parent.parent / "Singles" / "radiohead" / "airbag.flac"
    assert calls["lyrics"] == []
    assert calls["tags"] == []  # nor was it tagged on the way out


def test_the_fallback_album_is_each_workers_own_call(stages):
    calls, _mb, audio = stages
    _finish(audio, fallback_album="Singles")
    _finish(audio, fallback_album="")
    assert [album for _a, _t, album, _y in calls["tags"]] == ["Singles", ""]


def test_a_playlist_job_row_never_wears_one_tracks_name(stages):
    calls, mb, audio = stages
    mb["value"] = {"artist": "Radiohead", "title": "Airbag", "metadata_source": "musicbrainz_text"}
    _finish(audio, job=TrackJob(job_id="pl-1", convert_audio=False, reports_progress=False))
    assert calls["updates"] == []


# ---------------------------------------------------------------------------
# The single-track ending
# ---------------------------------------------------------------------------

@pytest.fixture
def ending(monkeypatch):
    seen = {"updates": [], "trash": [], "locks": [], "notified": [], "m3u": []}
    for name in ("trigger_navidrome_scan", "trigger_jellyfin_scan", "trigger_plex_scan",
                 "_mark_watched_artist_track_downloaded", "_refresh_album_m3u_if_present",
                 "_apply_album_replaygain", "_copy_to_auto_import"):
        monkeypatch.setattr(downloads, name, lambda *a, **k: None)
    monkeypatch.setattr(downloads, "_update_job", lambda job_id, **f: seen["updates"].append(f))
    monkeypatch.setattr(downloads, "move_to_trash", lambda path, **k: seen["trash"].append(path))
    monkeypatch.setattr(downloads, "complete_album_track_lock", lambda *a: seen["locks"].append(a))
    monkeypatch.setattr(downloads, "send_notification", lambda **k: seen["notified"].append(k))
    monkeypatch.setattr(downloads, "_append_to_physical_m3u", lambda path, *a, **k: seen["m3u"].append(path))
    return seen


DONE = FinishedTrack(path=Path("/music/Singles/Radiohead/Radiohead - Airbag.flac"),
                     artist="Radiohead", title="Airbag",
                     audio_quality="FLAC 44.1kHz 16bit", metadata_source="acoustid_fingerprint")


def test_a_watched_track_that_is_someone_elses_song_goes_to_trash(ending, monkeypatch):
    """The direct worker used to keep it and call the job complete."""
    monkeypatch.setattr(downloads, "_mark_watched_track_downloaded", lambda *a, **k: False)

    assert downloads._complete_single_job(TrackJob(job_id="job-1"), DONE, "jiosaavn") is False

    assert ending["trash"] == [DONE.path]
    assert ending["updates"][-1]["status"] == "failed"
    assert ending["notified"] == [] and ending["m3u"] == []


def test_every_worker_releases_its_album_track_lock(ending, monkeypatch):
    """Only the yt-dlp worker used to, so Soulseek and Monochrome album tracks
    left theirs saying "downloading" forever."""
    monkeypatch.setattr(downloads, "_mark_watched_track_downloaded", lambda *a, **k: True)
    job = TrackJob(job_id="job-1", album={"release_mbid": "rel-okc", "album_name": "OK Computer"})

    assert downloads._complete_single_job(job, DONE, "soulseek") is True

    assert ending["locks"] == [("rel-okc", "Airbag", "OK Computer")]
    assert ending["updates"][-1]["status"] == "completed"
    assert ending["m3u"] == [DONE.path]
    assert ending["notified"][0]["source"] == "soulseek"


def test_a_single_with_no_album_takes_no_lock(ending, monkeypatch):
    monkeypatch.setattr(downloads, "_mark_watched_track_downloaded", lambda *a, **k: True)
    downloads._complete_single_job(TrackJob(job_id="job-1"), DONE, "youtube")
    assert ending["locks"] == []


def test_a_wav_download_is_lossless_checked_before_it_becomes_opus(stages, monkeypatch):
    """The verdict is taken from the WAV as it landed, then rides along into the
    Opus's tags; the check cannot look at the Opus, which is lossy by design."""
    from library import lossless_check

    _calls, _mb, flac = stages
    audio = flac.with_name("radiohead - airbag.wav")
    flac.rename(audio)
    events, tagged = [], {}

    def convert(path, convert_audio, **k):
        events.append(("convert", path))
        return path.with_suffix(".opus")

    def check_wave(path):
        events.append(("check", path))
        return lossless_check.interpret({
            "veredicto": "PROBABLE UPSCALE",
            "esp": {
                "familias_evidencia_lossy": ["spectral_cutoff", "temporal_modulation"],
                "finding_codes": ["artificial_cutoff", "mp3_sfb21_islands"],
            },
        })

    monkeypatch.setattr(lossless_check, "enabled", lambda: True)
    monkeypatch.setattr(lossless_check, "available", lambda: True)
    monkeypatch.setattr(lossless_check, "_check_as_flac", check_wave)
    monkeypatch.setattr(downloads, "_enforce_target_format", convert)
    monkeypatch.setattr(downloads, "_probe_duration_secs", lambda path: 284.0)
    monkeypatch.setattr(downloads, "probe_audio_quality", lambda *a, **k: ("OPUS 256kbps (from WAV)", 256))
    monkeypatch.setattr(downloads, "apply_metadata_to_file", lambda path, *a, **k: tagged.update(k))

    _finish(audio, job=TrackJob(job_id="job-1", convert_audio=True))

    assert events == [("check", audio), ("convert", audio)]
    assert tagged["source_quality"] == "OPUS 256kbps (from WAV), checked: probable mp3 transcode"
    assert tagged["source_codec"] == "mp3"


def test_what_acoustid_contradicted_reaches_the_backstop(stages, monkeypatch):
    """Stricter matching: the lookup's contrary recordings travel to the
    rejection check, which is what bins the file."""
    _calls, _mb, audio = stages
    rick = {"artists": ["Rick Astley"], "title": "Never Gonna Give You Up", "fp_score": 0.97}
    seen = {}

    def _lookup(artist, title, path, acoustid_contrary=None):
        acoustid_contrary.append(rick)
        return None

    monkeypatch.setattr(downloads, "lookup_metadata", _lookup)
    monkeypatch.setattr(downloads, "_reject_if_unwanted_version",
                        lambda *a, **k: seen.update(k) or "Rejected as a different song")
    with pytest.raises(UnwantedVersion):
        _finish(audio)
    assert seen["acoustid_contrary"] == [rick]


@pytest.mark.parametrize("posted, found, tagged", [
    # A fingerprint hears the song in its piano instrumental.
    ("Kiss From A Rose Piano Instrumental", "Kiss From a Rose", ("Seal", "Kiss From A Rose Piano Instrumental", "Singles", None)),
    ("Kiss From A Rose (Live)", "Kiss From a Rose", ("Seal", "Kiss From A Rose (Live)", "Singles", None)),
    # The same recording still gets its album and proper capitals.
    ("Kiss From A Rose", "Kiss From a Rose", ("Seal", "Kiss From a Rose", "Seal II", "1994")),
])
def test_a_file_the_playlist_carries_keeps_the_name_it_was_posted_under(stages, monkeypatch, posted, found, tagged):
    calls, mb, audio = stages
    # Telegram may have been disconnected since the file arrived, which voids its address.
    monkeypatch.setattr(downloads.sources, "owner_of", lambda url: None)
    mb["value"] = {"artist": "Seal", "title": found, "album": "Seal II", "year": "1994",
                   "metadata_source": "acoustid_fingerprint"}

    _finish(audio, artist="Seal", title=posted, source="telegram", source_url="telegram://x", fallback_album="Singles")

    assert calls["tags"] == [tagged]


def test_other_sources_still_take_the_identified_name(stages):
    """There the looked-up name is evidence of a wrong file, and the watched check needs to see it."""
    calls, mb, audio = stages
    mb["value"] = {"artist": "Seal", "title": "Kiss From a Rose", "metadata_source": "acoustid_fingerprint"}
    _finish(audio, artist="Seal", title="Kiss From A Rose Piano Instrumental")
    assert calls["tags"][0][1] == "Kiss From a Rose"
