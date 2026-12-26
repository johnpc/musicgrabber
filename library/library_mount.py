"""
MusicGrabber - is the library still the library?

A network share that mounts after the container has started leaves Docker
binding the bare folder underneath it, so /music is a mount point onto the
host's own disk and looks like a library that has been emptied. Asking "is it
mounted?" from inside the container always says yes; what changes is the
filesystem behind it, which /proc/self/mountinfo names. So MusicGrabber
remembers what it first found behind music_dir (the filesystem's type, and which
part of that filesystem the folder is), and when a later look finds something
else, the library is missing: nothing downloads into it, asks it what it owns,
refreshes from it or prunes against it until it is back, or until an admin says
the new one is the library now (accept_current).

A plain local folder never changes, so it never trips. A music_dir that is part
of the container's own filesystem (no volume at all) is not remembered either;
the volume warning in routes/basic.py speaks for that one. A setup that honestly
changes from one start to the next can switch the lot off with
LIBRARY_MOUNT_CHECK=false.
"""

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Callable

from core.constants import LIBRARY_MOUNT_CHECK, LIBRARY_MOUNT_RECHECK_SECONDS, MUSIC_DIR
from core.settings import get_setting, set_setting

MOUNTINFO = "/proc/self/mountinfo"
_KEY = "library_filesystem"
WAITING_STAGE = "Waiting for the music library to come back"

_lock = threading.Lock()
_last: dict = {"at": 0.0, "path": None, "problem": None}


def _unescape(field: str) -> str:
    """mountinfo writes a space, tab, newline or backslash in a path as octal."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def filesystem_behind(path: str | Path) -> dict | None:
    """The mount that holds path: its type, source, mount point, and root.

    root is the folder of that filesystem mounted there: "/" for a share or disk
    mounted whole, the host's own path for a folder bound from a bigger disk.
    None when mountinfo cannot be read (not Linux), which means "cannot tell".
    """
    try:
        with open(MOUNTINFO, encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return None
    target = os.path.realpath(str(path))
    best = None
    for line in lines:
        before, sep, after = line.partition(" - ")
        fields, tail = before.split(), after.split()
        if not sep or len(fields) < 5 or len(tail) < 2:
            continue
        mount_point = _unescape(fields[4])
        if target != mount_point and not target.startswith(mount_point.rstrip("/") + "/"):
            continue
        # Longest mount point wins; at the same mount point the later line is the
        # one stacked on top, which is the one a path actually reaches.
        if best is None or len(mount_point) >= len(best["mount_point"]):
            best = {
                "type": tail[0], "source": _unescape(tail[1]),
                "mount_point": mount_point, "root": _unescape(fields[3]),
            }
    return best


def describe(found: dict, with_source: bool = True) -> str:
    """'cifs from //nas/music', or 'ext4 from /dev/sda1 (its folder /mnt/music)'."""
    text = found["type"]
    if with_source:
        text += f" from {found['source']}"
    if found["root"] != "/":
        text += f" (its folder {found['root']})"
    return text


def _same(a: dict, b: dict) -> bool:
    # Type and root, not source: a NAS that changes address, or a disk that comes
    # up as sdc instead of sdb, is still the same library.
    return a.get("type") == b.get("type") and a.get("root") == b.get("root")


def _check(music_dir: str) -> dict | None:
    found = filesystem_behind(music_dir)
    if found is None:
        return None
    try:
        remembered = json.loads(get_setting(_KEY, "") or "null")
    except ValueError:
        remembered = None
    if not isinstance(remembered, dict) or remembered.get("path") != music_dir:
        if found["mount_point"] != "/":
            set_setting(_KEY, json.dumps({"path": music_dir, **found}))
            print(f"Music library check: remembering {music_dir} as {describe(found)}")
        return None
    if _same(remembered, found):
        return None
    return {"path": music_dir, "expected": remembered, "found": found}


def library_problem(*, fresh: bool = False) -> dict | None:
    """None while music_dir is the library it was; otherwise what changed.

    Believed for LIBRARY_MOUNT_RECHECK_SECONDS unless fresh. Never raises: a
    check that cannot be made lets everything carry on, as it did before there
    was one, and so does a check switched off with LIBRARY_MOUNT_CHECK=false.
    """
    if not LIBRARY_MOUNT_CHECK:
        if fresh:
            print("Music library check: switched off (LIBRARY_MOUNT_CHECK=false)")
        return None
    try:
        music_dir = str(Path(get_setting("music_dir", str(MUSIC_DIR))))
        now = time.monotonic()
        with _lock:
            if (not fresh and _last["path"] == music_dir
                    and now - _last["at"] < LIBRARY_MOUNT_RECHECK_SECONDS):
                return _last["problem"]
        problem = _check(music_dir)
    except Exception as exc:
        print(f"Music library check could not be made: {exc}")
        return None
    with _lock:
        was = _last["problem"] if _last["path"] == music_dir else None
        _last.update(at=now, path=music_dir, problem=problem)
    if problem and not was:
        print(
            f"Music library check: {music_dir} is not the library it was. It was "
            f"{describe(problem['expected'])} and is now {describe(problem['found'])}. "
            "Downloads, watched refreshes and library scans are paused until it is back; "
            "if a share mounted after the container started, restart the container."
        )
    elif was and not problem:
        print(f"Music library check: {music_dir} is back; carrying on.")
    return problem


def status(with_source: bool = True) -> dict | None:
    """For the UI: None, or the path and a sentence saying what changed."""
    problem = library_problem()
    if not problem:
        return None
    return {
        "path": problem["path"],
        "message": (
            f"{problem['path']} is not the music library it was: it was "
            f"{describe(problem['expected'], with_source)}, and is now "
            f"{describe(problem['found'], with_source)}."
        ),
    }


def accept_current() -> None:
    """The library moved on purpose: forget the old one and learn this one."""
    set_setting(_KEY, "")
    library_problem(fresh=True)


def wait_for_library(say: Callable[[str | None], bool] | None = None) -> bool:
    """Hold the caller while the library is missing. True to carry on.

    say is told what is happening each time round, and None once a wait is over,
    so a job or import can show it; it returns False to stop waiting (cancelled
    at the door), and then so does this.
    """
    waited = False
    while library_problem() is not None:
        if say is not None and not say(WAITING_STAGE):
            return False
        waited = True
        time.sleep(LIBRARY_MOUNT_RECHECK_SECONDS)
    if waited and say is not None:
        say(None)
    return True
