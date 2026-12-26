"""Lyric search: the .lrc index, the query builder, and the song suggestions.

Every lyric and video title in here is invented. The real thing is somebody's
copyright, and the machinery does not care what the words are.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from mutagen.flac import FLAC
from mutagen.id3 import ID3, USLT

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from library import library_index, lyrics_index
from search import lyric_suggestions


# ---------------------------------------------------------------------------
# LRC stripping
# ---------------------------------------------------------------------------

def test_strip_lrc_drops_timestamps_tags_and_word_stamps():
    raw = (
        "﻿[ar:The Imaginary Band]\n"
        "[ti:Kettle Song]\n"
        "[length: 03:30]\n"
        "[offset:+300]\n"
        "[00:12.34]the kettle sings of distant trams\n"
        "[00:15.00][01:45.50]a biscuit waits in <00:16.10>silence\n"
        "\n"
        "[00:20.00]   \n"
        "[00:22.5]and the   toaster    knows\n"
    )

    assert lyrics_index.strip_lrc(raw) == (
        "the kettle sings of distant trams\n"
        "a biscuit waits in silence\n"
        "and the toaster knows"
    )


def test_strip_lrc_keeps_plain_unsynced_lyrics_and_survives_nothing():
    assert lyrics_index.strip_lrc("one line\nanother line") == "one line\nanother line"
    assert lyrics_index.strip_lrc("") == ""
    assert lyrics_index.strip_lrc(None) == ""


# ---------------------------------------------------------------------------
# Building FTS5 queries from awkward words
# ---------------------------------------------------------------------------

def test_words_keep_only_letters_and_digits_folded():
    assert lyrics_index.words('The "KETTLE" sings* of Café_trams: NEAR(1)') == [
        "the", "kettle", "sings", "of", "cafe", "trams", "near", "1",
    ]
    assert lyrics_index.words("\U0001F3B5 \U0001F3B5") == []
    assert lyrics_index.words("a b c d e f g h i j k l m n", limit=3) == ["a", "b", "c"]


def test_match_queries_are_a_quoted_phrase_then_a_quoted_near():
    phrase, near = lyrics_index.match_queries(["kettle", "sings", "trams"])

    assert phrase == '"kettle sings trams"'
    assert near == 'NEAR("kettle" "sings" "trams", 9)'
    assert lyrics_index.match_queries(["kettle"]) == ['"kettle"']
    assert lyrics_index.match_queries([]) == []


# ---------------------------------------------------------------------------
# The index itself, on a throwaway database and a throwaway library
# ---------------------------------------------------------------------------

@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(library_index, "LIBRARY_INDEX_DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(lyrics_index, "REFRESH_PAUSE_SECONDS", 0)
    library_index.reset_for_tests()
    lyrics_index.reset_for_tests()
    root = tmp_path / "music"
    root.mkdir()
    yield root
    library_index.reset_for_tests()
    lyrics_index.reset_for_tests()


def _song(root, name, lrc=None, tick=1_700_000_000):
    audio = root / f"{name}.flac"
    audio.write_bytes(b"audio")
    if lrc is not None:
        _lrc(root, name, lrc, tick)


def _lrc(root, name, text, tick):
    path = root / f"{name}.lrc"
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(tick * 10**9, tick * 10**9))


def _scan(root):
    library_index.reconcile(root, probe=lambda path: {
        "artist": "The Imaginary Band", "title": Path(path).stem, "codec": "flac", "duration": 200,
    })


def _titles(hits):
    return sorted(h["title"] for h in hits)


def test_refresh_then_search_finds_the_line_and_shows_it(lib):
    _song(lib, "Kettle Song", "[00:01.00]hello there\n[00:05.00]the kettle sings of distant trams\n[00:09.00]goodbye")
    _song(lib, "Silent One")
    _scan(lib)

    summary = lyrics_index.refresh(lib)
    hits = lyrics_index.search(lib, "kettle sings of distant trams")

    assert summary["read"] == 1 and summary["checked"] == 2
    assert _titles(hits) == ["Kettle Song"]
    assert hits[0]["lyric_line"] == "the kettle sings of distant trams"
    assert hits[0]["path"] == "Kettle Song.flac" and hits[0]["artist"] == "The Imaginary Band"


@pytest.mark.parametrize("extension", ["flac", "mp3"])
def test_embedded_lyrics_and_sidecar_are_both_searchable_and_refresh_on_edit(lib, extension):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg needed to generate a tagged audio fixture")
    audio = lib / f"Kettle Song.{extension}"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc", "-t", "0.2",
         "-metadata", "title=Kettle Song", str(audio)],
        check=True, capture_output=True, timeout=15,
    )
    embedded = "[00:02.00]the kettle sings of distant trams"
    if extension == "flac":
        tags = FLAC(audio)
        tags["LYRICS"] = embedded
    else:
        tags = ID3(audio)
        tags.add(USLT(encoding=3, lang="eng", desc="", text=embedded))
    tags.save()
    library_index.reconcile(lib)
    lyrics_index.refresh(lib)
    hits = lyrics_index.search(lib, "kettle sings of distant trams")
    assert [hit["lyric_line"] for hit in hits] == ["the kettle sings of distant trams"]
    assert lyrics_index.refresh(lib)["unchanged"] == 1

    _lrc(lib, "Kettle Song", "a biscuit waits in silence", tick=1_700_000_000)
    lyrics_index.refresh(lib)
    assert _titles(lyrics_index.search(lib, "biscuit waits in silence")) == ["Kettle Song"]
    assert _titles(lyrics_index.search(lib, "kettle sings of distant trams")) == ["Kettle Song"]

    if extension == "flac":
        del tags["LYRICS"]
    else:
        tags.delall("USLT")
    tags.save()
    library_index.reconcile(lib)
    lyrics_index.refresh(lib)
    assert lyrics_index.search(lib, "kettle sings of distant trams") == []
    assert _titles(lyrics_index.search(lib, "biscuit waits in silence")) == ["Kettle Song"]


def test_a_misremembered_line_falls_back_to_near(lib):
    _song(lib, "Kettle Song", "[00:05.00]the kettle sings of very distant trams")
    _scan(lib)
    lyrics_index.refresh(lib)

    assert lyrics_index.search(lib, "kettle sings of trams") != []


def test_awkward_input_is_data_not_syntax(lib):
    _song(lib, "Kettle Song", "[00:05.00]the kettle sings of distant trams")
    _scan(lib)
    lyrics_index.refresh(lib)

    for awkward in (
        '"kettle', "kettle* sings*", "NEAR(kettle sings, 1)", "kettle AND OR NOT sings", "col:kettle sings",
        "kettle \U0001F3B5 sings", "(((", "kettle) OR (sings", "kettle ^ sings -trams",
    ):
        assert isinstance(lyrics_index.search(lib, awkward), list), awkward
    assert lyrics_index.search(lib, "\U0001F3B5\U0001F3B5") == []
    assert lyrics_index.search(lib, "kettle sings of distant trams")


def test_search_is_none_before_the_library_index_is_ready(lib):
    _song(lib, "Kettle Song", "[00:05.00]the kettle sings of distant trams")

    assert lyrics_index.search(lib, "kettle sings of trams") is None
    assert lyrics_index.refresh(lib) is None


def test_refresh_reads_only_what_changed_and_picks_up_edits_and_deletions(lib, monkeypatch):
    _song(lib, "One", "[00:01.00]the kettle sings of distant trams", tick=1_700_000_000)
    _song(lib, "Two", "[00:01.00]a biscuit waits in silence", tick=1_700_000_000)
    _song(lib, "Three", "[00:01.00]the toaster knows everything", tick=1_700_000_000)
    _scan(lib)
    assert lyrics_index.refresh(lib)["read"] == 3

    reads = []
    real_read = lyrics_index._read_lrc
    monkeypatch.setattr(lyrics_index, "_read_lrc", lambda path: reads.append(path) or real_read(path))

    assert lyrics_index.refresh(lib)["unchanged"] == 3 and reads == []

    _lrc(lib, "One", "[00:01.00]the umbrella dreams of lighthouses", tick=1_700_000_500)  # changed
    (lib / "Two.lrc").unlink()                                                             # deleted
    (lib / "Three.flac").unlink()                                                          # audio gone
    _scan(lib)
    summary = lyrics_index.refresh(lib)

    assert summary["read"] == 1 and summary["removed"] == 2
    assert [Path(p).name for p in reads] == ["One.lrc"]
    assert lyrics_index.search(lib, "kettle sings of distant trams") == []
    assert lyrics_index.search(lib, "a biscuit waits in silence") == []
    assert lyrics_index.search(lib, "toaster knows everything") == []
    assert _titles(lyrics_index.search(lib, "umbrella dreams of lighthouses")) == ["One"]


def test_refresh_ignores_symlinks_and_giant_files(lib, monkeypatch):
    _song(lib, "Linked")
    _song(lib, "Giant", "[00:01.00]the kettle sings of distant trams")
    secret = lib.parent / "secret.lrc"
    secret.write_text("[00:01.00]a biscuit waits in silence", encoding="utf-8")
    (lib / "Linked.lrc").symlink_to(secret)
    monkeypatch.setattr(lyrics_index, "MAX_LRC_BYTES", 10)
    _scan(lib)

    summary = lyrics_index.refresh(lib)

    assert summary["read"] == 0
    assert lyrics_index.search(lib, "a biscuit waits in silence") == []


def test_a_refresh_asked_for_during_a_refresh_runs_again_afterwards(lib, monkeypatch):
    _song(lib, "One", "[00:01.00]the kettle sings of distant trams")
    _scan(lib)
    passes = []
    real_once = lyrics_index._refresh_once

    def once(root):
        passes.append(root)
        if len(passes) == 1:
            assert lyrics_index.refresh(root) is None  # asked mid-pass: noted, not run alongside
        return real_once(root)

    monkeypatch.setattr(lyrics_index, "_refresh_once", once)

    lyrics_index.refresh(lib)

    assert len(passes) == 2


def test_refresh_declines_when_the_library_is_not_the_library_it_was(lib, monkeypatch):
    _song(lib, "One", "[00:01.00]the kettle sings of distant trams")
    _scan(lib)
    monkeypatch.setattr(lyrics_index, "library_problem", lambda: {"path": str(lib)})

    assert lyrics_index.refresh(lib) is None


def test_the_index_tells_listeners_when_a_pass_finishes_cleanly(lib, monkeypatch):
    told = []
    monkeypatch.setattr(library_index, "_pass_listeners", [])
    library_index.add_pass_listener(told.append)
    library_index.add_pass_listener(told.append)  # twice is once

    _scan(lib)
    library_index.reconcile(lib / "not-here")

    assert told == [str(lib)]
