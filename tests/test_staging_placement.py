"""Staging is the whole workshop, and place_in_library is the only door to the library.

Covers the one move (collisions, lyrics, whole files only), the planner that
works out where a track will live without touching the disk, the conversion
and loudness fixes that now run in staging, and _finish_track's promise that a
rejected or failed track leaves nothing in the library, with the
unwanted-version backstop held against what was asked for.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from package_view import downloads
from downloads.finish import TrackJob, UnwantedVersion, WrongRecording, retag_download_destination
from toolkit.slskd import SlskdDownloadStopped

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not available")


def _sine(path: Path, codec_args: list[str], seconds: float = 1.0, volume: str | None = None) -> Path:
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    if volume:
        cmd += ["-af", f"volume={volume}"]
    subprocess.run([*cmd, *codec_args, str(path)], check=True)
    return path


def _tagged_flac(path: Path, **tags) -> Path:
    """A real, if brief, FLAC. Mocked tag readers cannot catch a clobbering bug."""
    from mutagen.flac import FLAC
    _sine(path, [], seconds=0.1)
    audio = FLAC(str(path))
    for key, value in tags.items():
        audio[key] = value
    audio.save()
    return path


def _codec(path: Path) -> str:
    return subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_name",
         "-of", "csv=p=0", str(path)], capture_output=True, text=True,
    ).stdout.strip()


# ---------------------------------------------------------------------------
# A library on disk, a bin beside it, and settings from a plain dict
# ---------------------------------------------------------------------------

@pytest.fixture
def lib(tmp_path, monkeypatch):
    from core.utils import sanitize_filename

    music = tmp_path / "music"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    settings = {"organise_by_artist": True}
    binned = []
    binned_as = []

    def fake_trash(path, user_id=None, as_path=None):
        binned_as.append(as_path)
        dest = bin_dir / path.name
        shutil.move(str(path), str(dest))
        lrc = path.with_suffix(".lrc")
        if lrc.exists():
            shutil.move(str(lrc), str(dest.with_suffix(".lrc")))
        binned.append(dest)
        return dest

    monkeypatch.setattr(downloads, "get_setting_bool", lambda key, default=False, user_id=None: settings.get(key, default))
    monkeypatch.setattr(downloads, "get_download_dir", lambda artist, user_id=None, lead=None: music / "Singles" / sanitize_filename(artist))
    monkeypatch.setattr(downloads, "get_singles_dir", lambda user_id=None: music / "Singles")
    monkeypatch.setattr(downloads, "get_albums_dir", lambda user_id=None: music / "Albums")
    monkeypatch.setattr(downloads, "_watched_playlist_m3u_disabled", lambda name, user_id: settings.get("m3u_disabled", False))
    monkeypatch.setattr(downloads, "set_file_permissions", lambda *a, **k: None)
    monkeypatch.setattr(downloads, "move_to_trash", fake_trash)

    staging = music / ".mg_staging" / "job-1"
    staging.mkdir(parents=True)
    return type("Lib", (), {"music": music, "bin": bin_dir, "binned": binned, "binned_as": binned_as, "settings": settings, "staging": staging})


# ---------------------------------------------------------------------------
# place_in_library
# ---------------------------------------------------------------------------

def test_placing_creates_the_folders_and_moves_the_file_and_its_lyrics(lib):
    staged = lib.staging / "Track.flac"
    staged.write_bytes(b"audio")
    staged.with_suffix(".lrc").write_text("la la la")
    final = lib.music / "Singles" / "Artist" / "Track.flac"

    assert downloads.place_in_library(staged, final) == final

    assert final.read_bytes() == b"audio"
    assert final.with_suffix(".lrc").read_text() == "la la la"
    assert not staged.exists() and not staged.with_suffix(".lrc").exists()
    assert lib.binned == []


def test_an_existing_file_is_binned_with_its_lyrics_not_overwritten(lib):
    final = lib.music / "Albums" / "Artist" / "Album" / "Track.flac"
    final.parent.mkdir(parents=True)
    final.write_bytes(b"the old one")
    final.with_suffix(".lrc").write_text("old words")
    staged = lib.staging / "Track.flac"
    staged.write_bytes(b"the new one")

    downloads.place_in_library(staged, final)

    assert final.read_bytes() == b"the new one"
    assert not final.with_suffix(".lrc").exists()  # the old words went with the old audio
    assert (lib.bin / "Track.flac").read_bytes() == b"the old one"
    assert (lib.bin / "Track.lrc").read_text() == "old words"


@needs_ffmpeg
def test_selected_live_album_keeps_studio_file_and_is_found_on_repeat(lib, monkeypatch):
    from core import utils
    from downloads.finish import find_owned_copy

    monkeypatch.setattr(utils, "get_download_dir", lambda artist, **kw: lib.music / "Singles" / artist)
    monkeypatch.setattr(utils, "get_singles_dir", lambda **kw: lib.music / "Singles")
    monkeypatch.setattr(utils, "get_albums_dir", lambda **kw: lib.music / "Albums")
    monkeypatch.setattr(utils, "get_playlists_dir", lambda **kw: None)
    monkeypatch.setattr(utils, "_tagged_duplicate", lambda *a, **kw: None)
    monkeypatch.setattr(downloads, "check_navidrome_duplicate", lambda *a, **kw: None)
    monkeypatch.setattr(downloads, "check_lidarr_duplicate", lambda *a, **kw: None)

    final = lib.music / "Singles" / "Metallica" / "Fuel.flac"
    final.parent.mkdir(parents=True)
    _tagged_flac(final, artist="Metallica", title="Fuel", album="Reload")
    final.with_suffix(".lrc").write_text("studio lyrics")
    studio = final.read_bytes()

    assert find_owned_copy("Metallica", "Fuel") == final
    assert find_owned_copy("Metallica", "Fuel", album="S&M") is None
    staged = _tagged_flac(lib.staging / "Fuel.flac", artist="Metallica", title="Fuel", album="S&M")
    placed = downloads.place_in_library(staged, final, selected_album="S&M")

    assert placed.name == "Fuel (S&M).flac"
    assert final.read_bytes() == studio
    assert final.with_suffix(".lrc").read_text() == "studio lyrics"
    assert lib.binned == []
    assert find_owned_copy("Metallica", "Fuel", album="S&M") == placed
    assert find_owned_copy("Metallica", "Fuel", album="Reload") == final


def test_a_stale_lyrics_file_is_binned_when_the_new_track_brings_its_own(lib):
    final = lib.music / "Singles" / "Artist" / "Track.flac"
    final.parent.mkdir(parents=True)
    final.with_suffix(".lrc").write_text("orphan")
    staged = lib.staging / "Track.flac"
    staged.write_bytes(b"audio")
    staged.with_suffix(".lrc").write_text("fresh")

    downloads.place_in_library(staged, final)

    assert final.with_suffix(".lrc").read_text() == "fresh"
    assert (lib.bin / "Track.lrc").read_text() == "orphan"


def test_a_stale_lyrics_file_is_binned_even_when_the_new_track_has_none(lib):
    final = lib.music / "Singles" / "Artist" / "Track.flac"
    final.parent.mkdir(parents=True)
    final.with_suffix(".lrc").write_text("orphan")
    staged = lib.staging / "Track.flac"
    staged.write_bytes(b"audio")

    downloads.place_in_library(staged, final)

    assert final.read_bytes() == b"audio"
    assert not final.with_suffix(".lrc").exists()
    assert (lib.bin / "Track.lrc").read_text() == "orphan"


def test_the_very_same_file_is_left_alone(lib):
    final = lib.music / "Singles" / "Artist" / "Track.flac"
    final.parent.mkdir(parents=True)
    final.write_bytes(b"audio")
    twin = lib.staging / "Track.flac"
    os.link(final, twin)

    downloads.place_in_library(twin, final)

    assert final.read_bytes() == b"audio"
    assert lib.binned == []


def test_if_the_bin_refuses_nothing_is_overwritten(lib, monkeypatch):
    monkeypatch.setattr(downloads, "move_to_trash", lambda path, user_id=None, as_path=None: None)
    final = lib.music / "Singles" / "Artist" / "Track.flac"
    final.parent.mkdir(parents=True)
    final.write_bytes(b"precious")
    staged = lib.staging / "Track.flac"
    staged.write_bytes(b"newcomer")

    with pytest.raises(Exception, match="Could not bin"):
        downloads.place_in_library(staged, final)

    assert final.read_bytes() == b"precious"
    assert staged.read_bytes() == b"newcomer"


def _refuse_direct_rename(monkeypatch):
    """Make the first os.replace (staging straight to the library) fail, as a NAS or another volume would."""
    from downloads import staging
    real = os.replace

    def fussy(src, dst):
        if Path(src).parent.name == "job-1":
            raise OSError(18, "Invalid cross-device link")
        return real(src, dst)
    monkeypatch.setattr(staging.os, "replace", fussy)


def test_a_cross_device_move_copies_beside_then_renames_into_place(lib, monkeypatch):
    _refuse_direct_rename(monkeypatch)
    staged = lib.staging / "Track.flac"
    staged.write_bytes(b"x" * 5000)
    final = lib.music / "Singles" / "Artist" / "Track.flac"

    downloads.place_in_library(staged, final)

    assert final.read_bytes() == b"x" * 5000
    assert not staged.exists()
    assert [p.name for p in final.parent.iterdir()] == ["Track.flac"]  # no scratch left behind


def test_a_short_copy_never_reaches_the_final_name(lib, monkeypatch):
    from downloads import staging
    _refuse_direct_rename(monkeypatch)

    def short_copy(src, dst):
        Path(dst).write_bytes(b"x" * 10)
    monkeypatch.setattr(staging.shutil, "copy2", short_copy)
    staged = lib.staging / "Track.flac"
    staged.write_bytes(b"x" * 5000)
    final = lib.music / "Singles" / "Artist" / "Track.flac"

    with pytest.raises(OSError, match="wrong size"):
        downloads.place_in_library(staged, final)

    assert not final.exists()
    assert list(final.parent.iterdir()) == []  # the scratch copy is cleaned up too
    assert staged.exists()


def test_a_copy_that_dies_halfway_leaves_the_old_file_exactly_where_it_was(lib, monkeypatch):
    from downloads import staging
    _refuse_direct_rename(monkeypatch)

    def dying_copy(src, dst):
        Path(dst).write_bytes(b"half")
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(staging.shutil, "copy2", dying_copy)
    final = lib.music / "Singles" / "Artist" / "Track.flac"
    final.parent.mkdir(parents=True)
    final.write_bytes(b"the old one")
    staged = lib.staging / "Track.flac"
    staged.write_bytes(b"x" * 5000)

    with pytest.raises(OSError, match="No space"):
        downloads.place_in_library(staged, final)

    assert final.read_bytes() == b"the old one"  # not even binned; the new one never arrived
    assert lib.binned == []
    assert [p.name for p in final.parent.iterdir()] == ["Track.flac"]
    assert staged.exists()


def test_if_the_last_rename_fails_the_newcomer_goes_back_to_staging(lib, monkeypatch):
    from downloads import staging
    real = os.replace

    def fussy(src, dst):
        if Path(dst) == lib.music / "Singles" / "Artist" / "Track.flac":
            raise OSError(13, "Permission denied")
        return real(src, dst)
    monkeypatch.setattr(staging.os, "replace", fussy)
    final = lib.music / "Singles" / "Artist" / "Track.flac"
    staged = lib.staging / "Track.flac"
    staged.write_bytes(b"newcomer")

    with pytest.raises(OSError, match="Permission"):
        downloads.place_in_library(staged, final)

    assert staged.read_bytes() == b"newcomer"
    assert not final.exists()
    assert list(final.parent.iterdir()) == []


# ---------------------------------------------------------------------------
# plan_final_path: where a track will live, worked out without touching the disk
# ---------------------------------------------------------------------------

def _plan(lib, staged_name="Despacito.flac", *, job=None, artist="Luis Fonsi", tag_artist=None,
          tag_title="Despacito", tag_album_artist=None, mb=None, track=(None, None)):
    staged = lib.staging / staged_name
    staged.write_bytes(b"audio")
    job = job or TrackJob(job_id="job-1", dest_dir=lib.music / "Singles" / artist, stem=staged.stem)
    return downloads.plan_final_path(
        job, staged, artist=artist, tag_artist=tag_artist or artist, tag_title=tag_title,
        tag_album_artist=tag_album_artist, mb_metadata=mb,
        track_number=track[0], track_total=track[1], stem_fallback="fallback",
    )


def test_planning_touches_nothing_on_disk(lib):
    lib.settings["auto_album_singles"] = True
    _plan(lib, mb={"album": "Vida", "album_artist": "Luis Fonsi"})
    assert not (lib.music / "Albums").exists()
    assert not (lib.music / "Singles").exists()


def test_a_plain_single_goes_where_it_was_headed(lib):
    final, album_dir, _ = _plan(lib)
    assert final == lib.music / "Singles" / "Luis Fonsi" / "Despacito.flac"
    assert album_dir is None


def test_a_single_follows_musicbrainz_spelling_of_the_artist(lib):
    final, _, _ = _plan(lib, artist="radiohead", tag_artist="Radiohead",
                        mb={"artist": "Radiohead"})
    assert final == lib.music / "Singles" / "Radiohead" / "Despacito.flac"


def test_flat_libraries_have_no_artist_folders_but_still_spell_the_artist_right(lib):
    lib.settings["organise_by_artist"] = False
    job = TrackJob(job_id="job-1", dest_dir=lib.music / "Singles", stem="radiohead - Despacito")
    final, _, _ = _plan(lib, job=job, artist="radiohead", tag_artist="Radiohead", mb={"artist": "Radiohead"})
    assert final == lib.music / "Singles" / "Radiohead - Despacito.flac"


@pytest.mark.parametrize("kwargs", [
    dict(playlists_dir=Path("/music/Playlists"), playlist_name="Mix"),
    dict(override_dir="/music/Albums/Radiohead/OK Computer"),
])
def test_playlist_and_album_tracks_stay_where_they_were_put(lib, kwargs):
    where = Path(kwargs.get("override_dir") or "/music/Playlists/Mix")
    job = TrackJob(job_id="job-1", dest_dir=where, stem="Airbag", **kwargs)
    final, album_dir, _ = _plan(lib, job=job, artist="radiohead", tag_artist="Radiohead", tag_title="Airbag",
                                mb={"artist": "Radiohead", "album": "OK Computer"})
    assert final == where / "Airbag.flac"
    assert album_dir is None


def test_auto_route_single_goes_to_albums_under_the_album_artist(lib):
    lib.settings.update(auto_album_singles=True, organise_by_artist=False)
    artist = "Luis Fonsi, Daddy Yankee, Justin Bieber"
    job = TrackJob(job_id="job-1", dest_dir=lib.music / "Singles", stem=f"{artist} - Despacito (Remix)")

    final, album_dir, album_artist = _plan(
        lib, "x.flac", job=job, artist=artist, tag_title="Despacito (Remix)",
        mb={"album": "Vida", "album_artist": "Luis Fonsi"},
    )

    assert final == lib.music / "Albums" / "Luis Fonsi" / "Vida" / "Luis Fonsi - Despacito (Remix).flac"
    assert album_dir == final.parent
    assert album_artist == "Luis Fonsi"


@pytest.mark.parametrize("folder_year,existing,expected", [
    (True, None, "Vida (2019)"),            # new folder, year on
    (False, None, "Vida"),                  # new folder, year off
    (False, "Vida (2019)", "Vida (2019)"),  # Lidarr's folder reused with the setting off
    (True, "Vida", "Vida"),                 # an older yearless folder reused with it on
    (True, "Vida (2017)", "Vida (2017)"),   # a different year is still the same album folder
])
def test_auto_route_names_and_reuses_year_folders(lib, folder_year, existing, expected):
    lib.settings.update(auto_album_singles=True, organise_by_artist=False, album_folder_year=folder_year)
    if existing:
        (lib.music / "Albums" / "Luis Fonsi" / existing).mkdir(parents=True)

    final, _, _ = _plan(lib, mb={"album": "Vida", "album_artist": "Luis Fonsi", "year": "2019-02-01"})

    assert final.parent == lib.music / "Albums" / "Luis Fonsi" / expected
    if existing:  # and no twin folder beside it
        assert sorted(p.name for p in (lib.music / "Albums" / "Luis Fonsi").iterdir()) == [expected]


def test_auto_route_playlist_track_goes_to_albums_not_the_playlist_folder(lib):
    lib.settings.update(auto_album_singles=True, organise_by_artist=False)
    job = TrackJob(job_id="job-1", playlist_name="Test", playlists_dir=lib.music / "Playlists",
                   dest_dir=lib.music / "Playlists" / "Test", stem="Luis Fonsi - Despacito")

    final, album_dir, _ = _plan(lib, job=job, mb={"album": "Vida", "album_artist": "Luis Fonsi"})

    assert final == lib.music / "Albums" / "Luis Fonsi" / "Vida" / "Luis Fonsi - Despacito.flac"
    assert album_dir is not None


def test_auto_route_leaves_a_playlist_without_an_m3u_alone(lib):
    """No M3U means the folder is the playlist; moving tracks out would lose it."""
    lib.settings.update(auto_album_singles=True, organise_by_artist=False, m3u_disabled=True)
    job = TrackJob(job_id="job-1", playlist_name="Test", playlists_dir=lib.music / "Playlists",
                   dest_dir=lib.music / "Playlists" / "Test", stem="Ramones - Blitzkrieg Bop")

    final, album_dir, _ = _plan(lib, job=job, artist="Ramones", tag_title="Blitzkrieg Bop",
                                mb={"album": "Ramones", "album_artist": "Ramones"})

    assert final == lib.music / "Playlists" / "Test" / "Ramones - Blitzkrieg Bop.flac"
    assert album_dir is None


def test_compilation_playlists_and_album_downloads_are_not_auto_routed(lib):
    lib.settings.update(auto_album_singles=True, organise_by_artist=False)
    mb = {"album": "Vida", "album_artist": "Luis Fonsi"}
    comp = TrackJob(job_id="job-1", playlist_name="Mix", playlists_dir=lib.music / "Playlists",
                    dest_dir=lib.music / "Playlists" / "Mix", stem="a", pl_compilation=True)
    assert _plan(lib, job=comp, mb=mb)[1] is None
    album = TrackJob(job_id="job-1", override_dir=str(lib.music / "Albums" / "X" / "Y"),
                     dest_dir=lib.music / "Albums" / "X" / "Y", stem="a")
    assert _plan(lib, job=album, mb=mb)[1] is None


def test_auto_route_never_displaces_a_file_already_in_the_album_folder(lib):
    """Routing is opportunistic. The folder may be Lidarr's; the single stays in Singles."""
    lib.settings.update(auto_album_singles=True, organise_by_artist=False)
    taken = lib.music / "Albums" / "Luis Fonsi" / "Vida" / "Luis Fonsi - Despacito.flac"
    taken.parent.mkdir(parents=True)
    taken.write_bytes(b"lidarr's copy")
    job = TrackJob(job_id="job-1", dest_dir=lib.music / "Singles", stem="Luis Fonsi - Despacito")

    final, album_dir, album_artist = _plan(lib, job=job, mb={"album": "Vida", "album_artist": "Luis Fonsi"})

    assert final == lib.music / "Singles" / "Luis Fonsi - Despacito.flac"
    assert (album_dir, album_artist) == (None, None)  # so no override_dir update, no album work
    assert taken.read_bytes() == b"lidarr's copy"


def test_the_fallback_gets_its_own_track_number_name(lib):
    lib.settings.update(auto_album_singles=True, include_track_number_in_filename=True)
    taken = lib.music / "Albums" / "Luis Fonsi" / "Vida" / "03 - Despacito.flac"
    taken.parent.mkdir(parents=True)
    taken.write_bytes(b"lidarr's copy")

    final, album_dir, _ = _plan(lib, mb={"album": "Vida", "album_artist": "Luis Fonsi"}, track=(3, 11))

    assert album_dir is None
    assert final == lib.music / "Singles" / "Luis Fonsi" / "03 - Despacito.flac"


def test_a_taken_name_in_the_unrouted_place_is_left_to_the_bin_policy(lib):
    lib.settings.update(auto_album_singles=True, organise_by_artist=False)
    (lib.music / "Albums" / "Luis Fonsi" / "Vida").mkdir(parents=True)
    (lib.music / "Albums" / "Luis Fonsi" / "Vida" / "Luis Fonsi - Despacito.flac").write_bytes(b"x")
    mine = lib.music / "Singles" / "Luis Fonsi - Despacito.flac"
    mine.parent.mkdir(parents=True)
    mine.write_bytes(b"an earlier single")
    job = TrackJob(job_id="job-1", dest_dir=lib.music / "Singles", stem="Luis Fonsi - Despacito")

    final, _, _ = _plan(lib, job=job, mb={"album": "Vida", "album_artist": "Luis Fonsi"})
    assert final == mine  # place_in_library bins the earlier single, as for any explicit download


def test_the_track_number_filename_is_a_name_not_a_move(lib):
    lib.settings["include_track_number_in_filename"] = True
    final, _, _ = _plan(lib, mb={"album": "Vida"}, track=(3, 11))
    assert final == lib.music / "Singles" / "Luis Fonsi" / "03 - Despacito.flac"


def test_the_extension_is_lower_cased_on_the_way_in(lib):
    final, _, _ = _plan(lib, "Despacito.FLAC")
    assert final.suffix == ".flac"


# ---------------------------------------------------------------------------
# Staging for each attempt
# ---------------------------------------------------------------------------

def test_a_second_attempt_at_the_same_job_starts_with_an_empty_staging_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(downloads, "get_setting", lambda k, d=None, **kw: str(tmp_path))
    first = downloads._make_staging_dir("job-a")
    (first / "leftover.opus").write_bytes(b"from the attempt that went wrong")

    second = downloads._make_staging_dir("job-a")

    assert second == first
    assert list(second.iterdir()) == []


# ---------------------------------------------------------------------------
# Conversion happens in staging, and a bad encode keeps the original
# ---------------------------------------------------------------------------

def _convert_settings(monkeypatch, **values):
    base = {"audio_format": "opus", "convert_lossless_only": False, "alac_bitrate": "lossless", "opus_bitrate": "128k"}
    base.update(values)
    monkeypatch.setattr(downloads, "get_setting", lambda key, default="", **kw: base.get(key, default))
    monkeypatch.setattr(downloads, "get_setting_bool", lambda key, default=False, **kw: base.get(key, default))


def test_a_failed_ffmpeg_exit_deletes_the_partial_output_and_keeps_the_original(tmp_path, monkeypatch):
    _convert_settings(monkeypatch, audio_format="mp3", mp3_bitrate="v2")
    monkeypatch.setattr(downloads, "probe_audio_quality", lambda path, **kw: ("FLAC", 0))

    def half_an_encode(cmd, **kw):
        Path(cmd[-1]).write_bytes(b"half an mp3")
        return type("R", (), {"returncode": 1, "stderr": "Error while encoding", "stdout": ""})()
    monkeypatch.setattr(downloads.subprocess, "run", half_an_encode)
    source = tmp_path / "Track.flac"
    source.write_bytes(b"the original")

    assert downloads._enforce_target_format(source, True) == source

    assert source.read_bytes() == b"the original"
    assert [p.name for p in tmp_path.iterdir()] == ["Track.flac"]


def test_an_encode_that_fails_its_integrity_check_keeps_the_original(tmp_path, monkeypatch):
    _convert_settings(monkeypatch, audio_format="mp3", mp3_bitrate="v2")
    monkeypatch.setattr(downloads, "probe_audio_quality", lambda path, **kw: ("FLAC", 0))
    monkeypatch.setattr(downloads, "_validate_audio_integrity", lambda path, **_: (False, "No audio stream found", 0.0))

    def an_encode(cmd, **kw):
        Path(cmd[-1]).write_bytes(b"rubbish mp3")
        return type("R", (), {"returncode": 0, "stderr": "", "stdout": ""})()
    monkeypatch.setattr(downloads.subprocess, "run", an_encode)
    source = tmp_path / "Track.flac"
    source.write_bytes(b"the original")

    assert downloads._enforce_target_format(source, True) == source

    assert source.read_bytes() == b"the original"
    assert [p.name for p in tmp_path.iterdir()] == ["Track.flac"]


def test_a_timeout_deletes_the_partial_output_too(tmp_path, monkeypatch):
    _convert_settings(monkeypatch, audio_format="mp3", mp3_bitrate="v2")
    monkeypatch.setattr(downloads, "probe_audio_quality", lambda path, **kw: ("FLAC", 0))

    def too_slow(cmd, **kw):
        Path(cmd[-1]).write_bytes(b"a start")
        raise subprocess.TimeoutExpired(cmd, 1)
    monkeypatch.setattr(downloads.subprocess, "run", too_slow)
    source = tmp_path / "Track.flac"
    source.write_bytes(b"the original")

    assert downloads._enforce_target_format(source, True) == source
    assert [p.name for p in tmp_path.iterdir()] == ["Track.flac"]


@needs_ffmpeg
def test_a_good_encode_replaces_the_original(tmp_path, monkeypatch):
    _convert_settings(monkeypatch, audio_format="opus")
    source = _sine(tmp_path / "Track.flac", [])

    result = downloads._enforce_target_format(source, True)

    assert result == tmp_path / "Track.opus"
    assert _codec(result) == "opus"
    assert [p.name for p in tmp_path.iterdir()] == ["Track.opus"]


@needs_ffmpeg
@pytest.mark.parametrize("name,codec_args", [
    ("Track.wav", ["-c:a", "pcm_s16le"]),
    ("Track.aiff", ["-c:a", "pcm_s16be"]),
    ("Track.wv", ["-c:a", "wavpack"]),
    # Usenet's vinyl rips: WavPack as "x.wv.wvp", staged under its last suffix.
    ("Track.wvp", ["-c:a", "wavpack", "-f", "wv"]),
])
def test_lossless_formats_we_do_not_keep_become_flac_with_conversion_off(tmp_path, monkeypatch, name, codec_args):
    _convert_settings(monkeypatch)
    source = _sine(tmp_path / name, codec_args)

    result = downloads._enforce_target_format(source, False)

    assert result == tmp_path / "Track.flac"
    assert _codec(result) == "flac"
    assert [p.name for p in tmp_path.iterdir()] == ["Track.flac"]


@needs_ffmpeg
def test_a_wav_goes_on_to_the_target_format_with_conversion_on(tmp_path, monkeypatch):
    _convert_settings(monkeypatch, audio_format="opus")
    source = _sine(tmp_path / "Track.wav", ["-c:a", "pcm_s16le"])

    result = downloads._enforce_target_format(source, True)

    assert result == tmp_path / "Track.opus"
    assert [p.name for p in tmp_path.iterdir()] == ["Track.opus"]


def test_a_wav_that_will_not_become_flac_sinks_the_track(tmp_path, monkeypatch):
    """Kept as it was, it would land in the library as a file nothing else reads."""
    _convert_settings(monkeypatch)

    def fails(cmd, **kw):
        return type("R", (), {"returncode": 1, "stderr": "Invalid data", "stdout": ""})()
    monkeypatch.setattr(downloads.subprocess, "run", fails)
    source = tmp_path / "Track.wav"
    source.write_bytes(b"not really a wav")

    with pytest.raises(Exception, match="would not convert to FLAC"):
        downloads._enforce_target_format(source, False)
    assert [p.name for p in tmp_path.iterdir()] == ["Track.wav"]


@needs_ffmpeg
def test_an_aac_m4a_is_not_waved_through_as_alac(tmp_path, monkeypatch):
    _convert_settings(monkeypatch, audio_format="alac", alac_bitrate="lossless")
    source = _sine(tmp_path / "Track.m4a", ["-c:a", "aac", "-b:a", "128k"])
    assert _codec(source) == "aac"

    result = downloads._enforce_target_format(source, True)

    assert result == source
    assert _codec(result) == "alac"
    assert [p.name for p in tmp_path.iterdir()] == ["Track.m4a"]


@needs_ffmpeg
def test_a_real_alac_m4a_is_left_alone_when_alac_is_the_target(tmp_path, monkeypatch):
    _convert_settings(monkeypatch, audio_format="alac", alac_bitrate="lossless")
    source = _sine(tmp_path / "Track.m4a", ["-c:a", "alac"])
    before = source.read_bytes()

    assert downloads._enforce_target_format(source, True) == source
    assert source.read_bytes() == before


@needs_ffmpeg
def test_an_aac_m4a_stays_put_when_the_target_is_aac_in_m4a(tmp_path, monkeypatch):
    """The ALAC setting with a bitrate means AAC; re-encoding AAC as AAC would only add loss."""
    _convert_settings(monkeypatch, audio_format="alac", alac_bitrate="256k")
    source = _sine(tmp_path / "Track.m4a", ["-c:a", "aac", "-b:a", "128k"])
    before = source.read_bytes()

    assert downloads._enforce_target_format(source, True) == source
    assert source.read_bytes() == before


@needs_ffmpeg
@pytest.mark.parametrize("codec_args,expected", [
    (["-c:a", "aac", "-b:a", "128k"], "aac"),
    (["-c:a", "alac"], "alac"),
])
def test_loudnorm_keeps_an_m4a_in_the_codec_it_arrived_in(tmp_path, monkeypatch, codec_args, expected):
    source = _sine(tmp_path / "quiet.m4a", codec_args, seconds=5.0, volume="-18dB")
    monkeypatch.setattr(downloads, "get_setting_bool", lambda *a, **k: True)
    monkeypatch.setattr(downloads, "get_setting", lambda key, default="", **k: default)

    downloads._normalise_loudness(source, "youtube")

    assert _codec(source) == expected
    assert [p.name for p in tmp_path.iterdir()] == ["quiet.m4a"]  # no .loudnorm scratch left


# ---------------------------------------------------------------------------
# _finish_track end to end, on the real planner and the real placement
# ---------------------------------------------------------------------------

@pytest.fixture
def finish_env(lib, monkeypatch):
    """Everything external stubbed; planning, placing and the version backstop are the real ones."""
    calls = {"lyrics": [], "blacklist": [], "tags": [], "updates": []}
    mb = {"value": None}

    def _set(name, fn):
        monkeypatch.setattr(downloads, name, fn)

    _set("_check_manual_download_completeness", lambda secs, job_id: (True, ""))
    _set("_normalise_loudness", lambda *a, **k: None)
    _set("probe_audio_quality", lambda *a, **k: ("FLAC 44.1kHz 16bit", 900))
    _set("get_setting_int", lambda *a, **k: 0)
    _set("lookup_metadata", lambda *a, **k: mb["value"])
    _set("_check_duration_against_mb", lambda secs, meta, *a, **k: (secs < 1000, "Duration mismatch"))
    _set("_note_blacklist_entry", lambda **k: calls["blacklist"].append(k))
    _set("fetch_cover_art", lambda *a, **k: None)
    _set("fetch_lyrics", lambda artist, title: calls["lyrics"].append((artist, title)) or None)
    _set("_apply_replaygain", lambda *a, **k: None)
    _set("ensure_album_cover_files", lambda *a, **k: calls.setdefault("covers", []).append(a))
    _set("_update_job", lambda job_id, **f: calls["updates"].append(f))
    _set("apply_metadata_to_file", lambda path, artist, title, album, year, **k: calls["tags"].append((artist, title, album, k.get("album_artist"))))

    reject = {"live": False, "keywords": ""}

    def get_setting(key, default="", user_id=None):
        return {"reject_version_keywords": reject["keywords"]}.get(key, default)

    def get_setting_bool(key, default=False, user_id=None):
        if key == "reject_live_versions":
            return reject["live"]
        return lib.settings.get(key, default)

    _set("get_setting", get_setting)
    _set("get_setting_bool", get_setting_bool)

    audio = lib.staging / "Wonderwall.flac"
    audio.write_bytes(b"audio")

    def run(job=None, **overrides):
        job = job or TrackJob(job_id="job-1", convert_audio=False,
                              dest_dir=lib.music / "Singles" / "Oasis", stem="Wonderwall")
        kwargs = dict(artist="Oasis", title="Wonderwall", source="monochrome", result_id="mono_1",
                      uploader="Oasis", duration_secs=259.0, stem_fallback="job-1")
        kwargs.update(overrides)
        return downloads._finish_track(job, audio, **kwargs)

    return type("Env", (), {"calls": calls, "mb": mb, "reject": reject, "audio": audio, "run": staticmethod(run), "lib": lib})


def _fingerprint(title, **extra):
    return {"artist": "Oasis", "title": title, "album": "Morning Glory",
            "metadata_source": "acoustid_fingerprint", **extra}


def test_a_finished_track_arrives_in_the_library_in_one_piece(finish_env):
    env = finish_env
    env.mb["value"] = _fingerprint("Wonderwall")

    done = env.run()

    assert done.path == env.lib.music / "Singles" / "Oasis" / "Wonderwall.flac"
    assert done.path.read_bytes() == b"audio"
    assert not env.audio.exists()


def test_a_lead_artist_template_files_a_guest_track_under_musicbrainz_lead(finish_env, monkeypatch):
    """GitLab #132: the folder is MusicBrainz's first credited artist, the tag the whole credit."""
    from core.utils import sanitize_filename
    env = finish_env
    monkeypatch.setattr(downloads, "get_setting", lambda key, default="", user_id=None:
                        "{Lead Artist}/{Title}" if key == "singles_template" else default)
    monkeypatch.setattr(downloads, "get_download_dir", lambda artist, user_id=None, lead=None:
                        env.lib.music / "Singles" / sanitize_filename(lead))
    env.mb["value"] = {"artist": "Kendrick Lamar & Lefty GunPlay", "lead_artist": "Kendrick Lamar",
                       "title": "tv off", "album": "GNX", "metadata_source": "acoustid_fingerprint"}

    done = env.run(artist="Kendrick Lamar, Lefty Gunplay", title="tv off", uploader="Kendrick Lamar")

    assert done.path == env.lib.music / "Singles" / "Kendrick Lamar" / "tv off.flac"
    assert env.calls["tags"][-1][0] == "Kendrick Lamar & Lefty GunPlay"


def test_the_cover_files_are_written_only_after_the_track_is_placed(finish_env, monkeypatch):
    env = finish_env
    seen = []
    monkeypatch.setattr(downloads, "ensure_album_cover_files",
                        lambda override_dir, *a: seen.append((override_dir, (env.lib.music / "Albums" / "X" / "Y" / "Wonderwall.flac").exists())))
    album_dir = env.lib.music / "Albums" / "X" / "Y"
    job = TrackJob(job_id="job-1", convert_audio=False, override_dir=str(album_dir),
                   dest_dir=album_dir, stem="Wonderwall", art_bytes=b"jpeg", art_mime="image/jpeg")

    env.run(job=job)

    assert seen == [(str(album_dir), True)]


def test_a_rejected_track_leaves_no_folder_or_file_in_the_library(finish_env):
    env = finish_env
    env.mb["value"] = _fingerprint("Wonderwall")

    with pytest.raises(WrongRecording):
        env.run(duration_secs=1200.0)

    assert not (env.lib.music / "Singles").exists()
    assert not (env.lib.music / "Albums").exists()


def test_an_acoustic_take_is_rejected_on_a_single_with_no_album_context(finish_env):
    """P2: the identified title was handed to the backstop as the requested one,
    so the keyword it was about to match was dropped as 'asked for'."""
    env = finish_env
    env.reject["keywords"] = "acoustic"
    env.mb["value"] = _fingerprint("Wonderwall (Acoustic)")

    with pytest.raises(UnwantedVersion, match="keyword 'acoustic'"):
        env.run()

    assert env.lib.binned == [env.lib.bin / "Wonderwall.flac"]  # the backstop binned it, out of staging
    assert env.calls["tags"] == [] and env.calls["lyrics"] == []
    assert not (env.lib.music / "Singles").exists()


def test_a_live_take_is_rejected_on_a_single_with_no_album_context(finish_env):
    env = finish_env
    env.reject["live"] = True
    env.mb["value"] = _fingerprint("Wonderwall (Live at Wembley)")

    with pytest.raises(UnwantedVersion, match="live"):
        env.run()

    assert env.calls["tags"] == []
    assert not (env.lib.music / "Singles").exists()


def test_asking_for_the_acoustic_version_still_gets_it(finish_env):
    env = finish_env
    env.reject["keywords"] = "acoustic"
    env.mb["value"] = _fingerprint("Wonderwall (Acoustic)")

    done = env.run(title="Wonderwall (Acoustic)")

    assert done.path.exists()


def test_an_album_track_is_held_to_its_requested_title_as_before(finish_env):
    env = finish_env
    env.reject["keywords"] = "acoustic"
    env.mb["value"] = _fingerprint("Wonderwall (Acoustic)")
    album_dir = env.lib.music / "Albums" / "Oasis" / "Morning Glory"
    job = TrackJob(job_id="job-1", convert_audio=False, override_dir=str(album_dir), dest_dir=album_dir,
                   stem="Wonderwall", album={"track_title": "Wonderwall", "album_name": "Morning Glory"})

    with pytest.raises(UnwantedVersion):
        env.run(job=job)

    assert not album_dir.exists()


def test_the_unwanted_version_check_runs_before_any_tagging_or_routing(finish_env, monkeypatch):
    env = finish_env
    order = []
    monkeypatch.setattr(downloads, "_reject_if_unwanted_version", lambda *a, **k: order.append("reject") or None)
    monkeypatch.setattr(downloads, "fetch_cover_art", lambda *a, **k: order.append("cover") or None)
    def place(staged, final, user_id=None):
        with retag_download_destination(final) as downloading:
            assert downloading
        with retag_download_destination(final.with_stem("Another song")) as downloading:
            assert not downloading
        order.append("place")
        return final

    monkeypatch.setattr(downloads, "place_in_library", place)
    monkeypatch.setattr(downloads, "apply_metadata_to_file", lambda *a, **k: order.append("tag"))
    env.mb["value"] = _fingerprint("Wonderwall")

    done = env.run()
    with retag_download_destination(done.path) as downloading:
        assert not downloading

    assert order == ["reject", "cover", "tag", "place"]


def test_the_backstop_is_given_what_was_asked_for_not_what_was_identified(finish_env, monkeypatch):
    env = finish_env
    seen = {}
    monkeypatch.setattr(downloads, "_reject_if_unwanted_version", lambda job_id, f, mb, **k: seen.update(k) or None)
    env.mb["value"] = _fingerprint("Wonderwall (Acoustic)")

    env.run(artist="oasis", title="wonderwall")

    assert (seen["artist"], seen["title"]) == ("oasis", "wonderwall")


def test_a_failed_placement_fails_the_track_and_leaves_staging_to_be_swept(finish_env, monkeypatch):
    env = finish_env
    env.mb["value"] = _fingerprint("Wonderwall")
    monkeypatch.setattr(downloads, "place_in_library", lambda *a, **k: (_ for _ in ()).throw(Exception("disk full")))

    with pytest.raises(Exception, match="disk full"):
        env.run()

    assert env.audio.exists()  # the worker's finally clears staging
    assert not (env.lib.music / "Singles").exists()


def test_an_existing_copy_is_binned_when_a_new_one_lands_on_its_name(finish_env):
    env = finish_env
    env.mb["value"] = _fingerprint("Wonderwall")
    final = env.lib.music / "Singles" / "Oasis" / "Wonderwall.flac"
    final.parent.mkdir(parents=True)
    final.write_bytes(b"the copy I already had")

    done = env.run()

    assert done.path.read_bytes() == b"audio"
    assert (env.lib.bin / "Wonderwall.flac").read_bytes() == b"the copy I already had"


def test_a_routed_single_is_tagged_once_with_its_albums_artist_and_tells_the_job(finish_env):
    env = finish_env
    env.lib.settings["auto_album_singles"] = True
    env.mb["value"] = _fingerprint("Wonderwall", album_artist="Oasis")

    done = env.run()

    album_dir = env.lib.music / "Albums" / "Oasis" / "Morning Glory"
    assert done.path == album_dir / "Wonderwall.flac"
    assert env.calls["tags"] == [("Oasis", "Wonderwall", "Morning Glory", "Oasis")]
    assert {"override_dir": str(album_dir)} in env.calls["updates"]


def test_a_routed_single_keeps_its_own_track_number_and_fills_in_a_missing_one(finish_env, monkeypatch, tmp_path):
    """The 2026-08-09 bug: a correct "2 of 14" came out the other side as "15 of 16".

    Real tags this time: the file's own number must win over MusicBrainz's guess
    from a promo compilation, and an untagged file must still be numbered.
    """
    from mutagen.flac import FLAC
    env = finish_env
    env.lib.settings["auto_album_singles"] = True
    # Real tag writing and reading for this one.
    from metadata.tags import apply_metadata_to_file as real_apply
    monkeypatch.setattr(downloads, "apply_metadata_to_file", real_apply)

    own = _tagged_flac(env.lib.staging / "Ignorance.flac", ARTIST="Paramore", TITLE="Ignorance",
                       ALBUM="Brand New Eyes (Deluxe Edition)", TRACKNUMBER="2", TRACKTOTAL="14")
    mb = {"artist": "Paramore", "title": "Ignorance", "album": "Brand New Eyes", "album_artist": "Paramore",
          "track_number": 15, "track_total": 16, "metadata_source": "musicbrainz_text"}
    env.mb["value"] = mb
    job = TrackJob(job_id="job-1", convert_audio=False, dest_dir=env.lib.music / "Singles" / "Paramore", stem="Ignorance")
    done = downloads._finish_track(job, own, artist="Paramore", title="Ignorance", source="monochrome",
                                   result_id=None, uploader=None, duration_secs=200.0, stem_fallback="x")
    tags = FLAC(str(done.path))
    assert done.path.parent.name == "Brand New Eyes"
    assert tags["TRACKNUMBER"] == ["2"], "the file's own track number must survive routing"
    assert tags.get("TRACKTOTAL") == ["14"]

    bare = _tagged_flac(env.lib.staging / "Ignorance2.flac", ARTIST="Paramore", TITLE="Ignorance")
    env.mb["value"] = {**mb, "track_number": 2, "track_total": 11, "album": "brand new eyes"}
    job2 = TrackJob(job_id="job-2", convert_audio=False, dest_dir=env.lib.music / "Singles" / "Paramore", stem="Ignorance2")
    done2 = downloads._finish_track(job2, bare, artist="Paramore", title="Ignorance", source="monochrome",
                                    result_id=None, uploader=None, duration_secs=200.0, stem_fallback="x")
    assert FLAC(str(done2.path))["TRACKNUMBER"] == ["2"]


# ---------------------------------------------------------------------------
# The workers: bytes land in staging, and a failure leaves the library as it was
# ---------------------------------------------------------------------------

@pytest.fixture
def workers(lib, monkeypatch):
    """The direct and Soulseek workers with the network, the DB and the finish stubbed."""
    seen = {"updates": [], "downloaded_to": [], "finished": [], "ended": []}

    monkeypatch.setattr(downloads, "get_setting", lambda key, default="", user_id=None: str(lib.music) if key == "music_dir" else default)
    monkeypatch.setattr(downloads, "_job_was_cancelled", lambda job_id: False)
    monkeypatch.setattr(downloads, "_update_job", lambda job_id, **f: seen["updates"].append(f))
    monkeypatch.setattr(downloads, "send_notification", lambda **k: None)
    monkeypatch.setattr(downloads, "_validate_audio_integrity", lambda p, **_: (True, "", 200.0))
    monkeypatch.setattr(downloads, "probe_audio_quality", lambda *a, **k: ("FLAC", 0))
    monkeypatch.setattr(downloads, "_complete_single_job", lambda job, done, source: seen["ended"].append(done.path) or True)

    def finish(job, audio_file, **kwargs):
        seen["finished"].append((audio_file, audio_file.exists(), job.dest_dir, job.stem))
        if seen.get("finish_error"):
            raise Exception(seen["finish_error"])
        return downloads.FinishedTrack(path=downloads.place_in_library(audio_file, job.dest_dir / f"{job.stem}{audio_file.suffix}"),
                                       artist="Artist", title="Title", audio_quality="FLAC", metadata_source="x")
    monkeypatch.setattr(downloads, "_finish_track", finish)

    def new_job():
        return TrackJob(job_id="job-1", convert_audio=False, skip_dupe_check=True)

    return type("Workers", (), {"seen": seen, "lib": lib, "new_job": staticmethod(new_job)})


def _run_direct(w, download_fn, job=None):
    downloads._process_direct_mp3_download(
        "job-1", "test://audio", "Artist", "Title", convert_audio=False, source_label="jiosaavn",
        skip_dupe_check=True, download_fn=download_fn, job=job or w.new_job(),
    )


def test_the_direct_worker_downloads_into_staging_never_the_library(workers):
    w = workers

    def download(url, path):
        w.seen["downloaded_to"].append(path)
        path.write_bytes(b"audio")

    _run_direct(w, download)

    (target,) = w.seen["downloaded_to"]
    assert target.parent == w.lib.music / ".mg_staging" / "job-1"
    (ended,) = w.seen["ended"]
    assert ended.parent == w.lib.music / "Singles" / "Artist" and ended.read_bytes() == b"audio"
    assert not (w.lib.music / ".mg_staging").exists()  # the sandbox is cleared on the way out


def test_direct_fallback_keeps_the_actual_file_extension(workers):
    w = workers
    def download(url, requested):
        actual = requested.with_suffix(".flac")
        actual.write_bytes(b"actual FLAC audio")
        return actual
    _run_direct(w, download)
    (ended,) = w.seen["ended"]
    assert ended.suffix == ".flac"
    assert ended.read_bytes() == b"actual FLAC audio"
    assert not (w.lib.music / ".mg_staging").exists()


def test_a_dropped_stream_cannot_touch_the_copy_already_in_the_library(workers):
    """The review's scenario: Add to an album folder that already holds the track,
    the stream drops halfway. The original used to be truncated and then deleted."""
    w = workers
    final_dir = w.lib.music / "Singles" / "Artist"
    final_dir.mkdir(parents=True)
    originals = [final_dir / "Title.mp3", final_dir / "Title.m4a"]
    for original in originals:
        original.write_bytes(b"the original, lovingly ripped")

    def download(url, path):
        path.write_bytes(b"half a song")
        raise Exception("stream dropped")

    _run_direct(w, download)

    assert all(o.read_bytes() == b"the original, lovingly ripped" for o in originals)
    assert sorted(p.name for p in final_dir.iterdir()) == ["Title.m4a", "Title.mp3"]
    assert w.seen["finished"] == [] and w.lib.binned == []
    assert any(u.get("status") == "failed" for u in w.seen["updates"])
    assert not (w.lib.music / ".mg_staging").exists()


def test_a_failed_direct_download_leaves_no_artist_folder_behind(workers):
    w = workers

    def download(url, path):
        raise Exception("nothing under this ISRC")

    _run_direct(w, download)

    assert not (w.lib.music / "Singles").exists()
    assert not (w.lib.music / ".mg_staging").exists()


def test_a_direct_track_that_fails_its_finish_leaves_the_library_untouched(workers):
    w = workers
    w.seen["finish_error"] = "Audio quality too low"

    _run_direct(w, lambda url, path: path.write_bytes(b"audio"))

    assert not (w.lib.music / "Singles").exists()
    assert not (w.lib.music / ".mg_staging").exists()
    assert any(u.get("error") == "Audio quality too low" for u in w.seen["updates"])


def _run_slskd(w, monkeypatch, delivered=b"audio"):
    def deliver(username, filename, dest_dir, size=None, should_stop=None):
        path = dest_dir / "02. Ignorance.flac"
        path.write_bytes(delivered)
        return path

    monkeypatch.setattr(downloads, "download_from_slskd", deliver)
    monkeypatch.setattr(downloads, "_load_track_job", lambda job_id, **k: w.new_job())
    monkeypatch.setattr(downloads, "read_artist_title", lambda path: (None, None))
    downloads.process_slskd_download(
        "job-1", "peer", r"Music\Paramore\Brand New Eyes\02. Ignorance.flac", "Paramore", "Ignorance",
        convert_audio=False, slskd_size=1234, skip_dupe_check=True,
    )


def test_the_soulseek_worker_hands_the_finish_the_file_in_staging(workers, monkeypatch):
    w = workers

    _run_slskd(w, monkeypatch)

    (staged, existed, dest_dir, stem) = w.seen["finished"][0]
    assert staged.parent == w.lib.music / ".mg_staging" / "job-1" and existed
    assert (dest_dir, stem) == (w.lib.music / "Singles" / "Paramore", "Ignorance")
    assert w.seen["ended"] == [w.lib.music / "Singles" / "Paramore" / "Ignorance.flac"]
    assert not (w.lib.music / ".mg_staging").exists()


def test_a_soulseek_track_that_fails_its_finish_leaves_no_folder_behind(workers, monkeypatch):
    w = workers
    w.seen["finish_error"] = "boom"

    _run_slskd(w, monkeypatch)

    assert not (w.lib.music / "Singles").exists()
    assert not (w.lib.music / ".mg_staging").exists()


def _run_cancelled_slskd(w, monkeypatch, deliver):
    """The Soulseek worker, with the job cancelled part-way through."""
    w.seen["notified"] = []
    monkeypatch.setattr(downloads, "send_notification", lambda **k: w.seen["notified"].append(k))
    monkeypatch.setattr(downloads, "_job_was_cancelled", lambda job_id: w.seen.get("cancelled", False))
    monkeypatch.setattr(downloads, "download_from_slskd", deliver)
    monkeypatch.setattr(downloads, "_load_track_job", lambda job_id, **k: w.new_job())
    monkeypatch.setattr(downloads, "read_artist_title", lambda _p: ("Paramore", "Ignorance"))
    downloads.process_slskd_download(
        "job-1", "peer", r"Music\Paramore\Brand New Eyes\02. Ignorance.flac", "Paramore", "Ignorance",
        convert_audio=False, slskd_size=1234, skip_dupe_check=True,
    )


def test_a_cancel_mid_transfer_stops_the_soulseek_worker_quietly(workers, monkeypatch):
    """No failure, no notification, no second peer: the job already says cancelled."""
    w = workers
    tries = []

    def deliver(username, filename, dest_dir, size=None, should_stop=None):
        tries.append(username)
        w.seen["cancelled"] = True
        assert should_stop(), "the worker must hand slskd a way to ask about the cancel"
        raise SlskdDownloadStopped("Cancelled")

    _run_cancelled_slskd(w, monkeypatch, deliver)

    assert tries == ["peer"]
    assert w.seen["finished"] == []
    assert not any(u.get("status") == "failed" for u in w.seen["updates"])
    assert w.seen["notified"] == []
    assert not (w.lib.music / ".mg_staging").exists()


def test_a_soulseek_file_that_lands_after_a_cancel_never_reaches_the_library(workers, monkeypatch):
    w = workers

    def deliver(username, filename, dest_dir, size=None, should_stop=None):
        path = dest_dir / "02. Ignorance.flac"
        path.write_bytes(b"audio")
        w.seen["cancelled"] = True
        return path

    _run_cancelled_slskd(w, monkeypatch, deliver)

    assert w.seen["finished"] == []
    assert w.seen["notified"] == []
    assert not (w.lib.music / "Singles").exists()
    assert not (w.lib.music / ".mg_staging").exists()


def _run_ytdlp(w, monkeypatch, download):
    info = {"title": "Paramore - Ignorance", "channel": "Paramore"}
    monkeypatch.setattr(downloads, "_load_track_job", lambda job_id, **k: w.new_job())
    monkeypatch.setattr(downloads, "run_ytdlp_with_retries",
                        lambda cmd, *a, **k: (subprocess.CompletedProcess(cmd, 0, json.dumps(info), ""), False))
    monkeypatch.setattr(downloads, "_run_ytdlp_with_retries", download)
    downloads.process_download("job-1", "abcdefghijk", convert_audio=False, skip_dupe_check=True,
                               allow_cross_source_fallback=False)


def test_the_ytdlp_worker_keeps_the_file_in_staging_until_the_finish_places_it(workers, monkeypatch):
    w = workers

    def download(cmd, *a, **k):
        output = Path(cmd[cmd.index("-o") + 1].replace("%(ext)s", "flac"))
        w.seen["downloaded_to"].append(output)
        output.write_bytes(b"audio")
        return subprocess.CompletedProcess(cmd, 0, "", ""), False

    _run_ytdlp(w, monkeypatch, download)

    (target,) = w.seen["downloaded_to"]
    assert target.parent == w.lib.music / ".mg_staging" / "job-1"
    (staged, existed, _dest, _stem) = w.seen["finished"][0]
    assert staged.parent == target.parent and existed
    assert w.seen["ended"] == [w.lib.music / "Singles" / "Paramore" / "Ignorance.flac"]
    assert not (w.lib.music / ".mg_staging").exists()


def test_a_failed_ytdlp_download_leaves_no_artist_folder_behind(workers, monkeypatch):
    w = workers
    _run_ytdlp(w, monkeypatch, lambda cmd, *a, **k: (subprocess.CompletedProcess(cmd, 1, "", "ERROR: Video unavailable"), False))

    assert not (w.lib.music / "Singles").exists()
    assert not (w.lib.music / ".mg_staging").exists()
    assert any(u.get("status") == "failed" for u in w.seen["updates"])


# ---------------------------------------------------------------------------
# Rejected tracks are binned where they would have lived
# ---------------------------------------------------------------------------

def test_a_duration_reject_is_binned_as_its_library_path(finish_env):
    env = finish_env
    env.mb["value"] = _fingerprint("Wonderwall")

    with pytest.raises(WrongRecording):
        env.run(duration_secs=1200.0)

    assert env.lib.binned_as == [env.lib.music / "Singles" / "Oasis" / "Wonderwall.flac"]


def test_an_unwanted_version_is_binned_as_its_library_path(finish_env):
    env = finish_env
    env.reject["keywords"] = "acoustic"
    env.mb["value"] = _fingerprint("Wonderwall (Acoustic)")

    with pytest.raises(UnwantedVersion) as rejected:
        env.run()

    # Named, like any single, by what MusicBrainz says it is.
    where = env.lib.music / "Singles" / "Oasis" / "Wonderwall (Acoustic).flac"
    assert env.lib.binned_as == [where]
    assert rejected.value.path == where  # the failed job's final_path, which Restore matches on


@pytest.fixture
def real_bin(monkeypatch, tmp_path):
    from core import utils
    music = tmp_path / "music"
    bin_dir = tmp_path / "data" / ".trash" / "_shared"
    music.mkdir()
    monkeypatch.setattr(utils, "get_trash_dir", lambda user_id=None: bin_dir)
    monkeypatch.setattr(utils, "get_setting",
                        lambda key, default="", user_id=None: str(music) if key == "music_dir" else default)
    monkeypatch.setattr(utils, "set_file_permissions", lambda *a, **k: None)
    from library import library_index
    moves = []
    monkeypatch.setattr(library_index, "move_file", lambda *a, **k: moves.append(a))
    return utils, music, bin_dir, moves


def test_a_staged_file_binned_as_its_library_path_restores_to_that_path(real_bin):
    utils, music, bin_dir, moves = real_bin
    staged = music / ".mg_staging" / "job-1" / "Wonderwall.opus"
    staged.parent.mkdir(parents=True)
    staged.write_bytes(b"live take")
    staged.with_suffix(".lrc").write_text("words")
    where = music / "Singles" / "Oasis" / "Wonderwall.opus"

    binned = utils.move_to_trash(staged, as_path=where)

    assert binned == bin_dir / "Singles" / "Oasis" / "Wonderwall.opus"
    assert binned.with_suffix(".lrc").read_text() == "words"
    assert not staged.exists() and not staged.with_suffix(".lrc").exists()
    assert moves == []  # it was never in the library, so the index has nothing to forget
    assert utils.trash_restore_target(binned) == where
    assert utils.restore_from_trash(binned) == where
    assert where.read_bytes() == b"live take"


def test_binning_as_a_path_numbers_a_taken_slot_and_prunes_the_real_source(real_bin):
    utils, music, bin_dir, _moves = real_bin
    where = music / "Singles" / "Oasis" / "Wonderwall.opus"
    for body in (b"first", b"second"):
        staged = music / ".mg_staging" / "job-1" / "Wonderwall.opus"
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_bytes(body)
        binned = utils.move_to_trash(staged, as_path=where)

    assert binned.name == "Wonderwall (2).opus"
    assert not (music / ".mg_staging").exists()  # the staging parents were tidied, not as_path's
    assert not (music / "Singles").exists()  # and nothing was made at the library path


def test_binning_as_a_path_outside_the_library_fails_safely(real_bin):
    utils, music, _bin, _moves = real_bin
    staged = music / ".mg_staging" / "job-1" / "a.opus"
    staged.parent.mkdir(parents=True)
    staged.write_bytes(b"x")

    assert utils.move_to_trash(staged, as_path=Path("/elsewhere/a.opus")) is None
    assert staged.exists()


def test_restoring_a_rejected_track_completes_its_failed_row(real_bin, monkeypatch):
    """The README promise: the failed job's final_path is the planned library path,
    and that is exactly what Restore hands to the reconcile."""
    import sqlite3
    from contextlib import contextmanager
    from routes import trash as trash_routes

    utils, music, bin_dir, _moves = real_bin
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    where = music / "Singles" / "Oasis" / "Wonderwall.opus"
    conn.execute("CREATE TABLE jobs (id TEXT, status TEXT, final_path TEXT, error TEXT, user_id TEXT, "
                 "artist TEXT, title TEXT, file_deleted INT, progress_stage TEXT, completed_at TEXT)")
    conn.execute("INSERT INTO jobs (id, status, final_path, user_id) VALUES ('j1', 'failed', ?, NULL)", (str(where),))

    @contextmanager
    def fake_db():
        yield conn
    monkeypatch.setattr(trash_routes, "db_conn", fake_db)
    staged = music / ".mg_staging" / "j1" / "Wonderwall.opus"
    staged.parent.mkdir(parents=True)
    staged.write_bytes(b"live take")
    binned = utils.move_to_trash(staged, as_path=where)
    restored = utils.restore_from_trash(binned)

    assert trash_routes._complete_restored_failed_job(restored, None, True, "Oasis", "Wonderwall") == "j1"
    assert conn.execute("SELECT status FROM jobs").fetchone()[0] == "completed"


# ---------------------------------------------------------------------------
# yt-dlp leftovers, for titles that look like glob patterns (GitLab #108)
# ---------------------------------------------------------------------------

def test_temp_leftovers_are_found_for_a_bracketed_title(tmp_path):
    """As a pattern, "Love [Live]" is "Love " plus one of L, i, v, e; escaped, it is itself."""
    from downloads.staging import _cleanup_temp_files
    leftover = tmp_path / "Love [Live].temp.webm"
    leftover.write_bytes(b"half a song")
    bystander = tmp_path / "Love L.temp.webm"
    bystander.write_bytes(b"somebody else's half")

    assert _cleanup_temp_files(tmp_path, "Love [Live]") == 1
    assert not leftover.exists()
    assert bystander.exists()
