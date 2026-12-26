"""Optional SoundCloud device support. Only paths/status leave this module."""

from functools import lru_cache
import json
import os
from pathlib import Path
import subprocess

from core.constants import (
    MUSIC_DIR, SOUNDCLOUD_DEVICE_DEFAULT, SOUNDCLOUD_DRM_PYTHON,
    SOUNDCLOUD_DEVICE_CHECK_TIMEOUT,
)
from core.settings import get_setting

_RUNNER = Path(__file__).with_name('soundcloud_runner.py')


def device_path() -> Path | None:
    value = get_setting('soundcloud_device_file', str(SOUNDCLOUD_DEVICE_DEFAULT)).strip()
    if not value:
        return None
    path = Path(value)
    if not path.is_absolute() or path.suffix.lower() != '.wvd' or ';' in value:
        return None
    try:
        real = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    # Device credentials belong in configuration, never in served content.
    music = Path(get_setting('music_dir', str(MUSIC_DIR))).resolve()
    static = Path(__file__).resolve().parents[1] / 'static'
    if real.is_relative_to(music) or real.is_relative_to(static):
        return None
    return path


@lru_cache(maxsize=16)
def _valid_device(path: str, modified: int, size: int, executable_modified: int) -> bool:
    try:
        result = subprocess.run(
            [str(SOUNDCLOUD_DRM_PYTHON), str(_RUNNER), '--check-device', path],
            capture_output=True, text=True, timeout=SOUNDCLOUD_DEVICE_CHECK_TIMEOUT,
        )
        return result.returncode == 0 and json.loads(result.stdout).get('valid') is True
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def device_status() -> tuple[bool, str]:
    path = device_path()
    if path is None:
        return False, 'No valid device path configured. Use an absolute .wvd path outside the music and static folders.'
    try:
        stat = path.stat()
        if not path.is_file() or not os.access(path, os.R_OK):
            return False, 'Device file cannot be read by MusicGrabber.'
        executable = SOUNDCLOUD_DRM_PYTHON.stat()
    except FileNotFoundError:
        if not path.is_file():
            return False, 'No device file found. Drop device.wvd into the soundcloud folder in your data mount, or change the path.'
        return False, 'The SoundCloud download helper is missing from this installation.'
    except OSError:
        return False, 'Device file cannot be read by MusicGrabber.'
    if not _valid_device(str(path), stat.st_mtime_ns, stat.st_size, executable.st_mtime_ns):
        return False, 'Device file is invalid, unreadable, or unsupported by the SoundCloud helper.'
    return True, 'Device file loaded. A download test checks whether SoundCloud accepts it.'


def available() -> bool:
    return device_status()[0]


def command(cmd: list[str], user_id: str | None = None) -> list[str]:
    """Use the private runtime only when a provisioned device is available."""
    if not available():
        return cmd
    return [str(SOUNDCLOUD_DRM_PYTHON), str(_RUNNER), '--device-file', str(device_path()), *cmd[1:]]
