"""Fixes from the v4.6.0 code review that are about who may do what.

- Long-form splitting handed whatever was pasted to yt-dlp, so "--version" was
  an option and any http:// address a fetch. Only a YouTube video gets through.
- Any user could aim auto_import_dir anywhere in the container.
- A database error turned the login screen off for everyone.
- A temporary password was only enforced by the browser.
- Apprise and webhook URLs, tokens and all, came back unmasked.
"""

import os
import sys
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import middleware
from core.models import LongformDetectRequest, SettingsUpdate
from core.settings import SENSITIVE_SETTINGS
from routes import longform, settings as settings_routes
from toolkit.ytdlp import canonical_youtube_video_url

VIDEO = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def _request(role="admin", user_id="u1"):
    return SimpleNamespace(state=SimpleNamespace(user_id=user_id, user={"role": role}, is_admin=role == "admin"))


# --- long-form URLs -----------------------------------------------------------

@pytest.mark.parametrize("pasted", [
    VIDEO,
    "https://youtube.com/watch?v=dQw4w9WgXcQ&list=RDdQw4w9WgXcQ&start_radio=1",
    "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
    "http://m.youtube.com/watch?feature=share&v=dQw4w9WgXcQ",
    "https://youtu.be/dQw4w9WgXcQ?t=42",
    "  https://www.youtube.com/watch?v=dQw4w9WgXcQ  ",
])
def test_a_youtube_video_comes_back_as_its_canonical_url(pasted):
    assert canonical_youtube_video_url(pasted) == VIDEO


@pytest.mark.parametrize("pasted", [
    "--version",
    "--update-to=someone/repo@tag",
    "--batch-file=/etc/passwd",
    "http://192.168.1.1/admin",
    "https://www.youtube.com.example.org/watch?v=dQw4w9WgXcQ",
    "https://www.youtube.com/playlist?list=PL0123456789",
    "https://www.youtube.com/watch?v=short",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ--version",
    "file:///etc/passwd",
    "",
])
def test_anything_else_is_refused(pasted):
    assert canonical_youtube_video_url(pasted) is None


def test_the_detect_route_only_ever_passes_on_the_canonical_url(monkeypatch):
    seen = []
    monkeypatch.setattr(longform, "detect_longform_candidate", lambda url, user_id=None: seen.append(url) or {})

    longform.longform_detect(LongformDetectRequest(url="https://youtu.be/dQw4w9WgXcQ"), _request("user"))
    with pytest.raises(HTTPException) as refused:
        longform.longform_detect(LongformDetectRequest(url="--version"), _request("user"))

    assert seen == [VIDEO]
    assert refused.value.status_code == 400


# --- auto_import_dir ----------------------------------------------------------

@pytest.fixture
def saved(monkeypatch):
    writes = []
    monkeypatch.setattr(settings_routes, "_is_env_override", lambda key, user_id=None: False)
    monkeypatch.setattr(settings_routes, "set_user_setting", lambda user_id, key, value: writes.append((user_id, key, value)))
    monkeypatch.setattr(settings_routes, "set_setting", lambda key, value: writes.append((None, key, value)))
    monkeypatch.setattr(settings_routes, "get_settings", lambda request, scope="mine": {"settings": {}})
    return writes


def test_a_user_cannot_aim_the_import_copy_anywhere(saved):
    result = settings_routes.update_settings(SettingsUpdate(auto_import_dir="/app/static"), _request("user"))
    assert saved == [] and result["updated"] == []


def test_an_admin_still_can(saved):
    settings_routes.update_settings(SettingsUpdate(auto_import_dir="/import"), _request("admin", "a1"))
    assert saved == [("a1", "auto_import_dir", "/import")]


# --- the login check ----------------------------------------------------------

@pytest.fixture
def broken_db(monkeypatch):
    import core.db

    def refuse():
        raise OSError("disk I/O error")
    monkeypatch.setattr(core.db, "db_conn", refuse)
    monkeypatch.setattr(middleware, "_users_exist_cache_time", 0.0)


def test_a_database_error_with_no_history_keeps_the_login(broken_db, monkeypatch):
    monkeypatch.setattr(middleware, "_users_exist_cache", None)
    assert middleware._check_users_exist() is True


def test_a_database_error_keeps_the_last_answer(broken_db, monkeypatch):
    monkeypatch.setattr(middleware, "_users_exist_cache", False)
    assert middleware._check_users_exist() is False


# --- temporary passwords ------------------------------------------------------

@pytest.fixture
def flagged_client(monkeypatch):
    from fastapi.testclient import TestClient
    import app
    import core.auth

    user = {"id": "u1", "username": "temp", "role": "user", "force_password_change": 1}
    monkeypatch.setattr(middleware, "_check_users_exist", lambda: True)
    monkeypatch.setattr(middleware, "_check_rate_limit", lambda ip: (True, 1))
    monkeypatch.setattr(core.auth, "get_session_user", lambda token: dict(user))
    client = TestClient(app.app, raise_server_exceptions=False)
    client.headers["Authorization"] = "Bearer temporary"
    return client


def test_a_temporary_password_buys_nothing_but_a_new_one(flagged_client):
    assert flagged_client.get("/api/jobs").status_code == 403
    assert flagged_client.get("/api/settings").status_code == 403
    assert flagged_client.get("/api/auth/me").json()["force_password_change"]


# --- masking ------------------------------------------------------------------

def test_notification_urls_are_masked():
    assert {"apprise_url", "webhook_url", "telegram_webhook_url"} <= SENSITIVE_SETTINGS
