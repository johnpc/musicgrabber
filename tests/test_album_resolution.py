"""
Unit tests for monochrome.resolve_album_tracks.

Fast, no-network tests: the Apple calls and the tracks API ISRC lookup are mocked,
so nothing leaves the building.

The bug that prompted all this: RAYE released two albums four years apart, both
ending on a track called "Fin.". Resolving tracks one at a time, a free-text
search had nothing to tell them apart, cheerfully picked the wrong one, filed it
under the right album and reported success. Matching the album as a whole is the
fix, so most of what follows is about proving that a track can only ever come
from the release we actually asked for.
"""

import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _import_monochrome_or_skip():
    try:
        from sources import monochrome
    except ModuleNotFoundError as exc:
        pytest.skip(f"monochrome module dependencies unavailable: {exc.name}")
    return monochrome


# The two real albums involved, trimmed to what the matcher actually reads.
_BLUES_ID = 393727427
_HOPE_ID = 945900541

_BLUES_TRACKS = [
    (2097719517, "Introduction.", "QMDA62229898"),
    (2097719547, "Black Mascara.", "QM6P42216966"),
    (2097719657, "Fin.", "QMDA62229989"),
]
_HOPE_TRACKS = [
    (3917435421, "Intro: Girl Under The Grey Cloud.", "QM4TW2634480"),
    (3917435471, "Click Clack Symphony. (feat. Hans Zimmer)", "QM4TW2634504"),
    (3917435581, "Fin.", "QM4TW2634563"),
]


def _songs(tracks):
    return [{"id": str(tid), "title": title, "artist": "RAYE", "isrc": isrc, "duration": 200,
             "cover": None, "explicit": None} for tid, title, isrc in tracks]


class _FakeApple:
    """Apple's album search and tracklists, from canned (id, title, artist, count) rows."""

    def __init__(self, albums, tracks, explicit=None):
        self.albums, self.tracks, self.explicit, self.asked = albums, tracks, explicit or {}, []

    def search_albums(self, term, limit):
        self.asked.append(term)
        return [{"id": str(aid), "title": title, "artist": artist, "track_count": count,
                 "explicit": self.explicit.get(aid), "cover": "https://cover.test/big.jpg"}
                for aid, title, artist, count in self.albums]

    def album_tracks(self, album_id):
        return _songs(self.tracks[int(album_id)])


def _blues_and_hope():
    """Both RAYE albums wired up, so a mismatch has somewhere wrong to go."""
    albums = [
        (_BLUES_ID, "My 21st Century Blues", "RAYE", 15),
        (_HOPE_ID, "THIS MUSIC MAY CONTAIN HOPE.", "RAYE", 17),
    ]
    return _FakeApple(albums, {_BLUES_ID: _BLUES_TRACKS, _HOPE_ID: _HOPE_TRACKS})


def _patched(monochrome, apple, lookup=(None, True)):
    """Patch the network edges. Default tracks API answer is 'lookup unavailable'."""
    return (
        patch.multiple(monochrome.apple_catalogue, search_albums=apple.search_albums, album_tracks=apple.album_tracks),
        patch.object(monochrome, "_tracks_isrc_lookup", return_value=lookup),
        patch.object(monochrome, "monochrome_enabled", return_value=True),
    )


def _run(monochrome, artist, album, titles, apple, lookup=(None, True)):
    p1, p2, p3 = _patched(monochrome, apple, lookup)
    with p1, p2, p3:
        return monochrome.resolve_album_tracks(artist, album, titles)


# ---------------------------------------------------------------------------
# The headline bug
# ---------------------------------------------------------------------------

def test_same_title_on_two_albums_resolves_to_the_album_asked_for():
    """The whole point: "Fin." must come off the record you asked for."""
    monochrome = _import_monochrome_or_skip()
    titles = ["Introduction.", "Black Mascara.", "Fin."]

    resolved = _run(monochrome, "RAYE", "My 21st Century Blues", titles, _blues_and_hope())

    assert len(resolved) == 3
    # The 2023 "Fin.", not the 2025 one that used to win on free-text score.
    assert "isrc=QMDA62229989" in resolved[2]["source_url"]
    assert "QM4TW2634563" not in resolved[2]["source_url"]
    assert str(_BLUES_TRACKS[2][0]) in resolved[2]["source_url"]


def test_the_other_album_gets_its_own_fin():
    """Same query, other album: the answer must flip, or nothing was pinned."""
    monochrome = _import_monochrome_or_skip()
    titles = ["Intro: Girl Under the Grey Cloud.", "Click Clack Symphony.", "Fin."]

    resolved = _run(monochrome, "RAYE", "THIS MUSIC MAY CONTAIN HOPE.", titles, _blues_and_hope())

    assert len(resolved) == 3
    assert "isrc=QM4TW2634563" in resolved[2]["source_url"]


# ---------------------------------------------------------------------------
# Title matching
# ---------------------------------------------------------------------------

def test_feature_credits_and_case_do_not_block_a_match():
    """MusicBrainz says "Click Clack Symphony.", a catalogue bolts a feat. on the end."""
    monochrome = _import_monochrome_or_skip()

    resolved = _run(monochrome, "RAYE", "this music may contain hope",
                    ["CLICK CLACK SYMPHONY."], _blues_and_hope())

    assert len(resolved) == 1
    assert "isrc=QM4TW2634504" in resolved[0]["source_url"]


def test_unmatched_titles_are_left_for_the_per_track_fallback():
    """A partial answer is fine; the caller has a fallback waiting."""
    monochrome = _import_monochrome_or_skip()
    titles = ["Introduction.", "A Track That Is Not On This Album", "Fin."]

    resolved = _run(monochrome, "RAYE", "My 21st Century Blues", titles, _blues_and_hope())

    assert sorted(resolved) == [0, 2]  # index 1 falls through, as it should


def _one_album(name, titles):
    return _FakeApple([(7, name, "Act", len(titles))],
                      {7: [(100 + n, title, f"GBAAA00000{n:02d}") for n, title in enumerate(titles)]})


def _paired(name, wanted, offered):
    """{wanted title: the album's title it was paired with}"""
    monochrome = _import_monochrome_or_skip()
    found = _run(monochrome, "Act", name, wanted, _one_album(name, offered))
    return {wanted[n]: result["title"] for n, result in found.items()}


@pytest.mark.parametrize("wanted,offered", [
    ("The Fear (acoustic session)", "The Fear"),
    ("Not Fair (Style of Eye remix)", "Not Fair"),
    ("22 (demo)", "22"),
    ("Him (reprise)", "Him"),
    ("Him (Maida Vale session)", "Him"),
    ("Chinese (Part 2)", "Chinese"),
    # Nobody could list them all, so anything not known to be harmless is refused.
    ("1 Ghosts I (multitrack)", "1 Ghosts I"),
    ("Don't Bother (Jrsnchz radio mix)", "Don't Bother"),
    ("Runaway (11-09 version)", "Runaway"),
    ("Papercut (Japan edit)", "Papercut"),
    ("Him (outtake)", "Him"),
    ("Him (Armed mix)", "Him (Armed Club Mix)"),
    ("Him (Style of Eye remix)", "Him (Remix)"),
    ("Him (Spanish version)", "Him"),
    ("Him (commentary)", "Him"),
    ("The Fear", "The Fear (Acoustic)"),
    ("The Fear", "The Fear - Live"),
    ("22 (live)", "22 (Style of Eye Remix)"),
])
def test_another_version_of_a_song_is_not_the_song(wanted, offered):
    """Filling a special edition's extras took the standard album's songs for
    them, and would have filed "The Fear" as "The Fear (acoustic session)"."""
    others = ["Everyone's at It", "Back to the Start", "Never Gonna Happen"]
    assert _paired("Album", [wanted, *others], [offered, *others]) == {t: t for t in others}


@pytest.mark.parametrize("wanted,offered", [
    ("The Fear (acoustic session)", "The Fear (Acoustic)"),
    ("The Fear", "The Fear (Radio Edit)"),
    ("The Fear", "The Fear (feat. Somebody)"),
    ("The Fear", "The Fear (2009 Remaster)"),
    ("The Count (aka Herve)", "The Count"),
    ("The Fear (album version)", "The Fear"),
    ("The Fear (2011 mix)", "The Fear"),
    ("The Fear (mono)", "The Fear"),
    ("The Fear", "The Fear (Explicit)"),
    ("The Fear", 'The Fear (From "A Film")'),
    ("The Fear (Part II)", "The Fear (Pt. 2)"),
    ("The Fear (live)", "The Fear (Live at Wembley)"),
])
def test_brackets_that_say_nothing_about_the_version_still_pair(wanted, offered):
    assert _paired("Album", [wanted], [offered, "Him", "Chinese"]) == {wanted: offered}


def test_each_version_on_a_special_edition_finds_its_own():
    songs = ["The Fear", "22", "Him"]
    extras = ["The Fear (acoustic session)", "22 (acoustic session)"]
    offered = [*reversed(extras), *songs]  # so position alone would get it wrong
    assert _paired("Album", songs + extras, offered) == {t: t for t in songs + extras}


@pytest.mark.parametrize("name,wanted,offered", [
    ("Album", ["The Fear", "Him"], ["The Fear (Live)", "Him (Live)"]),
    ("Live at Wembley", ["The Fear (live)", "Him (live)"], ["The Fear", "Him"]),
])
def test_an_album_live_throughout_may_say_so_on_one_side_only(name, wanted, offered):
    assert _paired(name, wanted, offered) == dict(zip(wanted, offered))


def test_album_text_matches_across_scripts():
    """MusicBrainz names this album "Этажи" and a catalogue may list it romanised;
    album mode has to pair the two rather than give up on the album."""
    monochrome = _import_monochrome_or_skip()

    assert monochrome._normalise_album_text("Этажи") == monochrome._normalise_album_text("Etazhi")
    assert (monochrome._normalise_album_text("Молчат Дома")
            == monochrome._normalise_album_text("Molchat Doma"))
    assert monochrome._normalise_album_text("Этажи") != monochrome._normalise_album_text("Фильмы")


def test_an_album_track_is_never_handed_out_twice():
    """Ask for the same title twice and only one copy may be claimed."""
    monochrome = _import_monochrome_or_skip()

    resolved = _run(monochrome, "RAYE", "My 21st Century Blues",
                    ["Fin.", "Fin."], _blues_and_hope())

    assert len(resolved) == 1


# ---------------------------------------------------------------------------
# Refusing to guess
# ---------------------------------------------------------------------------

def test_wrong_artist_is_refused_outright():
    """A wrong album would poison every track on it, so the artist must match."""
    monochrome = _import_monochrome_or_skip()

    resolved = _run(monochrome, "Adele", "My 21st Century Blues",
                    ["Introduction."], _blues_and_hope())

    assert resolved == {}


def test_unknown_album_returns_empty_rather_than_the_nearest_thing():
    monochrome = _import_monochrome_or_skip()

    resolved = _run(monochrome, "RAYE", "An Album Nobody Has Ever Released",
                    ["Introduction."], _blues_and_hope())

    assert resolved == {}


def test_track_count_only_breaks_ties_between_real_title_matches():
    """Deluxe editions change the count, so it must not be a veto."""
    monochrome = _import_monochrome_or_skip()
    # Same title twice; the 15-track pressing should win over the 22-track one.
    deluxe_id = 999999
    albums = [
        (deluxe_id, "My 21st Century Blues", "RAYE", 22),
        (_BLUES_ID, "My 21st Century Blues", "RAYE", 15),
    ]
    apple = _FakeApple(albums, {deluxe_id: _HOPE_TRACKS, _BLUES_ID: _BLUES_TRACKS})

    resolved = _run(monochrome, "RAYE", "My 21st Century Blues",
                    ["Introduction.", "Black Mascara.", "Fin."] + [""] * 12, apple)

    assert "isrc=QMDA62229989" in resolved[2]["source_url"]


def test_the_bleeped_copy_loses_to_the_real_one():
    """Apple lists clean and explicit editions side by side, same title, same count."""
    monochrome = _import_monochrome_or_skip()
    clean_id = 5
    apple = _FakeApple([(clean_id, "My 21st Century Blues", "RAYE", 3), (_BLUES_ID, "My 21st Century Blues", "RAYE", 3)],
                       {clean_id: _HOPE_TRACKS, _BLUES_ID: _BLUES_TRACKS}, {clean_id: False, _BLUES_ID: True})

    resolved = _run(monochrome, "RAYE", "My 21st Century Blues", ["Introduction.", "Black Mascara.", "Fin."], apple)

    assert "isrc=QMDA62229989" in resolved[2]["source_url"]


@pytest.mark.parametrize("on_apple", ["Escapism. - Single", "Escapism. - EP"])
def test_apples_single_and_ep_labels_are_not_part_of_the_title(on_apple):
    monochrome = _import_monochrome_or_skip()
    apple = _FakeApple([(9, on_apple, "RAYE", 1)], {9: [(91, "Escapism.", "QMDA62229999")]})

    assert len(_run(monochrome, "RAYE", "Escapism.", ["Escapism."], apple)) == 1


# ---------------------------------------------------------------------------
# Tracks API verification
# ---------------------------------------------------------------------------

def test_a_clean_tracks_api_miss_drops_the_track():
    """The tracks API answered and does not stock it, so let the search try."""
    monochrome = _import_monochrome_or_skip()

    resolved = _run(monochrome, "RAYE", "My 21st Century Blues", ["Fin."],
                    _blues_and_hope(), lookup=(None, False))

    assert resolved == {}


def test_tracks_api_transport_failure_does_not_lose_the_track():
    """Unverifiable is not the same as absent; the API may be back by download time."""
    monochrome = _import_monochrome_or_skip()

    resolved = _run(monochrome, "RAYE", "My 21st Century Blues", ["Fin."],
                    _blues_and_hope(), lookup=(None, True))

    assert len(resolved) == 1
    assert resolved[0]["quality"] == "MP3 320kbps"
    assert any("unverified" in note for note in resolved[0]["score_breakdown"])


def test_a_confirmed_track_is_the_flac_and_not_marked_unverified():
    monochrome = _import_monochrome_or_skip()

    resolved = _run(monochrome, "RAYE", "My 21st Century Blues", ["Fin."],
                    _blues_and_hope(), lookup=({"trackId": "1", "isrc": "QMDA62229989"}, False))

    assert resolved[0]["quality"] == "FLAC"
    assert not any("unverified" in note for note in resolved[0]["score_breakdown"])


def test_lookup_asks_by_the_albums_own_spelling():
    """The tracks API can only be searched by name, so the name had better be right."""
    monochrome = _import_monochrome_or_skip()
    p1, p2, p3 = _patched(monochrome, _blues_and_hope())
    with p1, p2 as lookup, p3:
        monochrome.resolve_album_tracks("RAYE", "My 21st Century Blues", ["fin"])

    lookup.assert_called_once_with("QMDA62229989", "RAYE", "Fin.", duration=200, explicit=None)


def test_album_picks_use_competitive_scores_for_their_lossy_quality():
    """A pinned FLAC still competes with other sources."""
    monochrome = _import_monochrome_or_skip()

    resolved = _run(monochrome, "RAYE", "My 21st Century Blues", ["Fin."], _blues_and_hope())

    assert 0 < resolved[0]["relevance_score"] < 1000
    assert resolved[0]["source"] == "monochrome"


# ---------------------------------------------------------------------------
# Not making a fuss
# ---------------------------------------------------------------------------

def test_apple_falling_over_is_an_empty_answer_not_an_exception():
    """The caller has a fallback; a raised exception would skip it."""
    monochrome = _import_monochrome_or_skip()

    apple = _blues_and_hope()

    def _boom(*args):
        raise RuntimeError("Apple is having a lie down")

    apple.album_tracks = _boom
    assert _run(monochrome, "RAYE", "My 21st Century Blues", ["Fin."], apple) == {}
    apple.search_albums = _boom
    resolved = _run(monochrome, "RAYE", "My 21st Century Blues", ["Fin."], apple)

    assert resolved == {}


@pytest.mark.parametrize("artist,album,titles", [
    ("", "My 21st Century Blues", ["Fin."]),
    ("RAYE", "", ["Fin."]),
    ("RAYE", "My 21st Century Blues", []),
])
def test_missing_inputs_short_circuit(artist, album, titles):
    monochrome = _import_monochrome_or_skip()

    assert _run(monochrome, artist, album, titles, _blues_and_hope()) == {}


def test_a_compilation_is_found_by_its_title_under_various_artists():
    """MusicBrainz credits Deep & Chilled Euphoria to Red Jerry, who mixed it;
    Apple to Various Artists. Asked for by the DJ, it would never match."""
    monochrome = _import_monochrome_or_skip()
    tracks = [(11, "Melt", "GBAAA0100001"), (12, "Jabberwock (chillout mix)", "GBAAA0100002")]
    albums = [(77, "Deep & Chilled Euphoria", "Various Artists", 29)]
    apple = _FakeApple(albums, {77: tracks})

    titles = ["Melt", "Jabberwock (chillout mix)"]
    p1, p2, p3 = _patched(monochrome, apple)
    with p1, p2, p3:
        assert monochrome.resolve_album_tracks("Red Jerry", "Deep & Chilled Euphoria", titles) == {}
        assert len(monochrome.resolve_album_tracks("Red Jerry", "Deep & Chilled Euphoria", titles, various=True)) == 2
    assert apple.asked[-1] == "Deep & Chilled Euphoria"


def test_an_album_with_another_name_is_found_under_that():
    """MusicBrainz files Computer World as Computerwelt; Apple has Computer World."""
    monochrome = _import_monochrome_or_skip()
    tracks = [(21, "Pocket Calculator", "DEAAA8100001"), (22, "Computer Love", "DEAAA8100002")]
    albums = [(81, "Computer World", "Kraftwerk", 7)]
    apple = _FakeApple(albums, {81: tracks})

    titles = ["Pocket Calculator", "Computer Love"]
    p1, p2, p3 = _patched(monochrome, apple)
    with p1, p2, p3:
        assert monochrome.resolve_album_tracks("Kraftwerk", "Computerwelt", titles) == {}
        found = monochrome.resolve_album_tracks("Kraftwerk", "Computerwelt", titles, other_titles=("Computer World",))
    assert len(found) == 2
    assert any("Computer World" in q for q in apple.asked)
