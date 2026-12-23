"""Offline coverage of Telegram account management."""

import time
from contextlib import asynccontextmanager

import pytest
from fastapi import HTTPException, Request, Response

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
        routes.connection(request(), Response())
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


@pytest.mark.anyio
async def test_sign_in_asks_again_at_the_right_data_centre(monkeypatch):
    """The first live sign-in crashed: told "wrong data centre", it moved there and never asked again."""
    import asyncio
    from types import SimpleNamespace
    from telethon import TelegramClient
    from telethon.tl.types import auth

    moved, asked = [], []

    class Sender:
        def send(self, sent, ordered=False):
            asked.append(sent)
            future = asyncio.get_running_loop().create_future()
            if not moved:
                future.set_exception(errors.PhoneMigrateError(request=sent, capture=4))
            else:
                future.set_result(SimpleNamespace(type=auth.SentCodeTypeApp(length=5), phone_code_hash="code-hash"))
            return future

    async def connect(self):
        self._sender = Sender()

    async def disconnect(self):
        pass

    async def switch(self, new_dc):
        moved.append(new_dc)

    async def unauthorised(self):
        return False

    monkeypatch.setattr(TelegramClient, "connect", connect)
    monkeypatch.setattr(TelegramClient, "disconnect", disconnect)
    monkeypatch.setattr(TelegramClient, "_switch_dc", switch)
    monkeypatch.setattr(TelegramClient, "is_user_authorized", unauthorised)

    delivery = await telegram.start_login(42, "a" * 32, "+441234567890")

    assert "Telegram app" in delivery
    assert moved == [4]
    assert len(asked) == 2
    assert telegram.status() == "code_required"


@pytest.mark.anyio
async def test_a_telegram_outage_is_told_in_plain_words(monkeypatch):
    async def connect(self):
        pass

    async def outage(self, phone):
        raise errors.ServerError(request=None, message="RPC_CALL_FAIL", code=500)

    monkeypatch.setattr(telegram.TelegramClient, "connect", connect)
    monkeypatch.setattr(telegram.TelegramClient, "disconnect", connect)
    monkeypatch.setattr(telegram.TelegramClient, "send_code_request", outage)
    with pytest.raises(telegram.TelegramConnectionError, match="could not complete"):
        await telegram.start_login(42, "a" * 32, "+441234567890")


@pytest.mark.anyio
async def test_a_code_that_cannot_arrive_is_not_promised(monkeypatch):
    from types import SimpleNamespace
    from telethon.tl.types import auth

    async def nothing(self):
        pass

    async def no_code(self, phone):
        return SimpleNamespace(type=auth.SentCodeTypeSetUpEmailRequired(), phone_code_hash="code-hash")

    monkeypatch.setattr(telegram.TelegramClient, "connect", nothing)
    monkeypatch.setattr(telegram.TelegramClient, "disconnect", nothing)
    monkeypatch.setattr(telegram.TelegramClient, "send_code_request", no_code)
    with pytest.raises(telegram.TelegramConnectionError, match="official Telegram app"):
        await telegram.start_login(42, "a" * 32, "+441234567890")
    assert telegram.status() == "disconnected"


@pytest.mark.anyio
@pytest.mark.parametrize("needs_password", [False, True])
@pytest.mark.parametrize("outcome", ["notification", "renewal_migrate", "renewal_success"])
async def test_qr_renews_and_saves_the_session(monkeypatch, needs_password, outcome):
    import asyncio
    from base64 import b64decode
    from contextlib import asynccontextmanager
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from telethon import functions, types
    from telethon.tl.custom.qrlogin import QRLogin

    ready = asyncio.Event()
    scanned = asyncio.Event()
    issued = 0
    moved = []

    class Client:
        api_id = 42
        api_hash = "a" * 32
        session = SimpleNamespace(save=lambda: f"session-dc-{moved[-1] if moved else 2}")

        async def __call__(self, request):
            nonlocal issued
            if isinstance(request, functions.account.GetPasswordRequest):
                return SimpleNamespace(has_password=True, hint="first pet")
            imported = isinstance(request, functions.auth.ImportLoginTokenRequest)
            renewed = issued == 2 and outcome == "renewal_success"
            if imported or renewed:
                if imported:
                    assert request.token == b"migration-token"
                if needs_password:
                    raise errors.SessionPasswordNeededError(request)
                return types.auth.LoginTokenSuccess(SimpleNamespace(user=object()))
            if scanned.is_set() or (issued == 2 and outcome == "renewal_migrate"):
                return types.auth.LoginTokenMigrateTo(4, b"migration-token")
            issued += 1
            lifetime = 10 if issued == 2 and outcome == "notification" else 0.15
            return types.auth.LoginToken(
                datetime.now(timezone.utc) + timedelta(seconds=lifetime),
                b"qr-token",
            )

        def add_event_handler(self, handler, event):
            self.handler = handler
            if issued == 2:
                ready.set()

        def remove_event_handler(self, handler):
            pass

        async def _switch_dc(self, dc):
            moved.append(dc)

        async def _on_login(self, user):
            pass

        async def qr_login(self):
            qr = QRLogin(self, [])
            await qr.recreate()
            return qr

    client = Client()

    @asynccontextmanager
    async def connect(api_id, api_hash, session, *, receive_updates):
        assert receive_updates
        yield client

    monkeypatch.setattr(telegram, "_client", connect)
    try:
        await telegram.start_qr(42, "a" * 32)
        await asyncio.wait_for(ready.wait(), timeout=5)
        result = telegram.qr_status()
        assert result["status"] == "qr_required"
        assert b64decode(result["image"]).startswith(b"\x89PNG")
        if outcome == "notification":
            scanned.set()
            await client.handler(None)
        await asyncio.wait_for(telegram._qr_task, timeout=5)
        expected_session = "session-dc-4" if outcome != "renewal_success" else "session-dc-2"
        assert moved == ([4] if outcome != "renewal_success" else [])
        if needs_password:
            result = telegram.qr_status()
            assert (result["status"], result["image"]) == ("password_required", "")
            assert 'Your hint is "first pet"' in result["message"]
            assert "Two-Step Verification" in routes.connection(request(True), Response())["message"]
            assert telegram._pending.session == expected_session
        else:
            assert telegram.qr_status() == {"status": "connected", "image": "", "message": ""}
            assert telegram._load()["session"] == expected_session
    finally:
        await telegram._cancel_qr()


@pytest.mark.anyio
async def test_cancelling_qr_closes_the_client_without_removing_a_saved_session(monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager

    connected = asyncio.Event()
    closed = asyncio.Event()

    @asynccontextmanager
    async def connect(*args, **kwargs):
        connected.set()
        try:
            await asyncio.Future()
            yield
        finally:
            closed.set()

    monkeypatch.setattr(telegram, "_client", connect)
    telegram._save({"api_id": 42, "api_hash": "a" * 32, "session": "saved"})
    await telegram.start_qr(42, "a" * 32)
    await asyncio.wait_for(connected.wait(), timeout=2)
    assert await telegram.cancel_qr() == "connected"
    assert closed.is_set()
    assert telegram.qr_status() == {"status": "connected", "image": "", "message": ""}


@pytest.mark.anyio
async def test_unexpected_qr_error_reports_only_its_type(monkeypatch, caplog):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    async def broken_export():
        raise ValueError("private-token")

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield SimpleNamespace(qr_login=broken_export)

    monkeypatch.setattr(telegram, "_client", connect)
    try:
        await telegram.start_qr(42, "a" * 32)
        await telegram._qr_task
        with pytest.raises(telegram.TelegramConnectionError, match="unexpected sign-in response"):
            telegram.qr_status()
        assert "ValueError" in caplog.text
        assert "private-token" not in caplog.text
    finally:
        await telegram.cancel_qr()


@pytest.mark.anyio
@pytest.mark.parametrize("details, expected", [
    ({"has_password": True, "hint": None}, "has a two-step verification password. Forgotten"),
    ({"has_password": False, "hint": None}, "does not have one"),
    (None, "Two-Step Verification"),
])
async def test_password_help_matches_what_telegram_says(details, expected):
    from types import SimpleNamespace

    async def client(_request):
        if details is None:
            raise ConnectionError("gone")
        return SimpleNamespace(**details)

    assert expected in await telegram._password_help(client)
