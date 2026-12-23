"""Connection to Telegram using an administrator's own application and account.

The persistent session grants account access. It is kept in a private directory
on the data volume and never returned by a route or copied into job parameters.
"""

import asyncio
from base64 import b64encode
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import tempfile
import time

import qrcode
from qrcode.image.pure import PyPNGImage
from telethon import TelegramClient, errors, functions, utils
from telethon.sessions import StringSession
from telethon.tl.types import Channel, auth

from core.constants import DB_PATH


logger = logging.getLogger(__name__)


class TelegramConnectionError(RuntimeError):
    """A Telegram error safe to show in the UI."""


@dataclass(repr=False)
class PendingLogin:
    api_id: int
    api_hash: str
    phone: str
    session: str
    phone_code_hash: str
    expires: float
    needs_password: bool = False
    password_help: str = ""


_pending: PendingLogin | None = None
_login_lock = asyncio.Lock()
_qr_task: asyncio.Task | None = None
_qr_image = ""
_qr_error = ""


def _path() -> Path:
    return DB_PATH.parent / "telegram" / "connection.json"


def _save(connection: dict) -> None:
    path = _path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temp:
        scratch = Path(temp.name)
        try:
            json.dump(connection, temp)
            temp.close()
            os.replace(scratch, path)
        finally:
            scratch.unlink(missing_ok=True)


def _load() -> dict:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or set(data) != {"api_id", "api_hash", "session"}
                or type(data["api_id"]) is not int or not 0 < data["api_id"] <= 2147483647
                or not isinstance(data["api_hash"], str) or len(data["api_hash"]) != 32
                or not isinstance(data["session"], str) or not data["session"]):
            raise ValueError("Invalid saved credentials")
        return data
    except FileNotFoundError:
        raise TelegramConnectionError("Connect a Telegram account in Settings first.") from None
    except (ValueError, OSError):
        raise TelegramConnectionError("The saved Telegram session is unreadable. Reconnect in Settings.") from None


@asynccontextmanager
async def _client(api_id: int, api_hash: str, session: str, *, receive_updates: bool = False):
    try:
        # Accounts live in different data centres, and the wrong one answers "ask over
        # there", which Telethon counts as a failed attempt. With no retries it moved
        # house and never asked again. raise_last_call_error keeps the real reason too.
        client = TelegramClient(StringSession(session), api_id, api_hash, receive_updates=receive_updates,
                                connection_retries=0, request_retries=2, flood_sleep_threshold=0,
                                raise_last_call_error=True)
    except (ValueError, TypeError):
        raise TelegramConnectionError("The saved Telegram session is invalid. Reconnect in Settings.") from None
    try:
        async with asyncio.timeout(30):
            await client.connect()
        yield client
    except errors.FloodWaitError as exc:
        raise TelegramConnectionError(f"Telegram asks you to wait {exc.seconds} seconds before trying again.") from None
    except errors.ApiIdInvalidError:
        raise TelegramConnectionError("Telegram did not accept the API ID or hash.") from None
    except errors.PhoneNumberInvalidError:
        raise TelegramConnectionError("Telegram did not accept the phone number.") from None
    except errors.PhoneCodeExpiredError:
        raise TelegramConnectionError("That Telegram code expired. Request a new one.") from None
    except (errors.RPCError, OSError, TimeoutError):
        raise TelegramConnectionError("Telegram could not complete the request. Try again or reconnect.") from None
    finally:
        await client.disconnect()


@asynccontextmanager
async def connected_client():
    """Open the configured account for one operation on the caller's event loop."""
    async with _client(**_load()) as client:
        if not await client.is_user_authorized():
            raise TelegramConnectionError("Reconnect your Telegram account in Settings.")
        yield client


# Telegram picks how the code travels, and says so. The page passes it on, or people
# watch the wrong screen. Anything missing from here cannot reach a self-hosted app.
_DELIVERY = {
    auth.SentCodeTypeApp: "Telegram sent the code to the Telegram app on your other devices. "
                          "Look for a chat called Telegram, and check Archived too.",
    auth.SentCodeTypeSms: "Telegram sent the code by text message.",
    auth.SentCodeTypeSmsWord: "Telegram sent a word by text message. Enter it as the code.",
    auth.SentCodeTypeSmsPhrase: "Telegram sent a phrase by text message. Enter it as the code.",
    auth.SentCodeTypeCall: "Telegram is calling your phone to read out the code.",
    auth.SentCodeTypeFlashCall: "Telegram is ringing your phone. The code is the number that calls.",
    auth.SentCodeTypeMissedCall: "Telegram is ringing your phone. The code is the last digits of the number that calls.",
    auth.SentCodeTypeEmailCode: "Telegram sent the code to your Telegram login email address.",
    auth.SentCodeTypeFragmentSms: "Telegram sent the code to your anonymous number on fragment.com.",
}


async def _cancel_qr() -> None:
    global _qr_task, _qr_image, _qr_error
    if _qr_task is not None and not _qr_task.done():
        _qr_task.cancel()
        await asyncio.gather(_qr_task, return_exceptions=True)
    _qr_task = None
    _qr_image = _qr_error = ""


async def _password_help(client) -> str:
    """What to tell someone who has forgotten they ever set a two-step password."""
    try:
        async with asyncio.timeout(15):
            details = await client(functions.account.GetPasswordRequest())
    except Exception as exc:
        logger.warning("Telegram password details unavailable (%s)", type(exc).__name__)
        details = None
    if details is not None:
        logger.warning("Telegram asked for a two-step password (account has one: %s)", bool(details.has_password))
        if not details.has_password:
            return ("Telegram asked for a two-step password, yet says this account does not have one. "
                    "Press Disconnect, then start again.")
    hint = f' Your hint is "{details.hint}".' if details is not None and details.hint else ""
    return ("Telegram says this account has a two-step verification password." + hint
            + " Forgotten it? In Telegram on your phone, open Settings, Privacy and Security, Two-Step Verification.")


async def _scan_qr(api_id: int, api_hash: str) -> None:
    global _pending, _qr_image, _qr_error
    try:
        async with asyncio.timeout(300), _client(api_id, api_hash, "", receive_updates=True) as client:
            try:
                await _wait_for_qr(client)
            except errors.SessionPasswordNeededError:
                _pending = PendingLogin(api_id, api_hash, "", client.session.save(), "",
                                        time.monotonic() + 300, needs_password=True,
                                        password_help=await _password_help(client))
            else:
                _save({"api_id": api_id, "api_hash": api_hash, "session": client.session.save()})
    except TimeoutError:
        _qr_error = "The Telegram QR sign-in expired. Start again to scan a new code."
    except TelegramConnectionError as exc:
        _qr_error = str(exc)
    except Exception as exc:
        # Do not expose or log raw responses, which may contain login tokens.
        logger.warning("Telegram QR sign-in failed (%s)", type(exc).__name__)
        _qr_error = "Telegram returned an unexpected sign-in response. Start again or sign in with a code."
    finally:
        _qr_image = ""


async def _wait_for_qr(client) -> None:
    global _qr_image
    qr = await client.qr_login()
    while True:
        # A scan can land while the token is being renewed. Telethon exposes
        # token properties only for LoginToken, but keeps every export response.
        response = qr._resp
        if isinstance(response, auth.LoginTokenMigrateTo):
            await client._switch_dc(response.dc_id)
            response = await client(functions.auth.ImportLoginTokenRequest(response.token))
        if isinstance(response, auth.LoginTokenSuccess):
            await client._on_login(response.authorization.user)
            return
        if not isinstance(response, auth.LoginToken):
            raise TelegramConnectionError("Telegram returned an unexpected QR sign-in response.")

        remaining = (qr.expires - datetime.now(timezone.utc)).total_seconds()
        if remaining > 0:
            image = BytesIO()
            qrcode.make(qr.url, image_factory=PyPNGImage).save(image)
            _qr_image = b64encode(image.getvalue()).decode("ascii")
            try:
                await qr.wait(timeout=remaining)
                return
            except TimeoutError:
                _qr_image = ""
        # A server clock running fast sees every code as expired; do not hammer Telegram over it.
        await asyncio.sleep(1)
        await qr.recreate()


async def start_qr(api_id: int, api_hash: str) -> None:
    global _pending, _qr_task
    async with _login_lock:
        await _cancel_qr()
        _pending = None
        _qr_task = asyncio.create_task(_scan_qr(api_id, api_hash))


async def cancel_qr() -> str:
    global _pending
    async with _login_lock:
        await _cancel_qr()
        if _pending is not None and not _pending.phone:
            _pending = None
        return status()


def qr_status() -> dict:
    if _qr_error:
        raise TelegramConnectionError(_qr_error)
    current = status()
    return {"status": current, "image": _qr_image if current == "qr_required" else "",
            "message": password_help()}


def password_help() -> str:
    return _pending.password_help if _pending and status() == "password_required" else ""


async def start_login(api_id: int, api_hash: str, phone: str) -> str:
    """Request a code and return where Telegram says it sent it."""
    global _pending
    async with _login_lock:
        await _cancel_qr()
        _pending = None
        async with _client(api_id, api_hash, "") as client:
            async with asyncio.timeout(30):
                sent = await client.send_code_request(phone)
            method = type(sent.type)
            print(f"[telegram] sign-in code requested, delivery: {method.__name__}")
            if method not in _DELIVERY:
                raise TelegramConnectionError(
                    f"Telegram will not send this app a code yet ({method.__name__}). "
                    "Sign in to the official Telegram app with this number first, then try again.")
            _pending = PendingLogin(api_id, api_hash, phone, client.session.save(),
                                    sent.phone_code_hash, time.monotonic() + 300)
            return _DELIVERY[method]


async def finish_login(*, code: str = "", password: str = "") -> str:
    global _pending
    async with _login_lock:
        pending = _pending
        if pending is None or pending.expires <= time.monotonic():
            _pending = None
            raise TelegramConnectionError("Request a new Telegram sign-in code.")
        if pending.needs_password and not password or not pending.needs_password and not code:
            raise TelegramConnectionError("Enter the requested Telegram sign-in code or password.")
        async with _client(pending.api_id, pending.api_hash, pending.session) as client:
            try:
                async with asyncio.timeout(30):
                    if pending.needs_password:
                        await client.sign_in(password=password)
                    else:
                        await client.sign_in(phone=pending.phone, code=code, phone_code_hash=pending.phone_code_hash)
            except errors.SessionPasswordNeededError:
                pending.needs_password = True
                pending.session = client.session.save()
                pending.password_help = await _password_help(client)
                return "password_required"
            except errors.PhoneCodeExpiredError:
                _pending = None
                raise
            except (errors.PhoneCodeInvalidError, errors.PasswordHashInvalidError):
                raise TelegramConnectionError("Telegram did not accept the code or password.") from None
            _save({"api_id": pending.api_id, "api_hash": pending.api_hash, "session": client.session.save()})
            _pending = None
            return "connected"


def status() -> str:
    if _qr_task is not None and not _qr_task.done():
        return "qr_required"
    if _pending and _pending.expires > time.monotonic():
        return "password_required" if _pending.needs_password else "code_required"
    return "connected" if _path().is_file() else "disconnected"


async def disconnect() -> None:
    global _pending
    async with _login_lock:
        await _cancel_qr()
        _pending = None
        if not _path().is_file():
            return
        try:
            async with _client(**_load()) as client:
                async with asyncio.timeout(30):
                    await client.log_out()
        finally:
            _path().unlink(missing_ok=True)


async def channels() -> list[dict]:
    async with connected_client() as client:
        async with asyncio.timeout(45):
            return [{"id": str(utils.get_peer_id(dialog.entity)), "title": dialog.name}
                    async for dialog in client.iter_dialogs()
                    if isinstance(dialog.entity, Channel) and dialog.entity.broadcast
                    and not dialog.entity.left]
