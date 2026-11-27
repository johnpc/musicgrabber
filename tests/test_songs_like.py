"""Songs like this one: the shape owned_mix() promises the Native player.

Stage 1 stub: these pin the contract (seed first, artist rules, reserve,
signals), not the quality of the picks, which arrives with the sound analysis.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from library import songs_like


def _row(rel, artist, title="Song"):
    return {
        "relative_path": rel, "artist": artist, "title": title, "album": "A",
        "artist_key": artist.casefold(), "duration": 200.0, "codec": "flac",
        "bitrate_kbps": 900, "size_bytes": 1000, "mtime_ns": 1,
    }


@pytest.fixture
def library(monkeypatch):
    rows = [_row("seed.flac", "Nine Inch Nails", "Hurt")]
    rows += [_row(f"nin{i}.flac", "Nine Inch Nails", f"N{i}") for i in range(5)]
    for a in range(30):
        rows += [_row(f"a{a}-{i}.flac", f"Artist {a}", f"T{i}") for i in range(4)]
    monkeypatch.setattr(songs_like.library_index, "indexed_files", lambda root: rows)
    monkeypatch.setattr(songs_like, "_music_root", lambda user_id: "/music")
    return rows


def test_seed_first_and_sizes(library):
    mix = songs_like.owned_mix(None, "seed.flac")
    assert mix["owned"][0]["path"] == "seed.flac"
    assert len(mix["owned"]) == 25 - 8
    assert mix["reserve"]
    assert mix["signals"] in {"full", "basic", "tags"}
    for track in mix["owned"] + mix["reserve"]:
        assert {"path", "artist", "title", "rev", "reasons", "confidence"} <= set(track)


def test_artist_rules(library):
    mix = songs_like.owned_mix(None, "seed.flac")
    everything = mix["owned"] + mix["reserve"]
    counts = {}
    for track in everything:
        counts[track["artist"]] = counts.get(track["artist"], 0) + 1
    assert max(counts.values()) <= songs_like.MAX_PER_ARTIST
    artists = [t["artist"] for t in mix["owned"]]
    assert all(a != b for a, b in zip(artists[1:], artists[2:]))


def test_stable_for_the_same_seed(library):
    assert songs_like.owned_mix(None, "seed.flac") == songs_like.owned_mix(None, "seed.flac")


def test_unknown_seed_or_no_index(library, monkeypatch):
    assert songs_like.owned_mix(None, "missing.flac") is None
    monkeypatch.setattr(songs_like.library_index, "indexed_files", lambda root: None)
    assert songs_like.owned_mix(None, "seed.flac") is None


def test_new_candidates_stub_is_empty(library):
    assert songs_like.new_candidates(None, "seed.flac", {}) == []
