"""Winamp skins: each account's own .wsz files in the data folder.

Kept per account, turned away if they are not a classic skin, and one of them
(or the house skin, or Webamp's base skin) is what Winamp opens with.
"""

import io
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from library import winamp_skins as skins
from routes import player


@pytest.fixture(autouse=True)
def skins_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(skins, "SKINS_DIR", tmp_path / "skins")
    return tmp_path / "skins"


def _wsz(*names, size=10):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in names or ("main.bmp", "cbuttons.bmp"):
            archive.writestr(name, b"\0" * size)
    return buffer.getvalue()


def test_a_skin_is_kept_per_account(skins_dir):
    assert skins.save("alice", "Bento.wsz", _wsz()) == "Bento"
    assert (skins_dir / "alice" / "Bento.wsz").is_file()
    assert [s["name"] for s in skins.list_skins("alice")] == ["Bento"]
    assert skins.list_skins("bob") == []


def test_single_user_mode_has_a_folder_too(skins_dir):
    skins.save(None, "Bento.wsz", _wsz())
    assert (skins_dir / "_shared" / "Bento.wsz").is_file()


def test_a_skin_in_a_subfolder_still_counts():
    assert skins.save("alice", "Nested.zip", _wsz("Nested/MAIN.BMP"))


@pytest.mark.parametrize("data, reason", [
    (b"not a zip at all", "not a Winamp skin"),
    (_wsz("readme.txt"), "no main.bmp"),
])
def test_things_that_are_not_skins_are_turned_away(data, reason):
    with pytest.raises(skins.SkinRefused, match=reason):
        skins.save("alice", "Bad.wsz", data)
    assert skins.list_skins("alice") == []


def test_a_zip_bomb_is_turned_away(monkeypatch):
    monkeypatch.setattr(skins, "MAX_UNPACKED_BYTES", 100)
    with pytest.raises(skins.SkinRefused, match="far too large"):
        skins.save("alice", "Big.wsz", _wsz(size=200))


@pytest.mark.parametrize("filename, name", [
    ("../../etc/passwd.wsz", "passwd"),
    ("Winamp 5 / Classic.wsz", "Classic"),
    ("<script>.wsz", "script"),
    (".wsz", "Skin"),
    ("base.wsz", "base (yours)"),
    ("MusicGrabber.wsz", "MusicGrabber (yours)"),
])
def test_names_are_made_safe(filename, name):
    assert skins.clean_name(filename) == name


def test_the_file_never_leaves_the_accounts_folder(skins_dir):
    skins.save("alice", "Bento.wsz", _wsz())
    assert skins.path_of("alice", "Bento") == skins_dir / "alice" / "Bento.wsz"
    for name in ("../alice/Bento", "Bento.wsz", "", "Nope"):
        assert skins.path_of("alice", name) is None
    assert skins.path_of("bob", "Bento") is None


def test_an_odd_account_id_cannot_pick_a_folder():
    with pytest.raises(skins.SkinRefused):
        skins.save("../alice", "Bento.wsz", _wsz())


def test_the_default_is_the_house_skin_until_chosen():
    assert skins.get_default("alice") == skins.HOUSE
    skins.save("alice", "Bento.wsz", _wsz())
    assert skins.set_default("alice", "Bento") == "Bento"
    assert skins.get_default("alice") == "Bento"
    assert skins.get_default("bob") == skins.HOUSE
    skins.set_default("alice", skins.BASE)
    assert skins.get_default("alice") == skins.BASE


def test_only_a_real_choice_can_be_the_default():
    with pytest.raises(skins.SkinRefused):
        skins.set_default("alice", "Not mine")


def test_deleting_the_default_falls_back_to_the_house_skin():
    skins.save("alice", "Bento.wsz", _wsz())
    skins.set_default("alice", "Bento")
    assert skins.delete("alice", "Bento")
    assert skins.get_default("alice") == skins.HOUSE
    assert not skins.delete("alice", "Bento")


def _request(user_id="alice", role="user", body=b"", length=None):
    async def stream():
        yield body

    headers = {"content-length": str(len(body) if length is None else length)}
    return SimpleNamespace(state=SimpleNamespace(user_id=user_id, user_role=role, is_admin=False),
                           headers=headers, stream=stream)


def test_the_upload_route_saves_and_lists(monkeypatch):
    import asyncio
    monkeypatch.setattr(player, "_forbid_peons", lambda request, detail="": None)
    result = asyncio.run(player.upload_skin(_request(body=_wsz()), name="Bento.wsz"))
    assert result["name"] == "Bento" and [s["name"] for s in result["skins"]] == ["Bento"]


def test_the_upload_route_refuses_non_skins_and_giants(monkeypatch):
    import asyncio
    monkeypatch.setattr(player, "_forbid_peons", lambda request, detail="": None)
    with pytest.raises(HTTPException) as refused:
        asyncio.run(player.upload_skin(_request(body=b"nope"), name="Bad.wsz"))
    assert refused.value.status_code == 400
    with pytest.raises(HTTPException) as refused:
        asyncio.run(player.upload_skin(_request(length=skins.MAX_SKIN_BYTES + 1), name="Big.wsz"))
    assert refused.value.status_code == 413


def test_the_other_routes(monkeypatch):
    skins.save("alice", "Bento.wsz", _wsz())
    request = _request()
    assert player.list_skins(request) == {"skins": skins.list_skins("alice"), "default": skins.HOUSE}
    assert player.choose_default_skin(request, skin="Bento")["default"] == "Bento"
    assert Path(player.skin_file(request, name="Bento").path).name == "Bento.wsz"
    with pytest.raises(HTTPException):
        player.skin_file(_request("bob"), name="Bento")
    with pytest.raises(HTTPException):
        player.choose_default_skin(request, skin="Nope")
    assert player.delete_skin(request, name="Bento")["skins"] == []
    with pytest.raises(HTTPException):
        player.delete_skin(request, name="Bento")
