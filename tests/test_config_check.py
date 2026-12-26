"""Check my config: sources against the connections they need, the checks that
send nothing, and who may ask for what."""

import os
import sys
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sources
from core.models import ConfigCheckRequest
from routes import config_check


def _request(admin=True, role="admin", user_id=None):
    return SimpleNamespace(state=SimpleNamespace(is_admin=admin, user_id=user_id, user={"role": role}))


def _settings(monkeypatch, **values):
    monkeypatch.setattr(config_check, "get_setting",
                        lambda key, default=None, user_id=None: values.get(key, default))


def _sources(monkeypatch, *defined):
    """(label, services, switched on) for each stand-in source."""
    monkeypatch.setattr(config_check.sources, "SOURCES", {
        label: SimpleNamespace(label=label, services=services, enabled=lambda on=on: on)
        for label, services, on in defined
    })


def _test_answers(monkeypatch, service_id, answer):
    label, keys, _test, admin_only = config_check._SERVICES[service_id]
    monkeypatch.setitem(config_check._SERVICES, service_id, (label, keys, lambda _request: answer, admin_only))


def test_every_service_a_source_needs_can_be_checked():
    for source in sources.SOURCES.values():
        assert set(source.services) <= set(config_check._SERVICES), source.id


def test_a_source_switched_on_without_its_service_is_an_error(monkeypatch):
    _settings(monkeypatch, prowlarr_url="http://prowlarr", prowlarr_api_key="key")
    _sources(monkeypatch, ("Prowlarr", ("prowlarr", "sabnzbd"), True))

    found = config_check._service("sabnzbd", _request())

    assert found["status"] == "error"
    assert "Prowlarr is switched on in Search Sources, but SABnzbd is not set up" in found["message"]


def test_a_service_set_up_for_a_source_switched_off_is_a_warning(monkeypatch):
    _settings(monkeypatch, qbittorrent_url="http://qbit")
    _sources(monkeypatch, ("Torrents", ("prowlarr", "qbittorrent"), False))
    _test_answers(monkeypatch, "qbittorrent", {"success": True, "message": "Connected to qBittorrent."})

    found = config_check._service("qbittorrent", _request())

    assert found["status"] == "warn"
    assert found["message"] == ("Connected to qBittorrent. But Torrents is switched off in "
                                "Search Sources, so nothing uses it.")


def test_one_service_two_sources_needs_only_one_of_them_on(monkeypatch):
    _settings(monkeypatch, prowlarr_url="http://prowlarr", prowlarr_api_key="key")
    _sources(monkeypatch, ("Prowlarr", ("prowlarr", "sabnzbd"), True),
             ("Torrents", ("prowlarr", "qbittorrent"), False))
    _test_answers(monkeypatch, "prowlarr", {"success": True, "message": "Connected to Prowlarr 2.0."})

    assert config_check._service("prowlarr", _request())["status"] == "ok"


def test_a_failed_test_stays_an_error_whatever_the_sources_say(monkeypatch):
    _settings(monkeypatch, slskd_url="http://slskd")
    _sources(monkeypatch, ("Soulseek", ("slskd",), False))
    _test_answers(monkeypatch, "slskd", {"success": False, "message": "Authentication failed: 401"})

    assert config_check._service("slskd", _request())["status"] == "error"


def test_nothing_set_up_and_nothing_needing_it_is_simply_off(monkeypatch):
    _settings(monkeypatch)
    _sources(monkeypatch, ("Soulseek", ("slskd",), False))

    assert config_check._service("slskd", _request()) == {"status": "off", "message": "Not set up"}


def test_navidrome_without_real_paths_is_a_warning_with_the_fix(monkeypatch):
    _settings(monkeypatch, navidrome_url="http://navidrome")
    _sources(monkeypatch)
    _test_answers(monkeypatch, "navidrome", {
        "success": True, "message": "Connected to Navidrome successfully",
        "real_path": False, "real_path_hint": "Add ND_SUBSONIC_DEFAULTREPORTREALPATH=true.",
    })

    found = config_check._service("navidrome", _request())

    assert found["status"] == "warn"
    assert found["real_path"] is False
    assert "ND_SUBSONIC_DEFAULTREPORTREALPATH" in found["real_path_hint"]


def test_names_reads_like_english():
    assert config_check._names(["Prowlarr"]) == "Prowlarr"
    assert config_check._names(["Prowlarr", "Torrents"]) == "Prowlarr and Torrents"
    assert config_check._names(["Singles", "Albums", "Playlists"]) == "Singles, Albums, and Playlists"


def test_a_telegram_url_without_a_chat_is_caught_before_asking_telegram(monkeypatch):
    _settings(monkeypatch, telegram_webhook_url="https://api.telegram.org/bot123:abc/sendMessage")
    monkeypatch.setattr(config_check.httpx, "get", lambda *a, **k: pytest.fail("asked Telegram"))

    assert config_check._telegram(_request())["status"] == "error"


def test_a_telegram_check_asks_about_the_chat_and_sends_nothing(monkeypatch):
    _settings(monkeypatch, telegram_webhook_url="https://api.telegram.org/bot123:abc/sendMessage?chat_id=42")
    asked = []

    def get(url, params, timeout):
        asked.append((url, params))
        return SimpleNamespace(status_code=200, json=lambda: {"ok": True, "result": {"first_name": "Karl"}})

    monkeypatch.setattr(config_check.httpx, "get", get)

    found = config_check._telegram(_request())

    assert asked == [("https://api.telegram.org/bot123:abc/getChat", {"chat_id": "42"})]
    assert found == {"status": "ok", "message": "The bot can reach Karl. Nothing was sent"}


def test_a_channel_with_nothing_ticked_will_never_send(monkeypatch):
    _settings(monkeypatch, apprise_url="ntfy://example/topic", notify_on="")

    assert config_check._notify(_request())["status"] == "warn"


def test_no_channels_means_nothing_to_say_about_triggers(monkeypatch):
    _settings(monkeypatch, notify_on="")

    assert config_check._notify(_request()) is None


def test_a_save_reruns_the_checks_for_what_it_changed():
    assert config_check._checks_for(["slskd_pass", "singles_subdir"]) == {"slskd", "folders"}
    assert config_check._checks_for(["smtp_port"]) == {"email"}
    assert config_check._checks_for(["webhook_url"]) == {"webhook", "notify"}
    assert config_check._checks_for(["youtube_cookies"]) == {"youtube-cookies"}
    assert config_check._checks_for(["preview_button_desktop"]) == set()


def test_switching_a_source_reruns_the_connections_it_needs():
    assert config_check._checks_for(["source_torrents_enabled"]) == {"prowlarr", "qbittorrent"}
    assert config_check._checks_for(["source_youtube_enabled"]) == set()
    assert config_check._checks_for(["source_retired_enabled"]) == set()


def _stub_checks(monkeypatch):
    monkeypatch.setattr(config_check, "_CHECKS", {
        "music": ("Music folder", lambda _r: {"status": "ok", "message": "fine"}, False, ()),
        "slskd": ("Soulseek (slskd)", lambda _r: {"status": "error", "message": "no"}, True, ("slskd",)),
        "telegram": ("Telegram", lambda _r: None, False, ("telegram_webhook_url",)),
        "email": ("Email", lambda _r: 1 / 0, False, ("smtp_",)),
    })


def test_a_save_gets_only_the_checks_for_what_it_changed(monkeypatch):
    _stub_checks(monkeypatch)

    found = config_check.check_config(_request(), ConfigCheckRequest(changed=["slskd_url"]))

    assert [c["id"] for c in found["checks"]] == ["slskd"]


def test_users_do_not_get_the_admin_checks_and_a_broken_check_is_reported(monkeypatch):
    _stub_checks(monkeypatch)

    found = config_check.check_config(_request(admin=False, role="user", user_id="u1"))

    assert {c["id"]: c["status"] for c in found["checks"]} == {"music": "ok", "email": "error"}


def test_peons_are_turned_away(monkeypatch):
    _stub_checks(monkeypatch)

    with pytest.raises(HTTPException) as refused:
        config_check.check_config(_request(admin=False, role="peon", user_id="p1"))
    assert refused.value.status_code == 403


# ---------------------------------------------------------------------------
# The rest of the checks that send nothing: folders, notification channels
# ---------------------------------------------------------------------------

def test_a_music_folder_that_is_not_there_says_to_mount_it(monkeypatch, tmp_path):
    _settings(monkeypatch, music_dir=str(tmp_path / "nowhere"))

    found = config_check._music(_request())

    assert found["status"] == "error" and "does not exist" in found["message"]


def test_a_music_folder_that_cannot_be_written_to_says_whose_it_is(monkeypatch, tmp_path):
    _settings(monkeypatch, music_dir=str(tmp_path))
    monkeypatch.setattr(config_check.os, "access", lambda path, mode: False)

    found = config_check._music(_request())

    assert found["status"] == "error" and "PUID" in found["message"]


def test_a_music_folder_inside_the_container_is_a_warning(monkeypatch, tmp_path):
    _settings(monkeypatch, music_dir=str(tmp_path))
    monkeypatch.setattr(config_check, "_is_volume_mounted", lambda: False)

    assert config_check._music(_request())["status"] == "warn"


def test_a_mounted_writable_music_folder_is_fine(monkeypatch, tmp_path):
    _settings(monkeypatch, music_dir=str(tmp_path))
    monkeypatch.setattr(config_check, "_is_volume_mounted", lambda: True)

    assert config_check._music(_request()) == {"status": "ok", "message": f"{tmp_path} is mounted and writable"}


def test_a_folder_that_does_not_exist_yet_is_writable_if_its_parent_is(tmp_path):
    assert config_check._writable(tmp_path / "Albums" / "deeper")


def test_library_folders_name_the_ones_that_are_stuck(monkeypatch, tmp_path):
    monkeypatch.setattr(config_check, "get_singles_dir", lambda user_id=None: tmp_path / "Singles")
    monkeypatch.setattr(config_check, "get_albums_dir", lambda user_id=None: tmp_path / "Albums")
    monkeypatch.setattr(config_check, "get_playlists_dir", lambda user_id=None: None)
    assert config_check._folders(_request()) == {"status": "ok", "message": "Singles and Albums folders are writable"}

    monkeypatch.setattr(config_check, "_writable", lambda path: path.name != "Albums")
    monkeypatch.setattr(config_check, "get_playlists_dir", lambda user_id=None: tmp_path / "Playlists")
    found = config_check._folders(_request())
    assert found["status"] == "error" and "Albums" in found["message"] and "Singles" not in found["message"]


def test_the_import_folder_is_only_mentioned_once_it_is_set(monkeypatch, tmp_path):
    _settings(monkeypatch, auto_import_dir="")
    assert config_check._auto_import(_request()) is None

    _settings(monkeypatch, auto_import_dir=str(tmp_path / "missing"))
    assert config_check._auto_import(_request())["status"] == "error"

    _settings(monkeypatch, auto_import_dir=str(tmp_path))
    monkeypatch.setattr(config_check.os, "access", lambda path, mode: False)
    assert "cannot write" in config_check._auto_import(_request())["message"]

    monkeypatch.setattr(config_check.os, "access", lambda path, mode: True)
    assert config_check._auto_import(_request())["status"] == "ok"


def test_parked_sources_are_a_warning_and_a_healthy_set_is_not(monkeypatch):
    well = {"label": "YouTube", "enabled": True, "healthy": True, "available": True, "reason": ""}
    parked = {"label": "Monochrome", "enabled": True, "healthy": False, "available": True, "reason": "HTTP 503"}
    off = {"label": "Soulseek", "enabled": False, "healthy": False, "available": False, "reason": ""}

    monkeypatch.setattr(config_check, "health_snapshot", lambda: [well, off])
    assert config_check._sources(_request())["message"] == "All 1 switched-on sources are answering"

    monkeypatch.setattr(config_check, "health_snapshot", lambda: [well, parked, off])
    found = config_check._sources(_request())
    assert found["status"] == "warn" and "Monochrome: HTTP 503" in found["message"] and "Soulseek" not in found["message"]


def test_apprise_unset_unknown_and_known(monkeypatch):
    _settings(monkeypatch, apprise_url="")
    assert config_check._apprise(_request())["status"] == "off"

    _settings(monkeypatch, apprise_url="nonsense://nowhere")
    assert config_check._apprise(_request())["status"] == "error"

    _settings(monkeypatch, apprise_url="json://localhost/hook")
    found = config_check._apprise(_request())
    assert found["status"] == "ok" and "Nothing was sent" in found["message"]


def test_apprise_missing_from_the_image_says_to_rebuild(monkeypatch):
    _settings(monkeypatch, apprise_url="json://localhost/hook")
    monkeypatch.setitem(sys.modules, "apprise", None)  # an import of None raises ImportError

    assert "rebuild" in config_check._apprise(_request())["message"]


@pytest.mark.parametrize("url,expected", [
    ("", "off"),
    ("ftp://api.telegram.org/bot1:a/sendMessage?chat_id=1", "warn"),
    ("https://example.com/hook", "warn"),
])
def test_telegram_that_is_unset_or_not_telegram_is_not_asked(monkeypatch, url, expected):
    _settings(monkeypatch, telegram_webhook_url=url)
    monkeypatch.setattr(config_check.httpx, "get", lambda *a, **k: pytest.fail("asked Telegram"))

    assert config_check._telegram(_request())["status"] == expected


@pytest.mark.parametrize("status_code,body,fragment", [
    (401, {"ok": False, "description": "Unauthorized"}, "rejected the bot token"),
    (400, {"ok": False, "description": "Bad Request: chat not found"}, "send the bot a message first"),
    (500, {"ok": False, "description": "Internal oops"}, "Telegram said: Internal oops"),
])
def test_telegram_refusals_are_explained(monkeypatch, status_code, body, fragment):
    _settings(monkeypatch, telegram_webhook_url="https://api.telegram.org/bot123:abc/sendMessage?chat_id=42")
    monkeypatch.setattr(config_check.httpx, "get", lambda *a, **k: SimpleNamespace(status_code=status_code, json=lambda: body))

    found = config_check._telegram(_request())

    assert found["status"] == "error" and fragment in found["message"]


def test_telegram_unreachable_is_an_error_not_a_crash(monkeypatch):
    _settings(monkeypatch, telegram_webhook_url="https://api.telegram.org/bot123:abc/sendMessage?chat_id=42")

    def down(*args, **kwargs):
        raise config_check.httpx.ConnectError("no route")
    monkeypatch.setattr(config_check.httpx, "get", down)

    assert "Could not reach Telegram" in config_check._telegram(_request())["message"]


def test_email_logs_in_with_the_saved_details_and_sends_nothing(monkeypatch):
    _settings(monkeypatch, smtp_host="")
    assert config_check._email(_request())["status"] == "off"

    _settings(monkeypatch, smtp_host="smtp.example.com")
    saved = {"smtp_host": "smtp.example.com", "smtp_port": 587, "smtp_pass": "pw"}
    monkeypatch.setattr(config_check, "_get_typed_setting", lambda key, user_id=None: saved.get(key))
    seen = []
    monkeypatch.setattr(config_check, "check_email_login", lambda **kw: (seen.append(kw) or (False, "login refused")))

    found = config_check._email(_request())

    assert found == {"status": "error", "message": "login refused"}
    assert seen[0]["smtp_host"] == "smtp.example.com" and seen[0]["smtp_pass"] == "pw"


def test_a_webhook_is_checked_for_shape_only(monkeypatch):
    _settings(monkeypatch, webhook_url="")
    assert config_check._webhook(_request())["status"] == "off"

    _settings(monkeypatch, webhook_url="not a url")
    assert config_check._webhook(_request())["status"] == "error"

    _settings(monkeypatch, webhook_url="https://hooks.example.com/abc")
    assert config_check._webhook(_request())["status"] == "ok"


def test_notify_on_names_what_is_ticked(monkeypatch):
    _settings(monkeypatch, apprise_url="json://localhost/hook", notify_on="playlists, errors")

    assert config_check._notify(_request()) == {"status": "ok", "message": "Notifying on playlists and errors"}


def _staging_locked(monkeypatch, music_dir):
    """A library the container user may write to, holding a .mg_staging it may not."""
    (music_dir / ".mg_staging").mkdir()
    real_access = os.access
    monkeypatch.setattr(os, "access",
                        lambda path, mode: os.path.basename(path) != ".mg_staging" and real_access(path, mode))


def test_a_staging_folder_the_container_cannot_write_fails_the_music_check(monkeypatch, tmp_path):
    """Left by an install that ran as root: the library passed for writable and
    every download still died on Permission denied, staging there first."""
    _staging_locked(monkeypatch, tmp_path)
    _settings(monkeypatch, music_dir=str(tmp_path))
    monkeypatch.setattr(config_check.library_mount, "status", lambda with_source=True: None)

    found = config_check._music(_request())

    assert found["status"] == "error"
    assert f"UID {os.getuid()} and cannot write to {tmp_path / '.mg_staging'}" in found["message"]
    assert "Delete it on the host" in found["message"]


def test_a_staging_folder_that_lets_us_in_passes(monkeypatch, tmp_path):
    (tmp_path / ".mg_staging").mkdir()
    _settings(monkeypatch, music_dir=str(tmp_path))
    monkeypatch.setattr(config_check.library_mount, "status", lambda with_source=True: None)
    monkeypatch.setattr(config_check, "_is_volume_mounted", lambda: True)

    assert config_check._music(_request())["status"] == "ok"


def test_a_download_that_cannot_stage_says_who_it_runs_as(monkeypatch, tmp_path):
    from pathlib import Path
    from downloads import staging
    _staging_locked(monkeypatch, tmp_path)
    monkeypatch.setattr(staging, "get_setting", lambda key, default=None, **kw: str(tmp_path))
    monkeypatch.setattr(staging, "library_problem", lambda: None)

    def refused(self, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(self))
    monkeypatch.setattr(Path, "mkdir", refused)

    with pytest.raises(Exception) as failed:
        staging._make_staging_dir("job-a")
    assert "Permission denied" in str(failed.value)
    assert f"MusicGrabber runs as UID {os.getuid()} and cannot write to {tmp_path / '.mg_staging'}" in str(failed.value)


def test_a_library_it_cannot_write_points_at_puid(monkeypatch, tmp_path):
    from pathlib import Path
    from downloads import staging
    monkeypatch.setattr(staging, "get_setting", lambda key, default=None, **kw: str(tmp_path))
    monkeypatch.setattr(staging, "library_problem", lambda: None)

    def refused(self, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(self))
    monkeypatch.setattr(Path, "mkdir", refused)

    with pytest.raises(Exception, match=f"runs as UID {os.getuid()}: set PUID and PGID"):
        staging._make_staging_dir("job-a")
