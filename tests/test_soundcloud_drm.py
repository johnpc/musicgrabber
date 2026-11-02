"""Optional device setup, source isolation, and private plugin output."""

import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from toolkit import soundcloud_drm as drm
from toolkit.soundcloud_runner import PrivateLogger, redact
from core.models import SettingsUpdate


@pytest.fixture
def device(monkeypatch, tmp_path):
    target = tmp_path / 'private' / 'device.wvd'
    target.parent.mkdir()
    target.write_bytes(b'fixture device')
    python = tmp_path / 'python'
    python.write_text('fixture executable')
    monkeypatch.setattr(drm, 'SOUNDCLOUD_DRM_PYTHON', python)
    monkeypatch.setattr(drm, 'get_setting', lambda key, default='': str(target) if key == 'soundcloud_device_file' else str(tmp_path / 'music'))
    drm._valid_device.cache_clear()
    return target


def test_missing_device_does_not_spawn_a_helper(device, monkeypatch):
    device.unlink()
    monkeypatch.setattr(drm.subprocess, 'run', lambda *a, **k: pytest.fail('helper should not run'))
    ready, message = drm.device_status()
    assert not ready
    assert 'No device file found' in message


def test_device_validation_exposes_only_a_boolean(device, monkeypatch):
    seen = []
    monkeypatch.setattr(drm.subprocess, 'run', lambda cmd, **kw: seen.append(cmd) or SimpleNamespace(returncode=0, stdout='{"valid":true}'))
    assert drm.available()
    assert drm.available()
    assert len(seen) == 1
    assert seen[0][-2:] == ['--check-device', str(device)]


def test_replacing_device_invalidates_validation_cache(device, monkeypatch):
    seen = []
    monkeypatch.setattr(drm.subprocess, 'run', lambda *a, **kw: seen.append(1) or SimpleNamespace(returncode=0, stdout='{"valid":true}'))
    assert drm.available()
    device.write_bytes(b'replacement, different device')
    assert drm.available()
    assert len(seen) == 2


def test_invalid_device_is_not_enabled(device, monkeypatch):
    monkeypatch.setattr(drm.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=1, stdout='{"valid":false}'))
    assert not drm.available()


def test_device_validation_timeout_falls_back_to_plain_soundcloud(device, monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired('helper', 10)
    monkeypatch.setattr(drm.subprocess, 'run', timeout)
    command = ['yt-dlp', '--dump-json', 'https://soundcloud.com/artist/track']
    assert drm.command(command) == command


@pytest.mark.parametrize('path', ['', 'relative.wvd', '/data/device.txt', '/data/device.wvd;other=value', '/music/private.wvd'])
def test_unsafe_or_disabled_paths_do_not_enable_drm(monkeypatch, path):
    monkeypatch.setattr(drm, 'get_setting', lambda key, default='': path if key == 'soundcloud_device_file' else '/music')
    assert drm.device_path() is None


def test_static_directory_cannot_hold_device_credentials(monkeypatch):
    static = Path(drm.__file__).resolve().parents[1] / 'static'
    monkeypatch.setattr(drm, 'get_setting', lambda key, default='': str(static / 'secret.wvd') if key == 'soundcloud_device_file' else '/music')
    assert drm.device_path() is None


def test_custom_read_only_mount_path_is_supported(monkeypatch):
    monkeypatch.setattr(drm, 'get_setting', lambda key, default='': '/run/secrets/soundcloud.wvd' if key == 'soundcloud_device_file' else '/music')
    assert drm.device_path() == Path('/run/secrets/soundcloud.wvd')


def test_ready_device_selects_isolated_runtime(device, monkeypatch):
    monkeypatch.setattr(drm, 'available', lambda: True)
    command = drm.command(['yt-dlp', '--dump-json', 'https://soundcloud.com/artist/track'])
    assert command[:4] == [str(drm.SOUNDCLOUD_DRM_PYTHON), str(drm._RUNNER), '--device-file', str(device)]
    assert command[-2:] == ['--dump-json', 'https://soundcloud.com/artist/track']


def test_content_keys_never_reach_stdout_or_stderr(capsys):
    logger = PrivateLogger()
    key = 'a' * 32 + ':' + 'b' * 32
    logger.debug('Fetched key: ' + key)
    logger.warning('Provider error ' + key + ' https://example.test/licence?token=secret')
    output = capsys.readouterr()
    assert output.out == ''
    assert key not in output.err
    assert 'token=secret' not in output.err


def test_short_authorization_headers_are_redacted():
    assert 'secret' not in redact('Authorization: secret')


@pytest.mark.parametrize('path', ['relative.wvd', '/data/foo.txt', '/data/a.wvd;when=post_process'])
def test_settings_refuses_invalid_device_paths(path):
    with pytest.raises(ValidationError):
        SettingsUpdate(soundcloud_device_file=path)


def test_settings_allows_disabling_or_a_container_path():
    assert SettingsUpdate(soundcloud_device_file='').soundcloud_device_file == ''
    assert SettingsUpdate(soundcloud_device_file='/data/soundcloud/device.wvd').soundcloud_device_file.endswith('.wvd')


def test_youtube_keeps_ordinary_runtime_when_soundcloud_device_is_ready(monkeypatch, device):
    from downloads.ytdlp_command import _build_ytdlp_download_cmd
    monkeypatch.setattr(drm, 'available', lambda: True)
    command = _build_ytdlp_download_cmd('dQw4w9WgXcQ', '/tmp/audio.%(ext)s', False, use_cookies=False)
    assert command[0] == 'yt-dlp'
    assert '--device-file' not in command


def test_soundcloud_download_uses_its_source_command_hook(monkeypatch, device):
    from downloads.ytdlp_command import _build_ytdlp_download_cmd
    monkeypatch.setattr(drm, 'available', lambda: True)
    command = _build_ytdlp_download_cmd('123', '/tmp/audio.%(ext)s', False, source_url='https://soundcloud.com/artist/track', use_cookies=False)
    assert command[0] == str(drm.SOUNDCLOUD_DRM_PYTHON)
    assert '--device-file' in command
    assert '--cookies' not in command


def test_ctr_aac_is_available_only_with_device_support():
    from sources.soundcloud import _downloadable
    track = {'media': {'transcodings': [{'preset': 'aac_160k', 'format': {'protocol': 'ctr-encrypted-hls'}}]}}
    assert not _downloadable(track)
    assert _downloadable(track, allow_drm=True)
    track['media']['transcodings'][0]['snipped'] = True
    assert not _downloadable(track, allow_drm=True)


def test_device_support_does_not_promote_fairplay_only_tracks():
    from sources.soundcloud import _downloadable
    track = {'media': {'transcodings': [{'preset': 'aac_160k', 'format': {'protocol': 'cbc-encrypted-hls'}}]}}
    assert not _downloadable(track, allow_drm=True)


def test_diagnostic_explains_missing_device_without_downloading(monkeypatch):
    from sources import soundcloud
    monkeypatch.setattr(drm, 'device_status', lambda: (False, 'No device file found.'))
    monkeypatch.setattr(soundcloud.subprocess, 'run', lambda *a, **kw: pytest.fail('must not download'))
    report = soundcloud.run_download_diagnostic(lambda path: pytest.fail('must not verify'))
    assert not report['success']
    assert report['steps'][0]['status'] == 'fail'
    assert report['hint'] == 'No device file found.'


@pytest.mark.parametrize('valid_audio', [True, False])
def test_diagnostic_verifies_audio_and_removes_temporary_files(monkeypatch, valid_audio):
    from sources import soundcloud
    monkeypatch.setattr(drm, 'device_status', lambda: (True, 'Device loaded.'))
    monkeypatch.setattr(drm, 'command', lambda command: command)
    files = []
    def download(command, **kwargs):
        target = Path(command[command.index('-o') + 1].replace('%(ext)s', 'm4a'))
        target.write_bytes(b'fixture audio')
        files.append(target)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(soundcloud.subprocess, 'run', download)
    def verify(path):
        assert path.is_file()
        return valid_audio, 'verified' if valid_audio else 'invalid audio'
    report = soundcloud.run_download_diagnostic(verify)
    assert report['success'] is valid_audio
    assert report['steps'][-1]['status'] == ('ok' if valid_audio else 'fail')
    assert files and not files[0].parent.exists()


def test_diagnostic_does_not_return_private_provider_errors(monkeypatch):
    from sources import soundcloud
    monkeypatch.setattr(drm, 'device_status', lambda: (True, 'Device loaded.'))
    monkeypatch.setattr(drm, 'command', lambda command: command)
    monkeypatch.setattr(soundcloud.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=1, stderr='private content key'))
    report = soundcloud.run_download_diagnostic(lambda path: pytest.fail('must not verify'))
    assert not report['success']
    assert 'private content key' not in str(report)


def test_diagnostic_rejects_overlapping_downloads():
    from sources import soundcloud
    with soundcloud._diagnostic_lock:
        report = soundcloud.run_download_diagnostic(lambda path: pytest.fail('must not verify'))
    assert report['busy'] and not report['success']
