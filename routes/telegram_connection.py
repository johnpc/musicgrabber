"""Administrator controls for the optional Telegram account."""

from fastapi import APIRouter, HTTPException, Request, Response

from routes.common import _require_admin
from toolkit import telegram_connection as telegram

router = APIRouter(prefix="/api/telegram")


async def _credentials(request: Request) -> dict:
    # FastAPI's default validation errors echo invalid input. Parse secrets
    # here and return only fixed messages, including for malformed JSON.
    try:
        data = await request.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise HTTPException(400, "Invalid Telegram sign-in request.")
    return data


@router.get("/connection")
def connection(request: Request, response: Response):
    _require_admin(request)
    response.headers["Cache-Control"] = "no-store"
    return {"status": telegram.status(), "message": telegram.password_help()}


def _application(body: dict) -> tuple[int, str]:
    api_id, api_hash = body.get("api_id"), body.get("api_hash")
    if type(api_id) is not int or not 0 < api_id <= 2147483647:
        raise HTTPException(400, "Enter the API ID from my.telegram.org.")
    api_hash = api_hash.strip() if isinstance(api_hash, str) else ""
    if len(api_hash) != 32 or any(c not in "0123456789abcdefABCDEF" for c in api_hash):
        raise HTTPException(400, "Enter the API hash from my.telegram.org.")
    return api_id, api_hash


@router.post("/connection/qr")
async def start_qr(request: Request):
    _require_admin(request)
    await telegram.start_qr(*_application(await _credentials(request)))
    return {"status": "qr_required"}


@router.get("/connection/qr")
async def get_qr(request: Request, response: Response):
    _require_admin(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        return telegram.qr_status()
    except telegram.TelegramConnectionError as exc:
        raise HTTPException(400, str(exc)) from None


@router.delete("/connection/qr")
async def cancel_qr(request: Request):
    _require_admin(request)
    return {"status": await telegram.cancel_qr()}


@router.post("/connection/start")
async def start(request: Request):
    _require_admin(request)
    body = await _credentials(request)
    api_id, api_hash = _application(body)
    phone = body.get("phone")
    phone = phone.strip() if isinstance(phone, str) else ""
    if not phone.startswith("+") or not phone[1:].isascii() or not phone[1:].isdigit() or not 7 <= len(phone) <= 16:
        raise HTTPException(400, "Enter a phone number with its international dialling code.")
    try:
        delivery = await telegram.start_login(api_id, api_hash, phone)
    except telegram.TelegramConnectionError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"status": "code_required", "message": delivery}


@router.post("/connection/finish")
async def finish(request: Request):
    _require_admin(request)
    body = await _credentials(request)
    code, password = body.get("code", ""), body.get("password", "")
    if not isinstance(code, str) or not isinstance(password, str):
        raise HTTPException(400, "Enter your Telegram code or password.")
    try:
        result = await telegram.finish_login(code=code.strip(), password=password)
    except telegram.TelegramConnectionError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"status": result, "message": telegram.password_help()}


@router.delete("/connection")
async def disconnect(request: Request):
    _require_admin(request)
    try:
        await telegram.disconnect()
    except telegram.TelegramConnectionError:
        raise HTTPException(502, "Local session removed. Check active sessions in Telegram to revoke remote access.") from None
    return {"status": "disconnected"}


@router.get("/channels")
async def channels(request: Request):
    _require_admin(request)
    try:
        return {"channels": await telegram.channels()}
    except telegram.TelegramConnectionError as exc:
        raise HTTPException(409, str(exc)) from None


@router.get("/channels/{channel_id}/link")
def channel_link(channel_id: str, request: Request, last: int = 50):
    _require_admin(request)
    if (not channel_id.startswith("-100") or not channel_id[4:].isascii()
            or not channel_id[4:].isdigit() or len(channel_id) > 20 or not 1 <= last <= 500):
        raise HTTPException(400, "Choose a Telegram channel and between 1 and 500 recent posts.")
    from platforms import require
    from toolkit.telegram_channel import first_post

    make_link = require("telegram").channel_link
    if make_link is None:
        raise HTTPException(503, "Telegram channel links are unavailable.")
    try:
        channel = int(channel_id)
        return {"url": make_link(channel, first_post(channel, last))}
    except telegram.TelegramConnectionError as exc:
        raise HTTPException(409, str(exc)) from None
