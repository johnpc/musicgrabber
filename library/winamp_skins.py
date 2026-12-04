"""
MusicGrabber - Winamp skins

Each account keeps its own `.wsz` files in the data folder, at
`<data>/skins/<account id>/`, and nobody else sees them. Winamp offers them in
its Skins menu, and opens with whichever one the account picked as its default:
the MusicGrabber house skin, Webamp's 1998 base skin, or one of their own.

A `.wsz` is a zip of bitmaps. Anything that is not a zip, has no `main.bmp`,
or would unpack to something silly is turned away at the door.
"""

import io
import re
import zipfile
from pathlib import Path

from core.constants import DB_PATH

SKINS_DIR = DB_PATH.parent / "skins"
MAX_SKIN_BYTES = 16 * 1024 * 1024
# A real skin unpacks to a megabyte or two; this is room for the ornate ones
# and not for a zip bomb.
MAX_UNPACKED_BYTES = 64 * 1024 * 1024
MAX_NAME_LENGTH = 80

HOUSE, BASE = "musicgrabber", "base"
_DEFAULT_FILE = ".default"
_UNSAFE = re.compile(r"[^A-Za-z0-9 ._()+&,'!-]+")
_ACCOUNT = re.compile(r"^[A-Za-z0-9_-]+$")


class SkinRefused(ValueError):
    """The upload is not a skin we will keep, with a reason fit to show."""


def _folder(user_id: str | None) -> Path:
    key = user_id or "_shared"
    if not _ACCOUNT.match(key):
        raise SkinRefused("That account cannot keep skins")
    return SKINS_DIR / key


def clean_name(filename: str) -> str:
    """A display name from an uploaded file name, safe to use as one."""
    stem = Path(filename or "").name
    if stem.lower().endswith((".wsz", ".zip")):
        stem = stem[:-4]
    stem = re.sub(r"\s+", " ", _UNSAFE.sub(" ", stem)).strip(" .")[:MAX_NAME_LENGTH].strip(" .")
    if not stem:
        stem = "Skin"
    # The two built-in choices keep their names.
    if stem.lower() in (HOUSE, BASE):
        stem += " (yours)"
    return stem


def _check(data: bytes) -> None:
    if len(data) > MAX_SKIN_BYTES:
        raise SkinRefused(f"That skin is over {MAX_SKIN_BYTES // (1024 * 1024)} MB, which is a lot of bitmaps")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise SkinRefused("That is not a Winamp skin: a .wsz is a zip file, and this is not one")
    with archive:
        entries = archive.infolist()
        if sum(entry.file_size for entry in entries) > MAX_UNPACKED_BYTES:
            raise SkinRefused("That skin unpacks to something far too large to be a skin")
        if not any(Path(entry.filename).name.lower() == "main.bmp" for entry in entries):
            raise SkinRefused("That zip has no main.bmp, so it is not a classic Winamp skin")


def list_skins(user_id: str | None) -> list[dict]:
    folder = _folder(user_id)
    if not folder.is_dir():
        return []
    return [{"name": path.stem, "size": path.stat().st_size}
            for path in sorted(folder.glob("*.wsz"), key=lambda p: p.stem.casefold())]


def save(user_id: str | None, filename: str, data: bytes) -> str:
    """Keep an uploaded skin, replacing one of the same name. Returns its name."""
    _check(data)
    name = clean_name(filename)
    folder = _folder(user_id)
    folder.mkdir(parents=True, exist_ok=True)
    partial = folder / f".{name}.wsz.part"
    partial.write_bytes(data)
    partial.replace(folder / f"{name}.wsz")
    return name


def path_of(user_id: str | None, name: str) -> Path | None:
    """The file behind one of this account's skins, or None."""
    if not name or clean_name(name + ".wsz") != name:
        return None
    path = _folder(user_id) / f"{name}.wsz"
    return path if path.is_file() else None


def delete(user_id: str | None, name: str) -> bool:
    path = path_of(user_id, name)
    if path is None:
        return False
    path.unlink()
    if get_default(user_id) == name:
        set_default(user_id, HOUSE)
    return True


def get_default(user_id: str | None) -> str:
    """HOUSE, BASE, or the name of one of this account's skins."""
    try:
        chosen = (_folder(user_id) / _DEFAULT_FILE).read_text(encoding="utf-8").strip()
    except (OSError, SkinRefused):
        return HOUSE
    if chosen in (HOUSE, BASE) or path_of(user_id, chosen):
        return chosen
    return HOUSE


def set_default(user_id: str | None, choice: str) -> str:
    if choice not in (HOUSE, BASE) and path_of(user_id, choice) is None:
        raise SkinRefused("There is no skin by that name to open with")
    folder = _folder(user_id)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / _DEFAULT_FILE).write_text(choice, encoding="utf-8")
    return choice
