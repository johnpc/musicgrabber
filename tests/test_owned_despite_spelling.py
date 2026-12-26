"""Songs already owned, however the accents, guests, and remaster notes are written.

The other half matters as much: a wrong "you have that" means a song somebody
asked for and never gets.
"""

import sqlite3

import pytest

from core import utils
from library import library_index


@pytest.fixture
def shelf(tmp_path, monkeypatch):
    """A function that files one song in an indexed library and asks for another."""
    monkeypatch.setattr(library_index, "LIBRARY_INDEX_DB_PATH", tmp_path / "index.db")
    library_index.reset_for_tests()
    root = tmp_path / "music"
    root.mkdir()
    monkeypatch.setattr(utils, "get_setting", lambda *a, **kw: str(root))
    for name in ("get_download_dir", "get_singles_dir"):
        monkeypatch.setattr(utils, name, lambda *a, **kw: root / "Singles")
    monkeypatch.setattr(utils, "get_albums_dir", lambda *a, **kw: root / "Albums")
    monkeypatch.setattr(utils, "get_playlists_dir", lambda *a, **kw: None)

    def ask(filed, asked, **options):
        track = root / "renamed by something else.flac"
        track.write_bytes(b"music, honest")
        library_index.reconcile(root, probe=lambda path: {"artist": filed[0], "title": filed[1]})
        return utils.check_duplicate(*asked, "alice", **options) == track

    yield ask
    library_index.reset_for_tests()


@pytest.mark.parametrize("filed, asked", [
    (("Beyoncé", "Halo"), ("Beyonce", "Halo")),
    (("Beyonce", "Déjà Vu"), ("Beyoncé", "Deja Vu")),
    (("MØ", "Final Song"), ("Mø", "Final Song")),
    (("Rihanna, Calvin Harris", "We Found Love"), ("Rihanna", "We Found Love")),
    (("Beyoncé feat. Jay\u2010Z", "Crazy in Love"), ("Beyonce", "Crazy in Love")),
    (("Rihanna, Calvin Harris", "We Found Love"), ("Rihanna feat. Calvin Harris", "We Found Love")),
    (("Dua Lipa,\u00a0DaBaby", "Levitating"), ("Dua Lipa", "Levitating")),
    (("Fleetwood Mac", "Dreams"), ("Fleetwood Mac", "Dreams - 2004 Remaster")),
    (("Oasis", "Wonderwall - Remastered"), ("Oasis", "Wonderwall")),
    (("Justin Timberlake", "SexyBack ft. Timbaland"), ("Justin Timberlake", "SexyBack")),
])
def test_owned(shelf, filed, asked):
    assert shelf(filed, asked)


@pytest.mark.parametrize("filed, asked", [
    (("Queen Latifah", "Fly Girl"), ("Queen", "Fly Girl")),
    (("Straight No Chaser feat. Dolly Parton", "Jolene"), ("Dolly Parton", "Jolene")),
    (("Metallica & San Francisco Symphony", "One"), ("Metallica", "One")),
    (("Rihanna, Drake", "Work"), ("Rihanna feat. Calvin Harris", "Work")),
    (("Rihanna, Calvin Harris", "We Found Love (Live)"), ("Rihanna", "We Found Love")),
    (("Oasis", "Wonderwall"), ("Oasis", "Wonderwall - Live - Remastered 2011")),
    (("Blur", "Song 2 - Acoustic"), ("Blur", "Song 2")),
])
def test_not_owned(shelf, filed, asked):
    assert not shelf(filed, asked)


def test_the_exact_credit_is_preferred(tmp_path, shelf):
    assert shelf(("Rihanna, Calvin Harris", "We Found Love"), ("Rihanna", "We Found Love"))
    root = tmp_path / "music"
    solo = root / "z solo.flac"
    solo.write_bytes(b"x")
    library_index.reconcile(root, probe=lambda path: {
        "artist": "Rihanna" if path == solo else "Rihanna, Calvin Harris", "title": "We Found Love"})
    assert utils.check_duplicate("Rihanna", "We Found Love", "alice") == solo


def test_finding_a_jobs_own_file_ignores_other_credits(shelf):
    """Playing or binning a job's file must not settle for a near relation."""
    assert not shelf(("Rihanna, Calvin Harris", "We Found Love"), ("Rihanna", "We Found Love"), guests=False)


def test_the_players_still_list_a_featured_credit_on_its_own():
    lead, _ = utils._tag_identity("Daft Punk", "x")
    featured, _ = utils._tag_identity("Daft Punk feat. Pharrell Williams", "x")
    assert lead != featured


def test_an_older_index_is_re_keyed_without_reading_a_file(shelf, tmp_path, monkeypatch):
    assert shelf(("Beyoncé", "Halo"), ("Beyoncé", "Halo"))
    with sqlite3.connect(tmp_path / "index.db") as conn:
        conn.execute("UPDATE library_files SET artist_key = 'beyoncé'")
        conn.execute("CREATE TABLE IF NOT EXISTS track_sound (artist_key TEXT, title_key TEXT)")
        conn.execute("INSERT INTO track_sound (artist_key, title_key) VALUES ('beyoncé', 'halo')")
        conn.execute("PRAGMA user_version = 10")
    library_index.reset_for_tests()
    monkeypatch.setattr(library_index, "probe_file", lambda path: pytest.fail(f"read {path}"))
    assert library_index.init_index()
    assert utils.check_duplicate("Beyonce", "Halo", "alice") is not None
    with sqlite3.connect(tmp_path / "index.db") as conn:
        assert conn.execute("SELECT artist_key FROM track_sound").fetchall() == [("beyonce",)]
        assert conn.execute("SELECT mtime_ns FROM library_files").fetchone()[0] > 0, "nothing to read again"


def test_not_for_me_survives_the_new_keys(tmp_path, monkeypatch):
    """A dismissal saved with its accents still counts."""
    from library import made_for_you

    class Rows:
        def __enter__(self): return self
        def __exit__(self, *exc): return False
        def execute(self, *a): return self
        def fetchall(self): return [("beyoncé", ""), ("sigur rós", "hoppípolla")]

    monkeypatch.setattr(made_for_you, "db_conn", Rows)
    artists, tracks = made_for_you.dismissed(None)
    assert artists == {made_for_you._artist_key("Beyoncé")}
    assert tracks == {made_for_you.dismissal_keys("Sigur Rós", "Hoppípolla")}
