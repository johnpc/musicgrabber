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
