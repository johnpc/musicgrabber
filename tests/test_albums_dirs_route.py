"""The album-folder browser refuses names that would resolve to the Albums root itself."""

import os
import sys
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from routes import albums as albums_routes

REQUEST = SimpleNamespace(state=SimpleNamespace(user_id=None))


@pytest.fixture
def albums_root(monkeypatch, tmp_path):
    (tmp_path / "Real Artist" / "Real Album").mkdir(parents=True)
    monkeypatch.setattr(albums_routes, "get_albums_dir", lambda user_id=None: tmp_path)
    return tmp_path


@pytest.mark.parametrize("artist", [".", "..", "...", " . ", "a/../b"])
def test_dotty_artist_names_are_rejected(albums_root, artist):
    with pytest.raises(HTTPException) as caught:
        albums_routes.albums_list_albums(artist, REQUEST)
    assert caught.value.status_code == 400


def test_dotty_names_are_rejected_by_the_info_route_too(albums_root):
    for artist, album in ((".", "Real Album"), ("Real Artist", ".")):
        with pytest.raises(HTTPException) as caught:
            albums_routes.albums_dir_info(artist, album, REQUEST)
        assert caught.value.status_code == 400


def test_a_real_artist_still_lists_its_albums(albums_root):
    assert albums_routes.albums_list_albums("Real Artist", REQUEST) == {"albums": ["Real Album"]}
