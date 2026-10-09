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
    calls = {"updates": [], "tags": [], "blacklist": [], "trash": [], "relocated": [], "lyrics": []}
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
    _set("_relocate_for_normalised_artist", lambda path, old, new, **k: calls["relocated"].append((old, new)) or path)
    _set("_auto_route_to_album", lambda path, *a, **k: (path, False))
    _set("_update_job", lambda job_id, **fields: calls["updates"].append(fields))
    _set("_rename_with_track_number_if_enabled", lambda path, *a, **k: path)
    _set("_reject_if_unwanted_version", lambda *a, **k: None)
    _set("fetch_lyrics", lambda artist, title: calls["lyrics"].append((artist, title)) or None)
    _set("_apply_replaygain", lambda *a, **k: None)

    audio = tmp_path / "Singles" / "radiohead" / "radiohead - airbag.flac"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"audio")
    return calls, mb, audio


def _finish(audio, job=None, **overrides):
    kwargs = dict(
        artist="radiohead", title="airbag", source="monochrome",
        result_id="mono_123", uploader="radiohead",
        duration_secs=284.0, stem_fallback="job-1",
    )
    kwargs.update(overrides)
    return downloads._finish_track(job or TrackJob(job_id="job-1", convert_audio=False), audio, **kwargs)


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


def test_a_single_follows_musicbrainz_spelling_of_the_artist(stages):
    """The direct worker used to tag the canonical name and leave the file
    filed under whatever the search result had called the artist."""
    calls, mb, audio = stages
    mb["value"] = {"artist": "Radiohead", "title": "Airbag", "metadata_source": "musicbrainz_text"}

    _finish(audio)

    assert calls["relocated"] == [("radiohead", "Radiohead")]


@pytest.mark.parametrize("job", [
    TrackJob(job_id="job-1", convert_audio=False, playlists_dir=Path("/music/Playlists"), playlist_name="Mix"),
    TrackJob(job_id="job-1", convert_audio=False, override_dir="/music/Albums/Radiohead/OK Computer"),
])
def test_playlist_and_album_tracks_stay_where_they_were_put(stages, job):
    calls, mb, audio = stages
    mb["value"] = {"artist": "Radiohead", "title": "Airbag", "metadata_source": "musicbrainz_text"}
    _finish(audio, job=job)
    assert calls["relocated"] == []


def test_wrong_length_is_binned_blacklisted_and_handed_back(stages):
    calls, _mb, audio = stages

    with pytest.raises(WrongRecording, match="Duration mismatch"):
        _finish(audio, duration_secs=1200.0)

    assert calls["trash"] == [audio]
    assert [b["reason"] for b in calls["blacklist"]] == ["wrong_duration"]
    assert calls["blacklist"][0]["video_id"] == "mono_123"
    assert calls["tags"] == []  # nothing tagged on the way to the bin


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
    assert rejected.value.path == audio
    assert calls["lyrics"] == []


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
