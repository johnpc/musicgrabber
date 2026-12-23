"""An attachment is judged by what is in it, not by what its post says about it.

Real ffmpeg on real files, so what is tested is what runs.
"""

import shutil
import subprocess

import pytest

pytest.importorskip("mutagen")

from toolkit import audio_attachment  # noqa: E402
from toolkit.audio_attachment import check_attachment  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not available")


def _make(path, *codec, seconds=20, sound="sine=frequency=440:duration={}:sample_rate=48000"):
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i", sound.format(seconds),
                    *codec, str(path)], check=True)
    return path


def _refused(path, claimed=None):
    with pytest.raises(ValueError) as error:
        check_attachment(path, claimed)
    return str(error.value)


def _id3(payload: bytes, size: int = 0) -> bytes:
    return b"ID3\x04\x00\x00" + bytes([size >> 21 & 127, size >> 14 & 127, size >> 7 & 127, size & 127]) + bytes(size) + payload


@pytest.mark.parametrize("name, codec", [
    ("a.flac", []), ("a.mp3", []), ("a.m4a", []), ("a.wav", []), ("a.aiff", []), ("a.wv", []),
    ("a.opus", ["-c:a", "libopus"]), ("a.ogg", ["-c:a", "libvorbis"]), ("a.webm", ["-c:a", "libopus"]),
])
def test_real_music_is_welcome(tmp_path, name, codec):
    song = _make(tmp_path / name, *codec)
    assert check_attachment(song, 20) == song


@pytest.mark.parametrize("real, posted", [("a.flac", "a.mp3"), ("a.mp3", "a.m4a"), ("a.m4a", "a.mp3"), ("a.mp3", "a")])
def test_a_wrong_name_is_put_right(tmp_path, real, posted):
    wrong = _make(tmp_path / real).rename(tmp_path / posted)
    assert check_attachment(wrong, 20) == tmp_path / real
    assert [p.name for p in tmp_path.iterdir()] == [real]


def test_a_wrong_name_and_no_length_in_the_header(tmp_path):
    """The header is rewritten as what the file is, not as what it was called."""
    with (tmp_path / "a.m4a").open("wb") as out:
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=d=20", "-write_xing", "0", "-q:a", "2",
                        "-f", "mp3", "-"], check=True, stdout=out)
    assert check_attachment(tmp_path / "a.m4a", 20) == tmp_path / "a.mp3"
    assert audio_attachment._real_extension(tmp_path / "a.mp3") == ".mp3"


def test_a_refused_file_stays_where_the_caller_left_it(tmp_path):
    wrong = _make(tmp_path / "a.flac").rename(tmp_path / "a.mp3")
    assert "its post says" in _refused(wrong, 240)
    assert [p.name for p in tmp_path.iterdir()] == ["a.mp3"]


def test_it_does_not_overwrite_a_neighbour(tmp_path):
    wrong = _make(tmp_path / "a.flac").rename(tmp_path / "a.mp3")
    (tmp_path / "a.flac").write_bytes(b"mine")
    assert "already" in _refused(wrong)
    assert (tmp_path / "a.flac").read_bytes() == b"mine"


def test_cover_art_is_not_a_video(tmp_path):
    cover = tmp_path / "cover.jpg"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=red:s=64x64", "-frames:v", "1", str(cover)], check=True)
    song = _make(tmp_path / "plain.mp3")
    subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(song), "-i", str(cover), "-map", "0", "-map", "1", "-c", "copy",
                    "-disposition:v", "attached_pic", str(tmp_path / "a.mp3")], check=True)
    assert check_attachment(tmp_path / "a.mp3", 20) == tmp_path / "a.mp3"


def test_a_video_is_not_a_song(tmp_path):
    _make(tmp_path / "a.mp4", "-f", "lavfi", "-i", "testsrc=d=20:s=64x64", "-shortest")
    assert "video" in _refused(tmp_path / "a.mp4")


@pytest.mark.parametrize("content", [
    b"MZ" + bytes(2000), b"PK\x03\x04" + bytes(2000), b"%PDF-1.7\n" + bytes(2000), b"<!DOCTYPE html><html>", bytes(5000),
    b"#EXTM3U\n#EXTINF:10,\nhttp://127.0.0.1:1/a.ts\n", b"ffconcat version 1.0\nfile /etc/passwd\n",
    _id3(b"#EXTM3U\n#EXTINF:10,\nhttp://127.0.0.1:1/a.ts\n"), _id3(b"#EXTM3U\n#EXTINF:10,\n/etc/passwd\n", 3000),
    _id3(_id3(b"ffconcat version 1.0\nfile /etc/passwd\n")), _id3(b""), b"ID3",
])
def test_a_disguise_never_reaches_ffmpeg(tmp_path, monkeypatch, content):
    def opened(*_args, **_kwargs):
        pytest.fail("ffmpeg was given a file that is not audio")
    monkeypatch.setattr(audio_attachment, "ffprobe_json", opened)
    monkeypatch.setattr(audio_attachment, "verify_length", opened)
    (tmp_path / "song.mp3").write_bytes(content)
    assert "not a music file" in _refused(tmp_path / "song.mp3", 200)


def test_a_music_start_with_nothing_behind_it(tmp_path):
    (tmp_path / "a.flac").write_bytes(b"fLaC" + b"\x5a" * 5000)
    assert _refused(tmp_path / "a.flac")


def test_a_song_cut_short(tmp_path):
    song = _make(tmp_path / "a.flac", sound="anoisesrc=d={}:r=48000")
    song.write_bytes(song.read_bytes()[: song.stat().st_size // 2])
    assert "cut short" in _refused(song)


def test_the_length_must_be_near_what_the_post_says(tmp_path):
    song = _make(tmp_path / "a.mp3", seconds=30)
    assert _refused(song, 240) == "The attachment plays for 0:30, but its post says 4:00"
    assert "but its post says 0:05" in _refused(song, 5)
    for claimed in (None, 0, 31, 40):
        assert check_attachment(song, claimed) == song


def test_size_limits(tmp_path, monkeypatch):
    (tmp_path / "a.mp3").touch()
    assert "empty" in _refused(tmp_path / "a.mp3")
    song = _make(tmp_path / "b.mp3")
    monkeypatch.setattr(audio_attachment, "MAX_ATTACHMENT_BYTES", 1000)
    assert "too big" in _refused(song)


def test_a_missing_file(tmp_path):
    assert "could not be read" in _refused(tmp_path / "gone.mp3")
