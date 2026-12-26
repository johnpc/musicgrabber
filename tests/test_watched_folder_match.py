"""Which file in a playlist's folder counts as the track being asked for."""

import pytest

from ingest import watched_playlists as wp


def _found(folder, stem, artist, title):
    (folder / f"{stem}.opus").write_bytes(b"music")
    return wp._find_track_in_dir(folder, artist, title) is not None


@pytest.mark.parametrize("stem, artist, title", [
    ("Incubus - Drive (Live)", "Incubus", "Drive"),
    ("Incubus - Drive - Acoustic", "Incubus", "Drive"),
    ("The Chemical Brothers, ARTBAT - Hey Boy Hey Girl - ARTBAT Remix", "The Chemical Brothers", "Hey Boy Hey Girl"),
    ("Silence Act - Silence - John Summit Remix", "Silence Act", "Silence - Dimension Remix"),
    ("Incubus - Drive (Live Acoustic)", "Incubus", "Drive (Acoustic)"),
    ("Incubus - Drive (Acoustic Remix)", "Incubus", "Drive (Acoustic)"),
    ("Krass Bunt - Ich Liebe Dich", "BUNT.", "LIEBE"),
    ("Incubus - Drive My Car", "Incubus", "Drive"),
    ("Pink Floyd Project - Comfortably Numb", "Pink Floyd", "Comfortably Numb"),
    ("Band - Suite (Part 2)", "Band", "Suite (Part 1)"),
])
def test_another_version_or_act_is_not_the_track(tmp_path, stem, artist, title):
    assert not _found(tmp_path, stem, artist, title)


@pytest.mark.parametrize("stem, artist, title", [
    ("Incubus - Drive", "Incubus", "Drive - 2011 Remaster"),
    ("Incubus - Drive (Live)", "Incubus", "Drive (Live at the Fillmore)"),
    ("Incubus - Drive (Live at the Fillmore)", "Incubus", "Drive (Live)"),
    ("Mt. Joy - Jenny Jenkins", "Mt. Joy", "Jenny Jenkins (Acoustic)"),  # the label often goes missing
    ("Avicii - Wake Me Up", "Avicii", "Wake Me Up - Radio Edit"),
    ("10 Oasis - Wonderwall", "Oasis", "Wonderwall"),
    ("01. Oasis - Wonderwall", "Oasis", "Wonderwall"),
    ("12 - Oasis - Wonderwall", "Oasis", "Wonderwall"),
    ("50 Cent - Candy Shop", "50 Cent", "Candy Shop"),
    ("10cc - Dreadlock Holiday", "10cc", "Dreadlock Holiday"),
    ("Prospa, Cloonee - 6 - Free Your Mind", "Prospa, Cloonee, Sybil", "Free Your Mind"),
    ("ILLENIUM - ILLENIUM and iann dior- First Time", "ILLENIUM, iann dior", "First Time"),
    ("Paramore - Paramore Hard Times", "Paramore", "Hard Times"),
    ("The Chainsmokers - Closer ft. Halsey", "The Chainsmokers, Halsey", "Closer"),
    ("Rihanna feat. Calvin Harris - We Found Love", "Rihanna, Calvin Harris", "We Found Love"),
    ("Beyonce - Halo", "Beyonc\u00e9", "Halo"),
    ("Band - I Can't Get No Satisfaction", "Band", "(I Can't Get No) Satisfaction"),
])
def test_the_same_track_filed_untidily_is_still_found(tmp_path, stem, artist, title):
    assert _found(tmp_path, stem, artist, title)
