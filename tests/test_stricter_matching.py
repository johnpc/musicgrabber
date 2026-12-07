"""Stricter matching: bin a file AcoustID is sure is somebody else's song.

AcoustID used to see the contradiction and say nothing: its recordings matched
neither the artist nor the title asked for, so the lookup returned None, text
search found the song we wanted, and the wrong audio was tagged as the right
song. Now, opt-in, a sure fingerprint whose every recording disagrees on both
artist and title bins the file and blacklists the result. Everything short of
that clean sweep keeps the file, because a false reject bins a rare track.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from package_view import downloads
from metadata.versions import acoustid_names_another_song


def _rec(artist, title, fp=0.95):
    return {"artists": [artist] if artist else [], "title": title, "fp_score": fp, "recording_id": "r"}


# ---------------------------------------------------------------------------
# The decision: what counts as a different song. Mostly what does not.
# ---------------------------------------------------------------------------

def test_a_different_artist_and_title_is_another_song():
    rick = _rec("Rick Astley", "Never Gonna Give You Up")
    assert acoustid_names_another_song("Kylie Minogue", "Can't Get You Out of My Head", [rick]) is rick


def test_one_recording_that_agrees_is_enough_to_keep_it():
    """A fingerprint filed under a dozen names by a dozen submitters: one right is enough."""
    recordings = [_rec("Rick Astley", "Never Gonna Give You Up"),
                  _rec("Kylie Minogue", "Cant Get You Out Of My Head")]
    assert acoustid_names_another_song("Kylie Minogue", "Can't Get You Out of My Head", recordings) is None


@pytest.mark.parametrize("artist,title,recording", [
    # Uploader swapped artist and title.
    ("Never Gonna Give You Up", "Rick Astley", _rec("Rick Astley", "Never Gonna Give You Up")),
    # Same artist, different song: a mislabel, but not a stranger. Not this setting's call.
    ("Blur", "Song 2", _rec("Blur", "Parklife")),
    # Same title, different artist: probably a cover, and covers are fingerprinted apart.
    ("Rage Against the Machine", "Killing in the Name", _rec("Some Busker", "Killing in the Name")),
    # A spelling away.
    ("Color Me Badd", "I Wanna Sex You Up", _rec("Colour Me Bad", "I Wana Sex U Up")),
    # Accents.
    ("Beyonce", "Halo", _rec("Beyoncé", "Halo")),
    # Cyrillic credit against a romanised request.
    ("Molchat Doma", "Sudno", _rec("Молчат Дома", "Судно (Борис Рыжий)")),
    # Two scripts with nothing to compare: proves nothing.
    ("Spitz", "Robinson", _rec("スピッツ", "ロビンソン")),
    # Compilation credit.
    ("Daft Punk", "One More Time", _rec("Various Artists", "Zzz")),
    # No credit at all.
    ("Daft Punk", "One More Time", _rec("", "Zzz")),
])
def test_doubt_keeps_the_file(artist, title, recording):
    assert acoustid_names_another_song(artist, title, [recording]) is None


@pytest.mark.parametrize("artist,title", [("", "One"), ("Metallica", ""), ("  ", "One")])
def test_nothing_asked_for_means_nothing_to_contradict(artist, title):
    assert acoustid_names_another_song(artist, title, [_rec("Sigur Rós", "Hoppípolla")]) is None


def test_no_recordings_means_no_verdict():
    assert acoustid_names_another_song("Metallica", "One", []) is None
    assert acoustid_names_another_song("Metallica", "One", None) is None


# ---------------------------------------------------------------------------
# The lookup: AcoustID reports what it saw, only when it is sure.
# ---------------------------------------------------------------------------

def _acoustid_answers(monkeypatch, results):
    from metadata import acoustid

    class Response:
        status_code = 200

        def json(self):
            return {"results": results}

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(acoustid.httpx, "Client", Client)
    return acoustid


def _recording(rec_id, artist, title):
    return {"id": rec_id, "title": title, "artists": [{"name": artist}]}


def test_a_sure_fingerprint_of_a_stranger_is_reported(monkeypatch):
    acoustid = _acoustid_answers(monkeypatch, [
        {"score": 0.97, "recordings": [_recording("rick", "Rick Astley", "Never Gonna Give You Up")]},
        {"score": 0.85, "recordings": [_recording("meh", "Someone", "Something")]},
    ])
    contrary = []
    assert acoustid._lookup_acoustid(213, "fp", "Kylie Minogue", "Can't Get You Out of My Head",
                                     contrary=contrary) is None
    # Only the sure one: 0.85 clears the lookup's own floor but not the strict one.
    assert contrary == [{"fp_score": 0.97, "title": "Never Gonna Give You Up",
                         "artists": ["Rick Astley"], "recording_id": "rick"}]


def test_a_match_reports_nothing(monkeypatch):
    acoustid = _acoustid_answers(monkeypatch, [
        {"score": 0.97, "recordings": [_recording("kylie", "Kylie Minogue", "Can't Get You Out of My Head")]},
    ])
    contrary = []
    assert acoustid._lookup_acoustid(213, "fp", "Kylie Minogue", "Can't Get You Out of My Head",
                                     contrary=contrary)["recording_id"] == "kylie"
    assert contrary == []


def test_without_a_list_the_lookup_is_unchanged(monkeypatch):
    acoustid = _acoustid_answers(monkeypatch, [
        {"score": 0.97, "recordings": [_recording("rick", "Rick Astley", "Never Gonna Give You Up")]},
    ])
    assert acoustid._lookup_acoustid(213, "fp", "Kylie Minogue", "Can't Get You Out of My Head") is None


# ---------------------------------------------------------------------------
# The backstop: bin, blacklist, and say why. Only when asked to.
# ---------------------------------------------------------------------------

RICK = [_rec("Rick Astley", "Never Gonna Give You Up", 0.97)]


def _stub(monkeypatch, *, strict=True, by_hand=False):
    binned, blacklisted = [], []
    monkeypatch.setattr(downloads, "get_setting", lambda key, default="", **_kw: default)
    monkeypatch.setattr(
        downloads, "get_setting_bool",
        lambda key, default=False, **_kw: strict if key == "reject_wrong_songs" else default,
    )
    monkeypatch.setattr(downloads, "_picked_by_hand", lambda job_id: by_hand)
    monkeypatch.setattr(downloads, "move_to_trash", lambda path, **kw: binned.append((path, kw.get("as_path"))))
    monkeypatch.setattr(downloads, "_note_blacklist_entry", lambda **kw: blacklisted.append(kw))
    return binned, blacklisted


def _reject(contrary=RICK, mb_metadata=None, **overrides):
    kwargs = dict(artist="Kylie Minogue", title="Can't Get You Out of My Head", video_id="vid1",
                  source="youtube", user_id=None, bin_as="/music/Kylie/song.flac",
                  acoustid_contrary=contrary)
    kwargs.update(overrides)
    return downloads._reject_if_unwanted_version("job1", "/staging/song.flac", mb_metadata, **kwargs)


def test_strict_bins_and_blacklists_a_stranger(monkeypatch):
    binned, blacklisted = _stub(monkeypatch)
    # Text-search metadata for the song we wanted: exactly the misleading case.
    reason = _reject(mb_metadata={"title": "Can't Get You Out of My Head", "metadata_source": "musicbrainz_text"})
    assert reason == "Rejected as a different song: AcoustID says 'Never Gonna Give You Up' by Rick Astley"
    assert binned == [("/staging/song.flac", "/music/Kylie/song.flac")]
    assert blacklisted[0]["video_id"] == "vid1"
    assert blacklisted[0]["reason"] == "wrong_recording"
    assert "Rick Astley" in blacklisted[0]["note"] and "0.97" in blacklisted[0]["note"]


def test_strict_off_keeps_the_file(monkeypatch):
    binned, blacklisted = _stub(monkeypatch, strict=False)
    assert _reject() is None
    assert binned == [] and blacklisted == []


def test_a_hand_picked_result_is_kept(monkeypatch):
    binned, _ = _stub(monkeypatch, by_hand=True)
    assert _reject() is None
    assert binned == []


def test_doubt_in_the_backstop_keeps_the_file(monkeypatch):
    binned, _ = _stub(monkeypatch)
    assert _reject(contrary=[_rec("Kylie Minogue", "Something Else")]) is None
    assert _reject(contrary=[]) is None
    assert binned == []


def test_a_soulseek_file_is_binned_without_blacklisting_the_peer(monkeypatch):
    binned, blacklisted = _stub(monkeypatch)
    assert _reject(video_id=None, source="soulseek")
    assert len(binned) == 1 and blacklisted == []

