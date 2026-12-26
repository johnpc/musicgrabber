"""A reworded artist credit is the same track, not one removed and one added."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.utils import hash_track
from ingest.watched_playlists import keep_known_credits


def _tracked(*tracks):
    return {hash_track(a, t): {"artist": a, "title": t} for a, t in tracks}


def test_guests_added_to_the_credit_keep_the_stored_wording():
    tracked = _tracked(("Lady Gaga", "Die With A Smile"), ("Blur", "Song 2"))
    incoming = [("Lady Gaga & Bruno Mars", "Die With A Smile"), ("Blur", "Song 2")]

    assert keep_known_credits(incoming, tracked) == [("Lady Gaga", "Die With A Smile"), ("Blur", "Song 2")]


def test_guests_dropped_from_the_credit_keep_the_stored_wording():
    tracked = _tracked(("Lady Gaga & Bruno Mars", "Die With A Smile"))

    assert keep_known_credits([("Lady Gaga", "Die with a smile")], tracked) == [
        ("Lady Gaga & Bruno Mars", "Die With A Smile")
    ]


def test_a_different_artist_with_the_same_title_is_a_new_track():
    tracked = _tracked(("Lady Gaga", "Hold On"))
    incoming = [("Lady Gagarin", "Hold On"), ("Wilson Phillips", "Hold On")]

    assert keep_known_credits(incoming, tracked) == incoming


def test_both_wordings_on_the_playlist_stay_two_tracks():
    tracked = _tracked(("Lady Gaga", "Die With A Smile"))
    incoming = [("Lady Gaga", "Die With A Smile"), ("Lady Gaga & Bruno Mars", "Die With A Smile")]

    assert keep_known_credits(incoming, tracked) == incoming


def test_a_different_version_is_a_new_track():
    tracked = _tracked(("Lady Gaga", "Die With A Smile"))
    incoming = [("Lady Gaga & Bruno Mars", "Die With A Smile (Live)")]

    assert keep_known_credits(incoming, tracked) == incoming


def test_only_a_credit_with_guests_on_the_end_is_adopted():
    tracked = _tracked(("Lady Gaga", "Duet"), ("Lady Gaga, Elton John", "Duet"))
    incoming = [("Lady Gaga & Bruno Mars", "Duet")]

    # "Lady Gaga, Elton John" is not this credit with guests on the end, so only
    # one candidate remains and it is adopted.
    assert keep_known_credits(incoming, tracked) == [("Lady Gaga", "Duet")]


def test_rows_without_a_stored_name_are_ignored():
    tracked = {"abc": {"artist": None, "title": None}}
    incoming = [("Lady Gaga & Bruno Mars", "Die With A Smile")]

    assert keep_known_credits(incoming, tracked) == incoming
