"""Offline coverage of Telegram account management."""

import time
from contextlib import asynccontextmanager

import pytest
from fastapi import HTTPException, Request

pytest.importorskip("telethon")
from telethon import errors

from routes import telegram_connection as routes
from toolkit import telegram_connection as telegram


@pytest.fixture(autouse=True)
def private_connection(monkeypatch, tmp_path):
    monkeypatch.setattr(telegram, "DB_PATH", tmp_path / "music.db")
    monkeypatch.setattr(telegram, "_pending", None)


def request(admin=False, body=b"{}"):
    async def receive():
        return {"type": "http.request", "body": body}
    return Request({"type": "http", "state": {"is_admin": admin}}, receive)


@pytest.mark.anyio
async def test_every_connection_route_requires_admin():
    for route in (routes.start, routes.finish, routes.disconnect, routes.channels):
        with pytest.raises(HTTPException) as exc:
            await route(request())
        assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        routes.connection(request())
    assert exc.value.status_code == 403


@pytest.mark.anyio
async def test_invalid_request_does_not_echo_credentials():
    with pytest.raises(HTTPException) as exc:
        await routes.start(request(True, b'{"api_hash":"private-hash","phone":"private-number"}'))
    assert exc.value.status_code == 400
    assert "private-" not in exc.value.detail


def test_session_file_is_private_even_in_an_existing_directory():
    folder = telegram._path().parent
    folder.mkdir(mode=0o755)
    telegram._save({"api_id": 42, "api_hash": "a" * 32, "session": "saved"})
    assert telegram._path().stat().st_mode & 0o777 == 0o600
    assert folder.stat().st_mode & 0o777 == 0o700


@pytest.mark.anyio
async def test_expired_pending_login_requests_a_new_code(monkeypatch):
    pending = telegram.PendingLogin(42, "a" * 32, "+441234567890", "pending", "code-hash", time.monotonic() - 1)
    monkeypatch.setattr(telegram, "_pending", pending)
    with pytest.raises(telegram.TelegramConnectionError, match="new Telegram sign-in code"):
        await telegram.finish_login(code="12345")
    assert telegram._pending is None


@pytest.mark.anyio
async def test_password_step_keeps_then_saves_the_session(monkeypatch):
    pending = telegram.PendingLogin(42, "a" * 32, "+441234567890", "pending", "code-hash", time.monotonic() + 60)
    monkeypatch.setattr(telegram, "_pending", pending)

    class Client:
        session = type("Session", (), {"save": lambda self: "saved"})()

        async def sign_in(self, **kwargs):
            if "code" in kwargs:
                raise errors.SessionPasswordNeededError(request=None)
            assert kwargs["password"] == "example-password"

    @asynccontextmanager
    async def client(*args):
        yield Client()

    monkeypatch.setattr(telegram, "_client", client)
    assert await telegram.finish_login(code="12345") == "password_required"
    assert not telegram._path().exists()
    assert await telegram.finish_login(password="example-password") == "connected"
    assert telegram._load()["session"] == "saved"


@pytest.mark.anyio
async def test_disconnect_removes_local_session_if_telegram_is_offline(monkeypatch):
    telegram._save({"api_id": 42, "api_hash": "a" * 32, "session": "saved"})

    @asynccontextmanager
    async def offline(**kwargs):
        raise telegram.TelegramConnectionError("offline")
        yield

    monkeypatch.setattr(telegram, "_client", offline)
    with pytest.raises(HTTPException) as exc:
        await routes.disconnect(request(True))
    assert exc.value.status_code == 502
    assert not telegram._path().exists()


def test_damaged_session_requests_reconnection():
    path = telegram._path()
    path.parent.mkdir()
    path.write_text('{"session":"missing credentials"}', encoding="utf-8")
    with pytest.raises(telegram.TelegramConnectionError, match="Reconnect"):
        telegram._load()


def test_channel_link_uses_the_starting_post(monkeypatch):
    from toolkit import telegram_channel

    monkeypatch.setattr(telegram_channel, "first_post", lambda channel, last: 321
                        if (channel, last) == (-1001234, 20) else 0)
    assert routes.channel_link("-1001234", request(True), 20) == {
        "url": "https://t.me/c/1234?from=321"}
    with pytest.raises(HTTPException) as exc:
        routes.channel_link("-1001234", request(True), 501)
    assert exc.value.status_code == 400
