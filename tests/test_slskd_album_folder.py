"""
Whole-album Soulseek folders.

An album searched track by track arrives as one peer's FLAC, another's MP3 and
a third's remaster, which Navidrome then splits into several albums. These
check that slskd.resolve_album_folder only offers a folder that is one peer's
complete copy of the record in one encoding, and turns down everything else.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from toolkit import slskd
from test_slskd_search import _FakeClient


TITLES = ["Airbag", "Paranoid Android", "Karma Police"]


def _file(path, *, ext="flac", bitrate=1000, length=280):
    return {
        "filename": path,
        "size": 30_000_000,
        "length": length,
        "isLocked": False,
        "bitRate": bitrate,
        "bitDepth": 16,
        "sampleRate": 44100,
        "extension": ext,
    }


def _peer(username, files, *, free_slot=True, speed=2_000_000):
    return {
        "username": username,
        "hasFreeUploadSlot": free_slot,
        "uploadSpeed": speed,
        "files": files,
    }


def _album(folder, ext="flac", bitrate=1000, titles=TITLES):
    return [
        _file(f"{folder}\\{n:02d} - {title}.{ext}", ext=ext, bitrate=bitrate)
        for n, title in enumerate(titles, 1)
    ]


@pytest.fixture
def slskd_album(monkeypatch):
    """A fake slskd that answers with whatever peers the test hands it."""
    monkeypatch.setattr(slskd, "slskd_enabled", lambda *a, **k: True)
    monkeypatch.setattr(slskd, "get_slskd_token", lambda: "token")
    monkeypatch.setattr(slskd, "get_setting", lambda *a, **k: "http://slskd.test")
    monkeypatch.setattr(slskd.time, "sleep", lambda _s: None)
    monkeypatch.setattr(slskd, "SLSKD_REQUIRE_FREE_SLOT", False)

    def _install(responses):
        monkeypatch.setattr(slskd.httpx, "Client", lambda **_kw: _FakeClient(responses))

    return _install


def test_a_complete_lossless_folder_supplies_every_track(slskd_album):
    folder = "Music\\Radiohead\\OK Computer (1997) [FLAC]"
    extras = [_file(f"{folder}\\13 - Lucky (Live).flac")]
    slskd_album([_peer("generous_stranger", _album(folder) + extras)])

    picks, lossless = slskd.resolve_album_folder("Radiohead", "OK Computer", TITLES)

    assert lossless is True
    assert sorted(picks) == [0, 1, 2]
    assert {p["slskd_username"] for p in picks.values()} == {"generous_stranger"}
    assert picks[1]["slskd_filename"].endswith("02 - Paranoid Android.flac")
    assert picks[1]["source"] == "soulseek"
    assert picks[1]["video_id"].startswith("slskd_")
    assert picks[1]["source_url"].startswith("soulseek://generous_stranger/")


def test_a_folder_one_track_short_supplies_the_rest(slskd_album):
    """The missing one is left to the track-by-track search. On Deep & Chilled
    Euphoria the only lossless rip was one title short, and was passed over."""
    folder = "Radiohead\\OK Computer"
    slskd_album([_peer("nearly_a_record", _album(folder, titles=TITLES[:2]))])

    picks, lossless = slskd.resolve_album_folder("Radiohead", "OK Computer", TITLES)

    assert sorted(picks) == [0, 1] and lossless is True


def test_a_folder_two_tracks_short_is_not_offered(slskd_album):
    folder = "Radiohead\\OK Computer"
    slskd_album([_peer("half_a_record", _album(folder, titles=TITLES[:1]))])

    assert slskd.resolve_album_folder("Radiohead", "OK Computer", TITLES) is None


def test_a_two_track_record_has_no_track_to_spare(slskd_album):
    slskd_album([_peer("half_a_single", _album("Radiohead\\OK Computer", titles=TITLES[:1]))])

    assert slskd.resolve_album_folder("Radiohead", "OK Computer", TITLES[:2]) is None


def test_a_complete_folder_beats_one_a_track_short(slskd_album):
    slskd_album([
        _peer("nearly", _album("Radiohead\\OK Computer", titles=TITLES[:2]), speed=50_000_000),
        _peer("complete", _album("Radiohead\\OK Computer"), speed=200_000),
    ])

    picks, _lossless = slskd.resolve_album_folder("Radiohead", "OK Computer", TITLES)

    assert {p["slskd_username"] for p in picks.values()} == {"complete"}


def test_bracketed_format_tags_do_not_hide_the_album(slskd_album):
    folder = "Rock\\Radiohead\\Radiohead - 1997 - OK Computer [16-44]"
    slskd_album([_peer("tidy_tagger", _album(folder))])

    picks, _lossless = slskd.resolve_album_folder("Radiohead", "OK Computer", TITLES)

    assert len(picks) == 3


def test_a_live_album_with_plain_track_names_is_not_the_studio_one(slskd_album):
    slskd_album([_peer("taper", _album("Radiohead\\OK Computer (Live)"))])

    assert slskd.resolve_album_folder("Radiohead", "OK Computer", TITLES) is None


def test_a_mixed_encoding_folder_is_not_offered(slskd_album):
    folder = "Radiohead\\OK Computer"
    files = _album(folder, titles=TITLES[:2]) + _album(
        folder, ext="mp3", bitrate=320, titles=TITLES[2:]
    )
    slskd_album([_peer("magpie", files)])

    assert slskd.resolve_album_folder("Radiohead", "OK Computer", TITLES) is None


def test_an_mp3_320_folder_counts_but_says_it_is_not_lossless(slskd_album):
    slskd_album([_peer("mp3_hoarder", _album("Radiohead\\OK Computer", ext="mp3", bitrate=320))])

    picks, lossless = slskd.resolve_album_folder("Radiohead", "OK Computer", TITLES)

    assert lossless is False
    assert len(picks) == 3


def test_a_lower_bitrate_mp3_folder_is_not_offered(slskd_album):
    slskd_album([_peer("dialup_era", _album("Radiohead\\OK Computer", ext="mp3", bitrate=192))])

    assert slskd.resolve_album_folder("Radiohead", "OK Computer", TITLES) is None


def test_lossless_beats_a_faster_mp3_peer(slskd_album):
    slskd_album([
        _peer("mp3_rocket", _album("Radiohead\\OK Computer", ext="mp3", bitrate=320), speed=50_000_000),
        _peer("flac_tortoise", _album("Radiohead\\OK Computer"), speed=200_000),
    ])

    picks, lossless = slskd.resolve_album_folder("Radiohead", "OK Computer", TITLES)

    assert lossless is True
    assert {p["slskd_username"] for p in picks.values()} == {"flac_tortoise"}


def test_disc_subfolders_count_as_one_album(slskd_album):
    root = "Radiohead\\OK Computer"
    files = _album(f"{root}\\CD1", titles=TITLES[:2]) + _album(f"{root}\\CD2", titles=TITLES[2:])
    slskd_album([_peer("box_set_owner", files)])

    picks, _lossless = slskd.resolve_album_folder("Radiohead", "OK Computer", TITLES)

    assert len(picks) == 3


@pytest.mark.parametrize("disc1,disc2", [
    ("Deep & Chilled Euphoria, Disc 1", "Deep & Chilled Euphoria, Disc 2"),
    ("Deep   Chilled Euphoria (CD1)", "Deep   Chilled Euphoria (CD2)"),
    ("Deep & Chilled Euphoria - CD 1", "Deep & Chilled Euphoria - CD 2"),
])
def test_sibling_disc_folders_count_as_one_album(slskd_album, disc1, disc2):
    """Seen on Soulseek for Deep & Chilled Euphoria, 2026-10-24."""
    titles = ["Melt", "Blind Visions", "Baja", "My Weakness"]
    root = "Music\\Euphoria"
    files = (_album(f"{root}\\{disc1}", titles=titles[:2]) + _album(f"{root}\\{disc2}", titles=titles[2:]))
    slskd_album([_peer("two_disc_sharer", files)])

    picks, _lossless = slskd.resolve_album_folder("Red Jerry", "Deep & Chilled Euphoria", titles, various=True)

    assert sorted(picks) == [0, 1, 2, 3]


def test_a_name_ending_in_cd_and_a_digit_is_not_a_disc():
    assert slskd._album_folder_key("u", "Music\\ABCD1\\01 - One.flac") == ("u", "Music", "ABCD1")
    assert slskd._album_folder_key("u", "Music\\Album CD1\\01 - One.flac") == ("u", "Music", "album")


def test_volumes_are_separate_albums_not_discs(slskd_album):
    titles = ["One", "Two", "Three", "Four"]
    files = (_album("Music\\Now That's What I Call Music Vol 1", titles=titles[:2])
             + _album("Music\\Now That's What I Call Music Vol 2", titles=titles[2:]))
    slskd_album([_peer("compiler", files)])

    assert slskd.resolve_album_folder("Various Artists", "Now That's What I Call Music", titles, various=True) is None


def test_a_live_take_does_not_stand_in_for_the_studio_track(slskd_album):
    folder = "Radiohead\\OK Computer"
    files = _album(folder, titles=["Airbag", "Paranoid Android (Live)", "Karma Police"])
    slskd_album([_peer("bootlegger", files)])

    picks, _lossless = slskd.resolve_album_folder("Radiohead", "OK Computer", TITLES)

    assert sorted(picks) == [0, 2], "the live take is left for the track-by-track search to replace"


def test_another_album_with_the_same_songs_is_not_this_one(slskd_album):
    slskd_album([_peer("compiler", _album("Radiohead\\The Best Of"))])

    assert slskd.resolve_album_folder("Radiohead", "OK Computer", TITLES) is None


def test_someone_elses_album_of_the_same_name_is_not_this_one(slskd_album):
    slskd_album([_peer("namesake", _album("Coverband\\OK Computer"))])

    assert slskd.resolve_album_folder("Radiohead", "OK Computer", TITLES) is None


def test_soulseek_switched_off_never_searches(monkeypatch):
    monkeypatch.setattr(slskd, "slskd_enabled", lambda *a, **k: False)
    monkeypatch.setattr(
        slskd, "_run_slskd_search",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("searched a disabled source")),
    )

    assert slskd.resolve_album_folder("Radiohead", "OK Computer", TITLES) is None


def test_a_compilations_folder_goes_by_va_and_each_file_by_its_own_artist(slskd_album, monkeypatch):
    """Found on Soulseek for Deep & Chilled Euphoria, which MusicBrainz
    credits to Red Jerry: the folder is VA's, every file somebody else's."""
    titles = ["Melt", "Jabberwock (chillout mix)"]
    folder = "Music\\VA - [2001] Deep & Chilled Euphoria"
    slskd_album([_peer("trancefan", [
        _file(f"{folder}\\104 - Leftfield - Melt.flac"),
        _file(f"{folder}\\108 - Solarstone - Jabberwock (chillout mix).flac"),
    ])])
    asked = []
    real_search = slskd._run_slskd_search
    monkeypatch.setattr(slskd, "_run_slskd_search", lambda query, timeout: asked.append(query) or real_search(query, timeout))

    assert slskd.resolve_album_folder("Red Jerry", "Deep & Chilled Euphoria", titles) is None
    picks, lossless = slskd.resolve_album_folder("Red Jerry", "Deep & Chilled Euphoria", titles, various=True)

    assert sorted(picks) == [0, 1] and lossless
    assert asked == ["Red Jerry Deep & Chilled Euphoria", "Deep & Chilled Euphoria"]


def test_a_folder_is_looked_for_under_the_albums_other_name_when_the_first_finds_none(monkeypatch):
    from sources import soulseek
    asked = []

    def folder(artist, album_title, titles, various=False):
        asked.append(album_title)
        return ({0: {"title": "Pocket Calculator"}}, True) if album_title == "Computer World" else None
    monkeypatch.setattr(soulseek, "resolve_album_folder", folder)

    found = soulseek._resolve_album("Kraftwerk", "Computerwelt", ["Pocket Calculator"], other_titles=("Computer World",))

    assert asked == ["Computerwelt", "Computer World"]
    assert found == {0: {"title": "Pocket Calculator"}}
    asked.clear()
    soulseek._resolve_album("Kraftwerk", "Computer World", ["Pocket Calculator"], other_titles=("Computerwelt",))
    assert asked == ["Computer World"], "found first time, so not asked again"


@pytest.mark.parametrize("ext,label", [("wv", "WavPack"), ("ape", "APE"), ("aiff", "AIFF"), ("wav", "WAV")])
def test_other_lossless_formats_make_a_lossless_folder(slskd_album, ext, label):
    """Each becomes FLAC on arrival, so a folder of them is as good as a FLAC one."""
    slskd_album([_peer("audiophile", _album("Radiohead\\OK Computer", ext=ext))])

    picks, lossless = slskd.resolve_album_folder("Radiohead", "OK Computer", TITLES)

    assert lossless is True and len(picks) == 3
    assert picks[0]["quality"] == label


def _vinyl(folder, titles=TITLES):
    """Side-numbered, as vinyl rips are: A1., A2., then over to B1."""
    return [
        _file(f"{folder}\\{side}{n}. {title}.flac", bitrate=2304)
        for (side, n), title in zip([("A", 1), ("A", 2), ("B", 1), ("B", 2)], titles)
    ]


def test_a_side_numbered_vinyl_folder_supplies_every_track(slskd_album):
    """Before #10 "A1. Airbag" scored nothing against "Airbag" and no vinyl folder was ever picked."""
    folder = "Vinyl\\Radiohead\\OK Computer (1997) [24-96 LP]"
    slskd_album([_peer("crate_digger", _vinyl(folder))])

    picks, lossless = slskd.resolve_album_folder("Radiohead", "OK Computer", TITLES)

    assert lossless is True
    assert sorted(picks) == [0, 1, 2]
    assert picks[2]["slskd_filename"].endswith("B1. Karma Police.flac")
    assert picks[2]["title"] == "Karma Police"


def test_a_vinyl_folder_competes_on_equal_terms(slskd_album):
    """No points for being vinyl, none taken off: the usual rules pick between a rip from
    the record and one from the CD. Here the vinyl peer has the free slot."""
    slskd_album([
        _peer("cd_ripper", _album("Radiohead\\OK Computer"), free_slot=False),
        _peer("crate_digger", _vinyl("Radiohead\\OK Computer [LP]")),
    ])

    picks, _lossless = slskd.resolve_album_folder("Radiohead", "OK Computer", TITLES)

    assert {p["slskd_username"] for p in picks.values()} == {"crate_digger"}


def test_a_run_together_disc_and_track_folder_supplies_every_track(slskd_album):
    files = [_file(f"Radiohead\\OK Computer\\01{n:02d} {title}.flac") for n, title in enumerate(TITLES, 1)]
    slskd_album([_peer("box_set_owner", files)])

    picks, _lossless = slskd.resolve_album_folder("Radiohead", "OK Computer", TITLES)

    assert sorted(picks) == [0, 1, 2]
