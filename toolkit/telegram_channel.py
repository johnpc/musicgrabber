"""
MusicGrabber - Reading a Telegram channel's music

What platforms/telegram.py (a channel as a watched playlist) and
sources/telegram.py (one post's file) both need: listing a channel's audio
posts and fetching one of them, through the account connected in Settings.

A post is named by a handle, telegram://<channel>/<message>/<signature>. The
signature matters: the connected account is an administrator's own, and
without it any user of this server could ask for any post in any chat that
account can see, simply by counting.
"""

import asyncio
import hashlib
import hmac
import re
import threading
from dataclasses import dataclass
from pathlib import Path

from telethon import utils
from telethon.tl.types import InputMessagesFilterMusic

from toolkit import telegram_connection
from toolkit.audio_attachment import MAX_ATTACHMENT_BYTES, check_attachment
from toolkit.telegram_connection import TelegramConnectionError

# Newest audio posts read from one channel. Beyond this the read says it is partial.
MAX_POSTS = 2000
LIST_TIMEOUT = 180
DOWNLOAD_TIMEOUT = 1800

_HANDLE_RE = re.compile(r"^telegram://(-?\d{1,20})/(\d{1,12})/([0-9a-f]{32})$")
# "01. ", "07 - " and friends in front of a file name.
_TRACK_NUMBER_RE = re.compile(r"^\d{1,3}(?:\s*[.)]\s*|\s+-\s+)")
# "07-Seal-Kiss_From_A_Rose": track number, artist, title, underscores for spaces.
# All four signs are needed, and no third hyphen, or "07-Anti-Hero" becomes a song by Anti.
_COMPACT_NAME_RE = re.compile(r"^\d{1,3}-([^-\s]+)-([^-\s]+)$")

# One conversation with Telegram at a time: it bans accounts that behave like
# a crowd, and this one is somebody's own.
_one_at_a_time = threading.Lock()


@dataclass(frozen=True)
class Post:
    message_id: int
    artist: str
    title: str
    seconds: float | None
    url: str  # its handle


def _account() -> bytes:
    """The key handles are signed with, which is also which account is connected."""
    return hashlib.sha256(telegram_connection._load()["session"].encode()).digest()


def _signature(channel_id: int, message_id: int, key: bytes) -> str:
    return hmac.new(key, f"{channel_id}/{message_id}".encode(), hashlib.sha256).hexdigest()[:32]


def handle(channel_id: int, message_id: int, key: bytes | None = None) -> str:
    return f"telegram://{channel_id}/{message_id}/{_signature(channel_id, message_id, key or _account())}"


def read_handle(text: str, key: bytes | None = None) -> tuple[int, int] | None:
    """(channel, message) for a handle this server signed, else None."""
    match = _HANDLE_RE.match((text or "").strip())
    if not match:
        return None
    channel_id, message_id = int(match[1]), int(match[2])
    try:
        genuine = hmac.compare_digest(match[3], _signature(channel_id, message_id, key or _account()))
    except TelegramConnectionError:
        return None  # disconnected, so nothing here is ours to fetch
    return (channel_id, message_id) if genuine else None


def names_of(performer: str | None, title: str | None, file_name: str | None) -> tuple[str, str] | None:
    """(artist, title) from the file's own details, else from its name, else None."""
    performer, title = (performer or "").strip(), (title or "").strip()
    if performer and title:
        return performer, title
    stem = _TRACK_NUMBER_RE.sub("", Path(file_name or "").stem.replace("_", " ")).strip()
    for text in (title, stem):
        artist, dash, song = text.partition(" - ")
        if dash and artist.strip() and song.strip():
            return artist.strip(), song.strip()
    compact = _COMPACT_NAME_RE.match(Path(file_name or "").stem)
    if compact and "_" in compact[0]:
        artist, song = (part.replace("_", " ").strip() for part in compact.groups())
        if artist and song:
            return artist, song
    return None


async def _channel(client, channel_id: int):
    """The channel itself. The session keeps no address book, so it is looked
    up among the account's own chats, which is also the check that it may be read."""
    async for dialog in client.iter_dialogs():
        if utils.get_peer_id(dialog.entity) == channel_id:
            if getattr(dialog.entity, "noforwards", False):
                raise TelegramConnectionError("This channel's owner does not allow its posts to be saved.")
            return dialog.entity
    raise TelegramConnectionError("The connected Telegram account is not in that channel (any more).")


def _run(work, timeout: int, account: bytes | None = None):
    """Run one piece of work against the connected account, from any thread.

    Somebody may connect a different account meanwhile, so what came back only
    counts if the account is the same one after as before.
    """
    account = account or _account()

    async def session():
        async with telegram_connection.connected_client() as client:
            async with asyncio.timeout(timeout):
                return await work(client)

    with _one_at_a_time:
        result = asyncio.run(session())
    if _account() != account:
        raise TelegramConnectionError("The Telegram account changed part-way through; try again.")
    return result


def first_post(channel_id: int, last: int) -> int:
    """The message to start from so that the channel's `last` audio posts are read."""
    async def work(client):
        channel = await _channel(client, channel_id)
        oldest = 0
        async for message in client.iter_messages(channel, limit=last, filter=InputMessagesFilterMusic()):
            oldest = message.id
        if oldest:
            return oldest
        # No music yet: start with whatever is posted next.
        async for message in client.iter_messages(channel, limit=1):
            return message.id + 1
        return 1
    return _run(work, LIST_TIMEOUT)


def audio_posts(channel_id: int, first: int) -> tuple[str, list[Post], int, bool]:
    """(channel name, audio posts from `first` on, oldest first, how many of them
    named no song, whether older ones were left out).

    Always from the same first post, rather than from the last one read: a song
    whose download failed stays on the list and is tried again, and a busy day
    cannot push anything off the end.
    """
    account = _account()

    async def work(client):
        channel = await _channel(client, channel_id)
        posts, nameless, seen = [], 0, 0
        async for message in client.iter_messages(
            channel, limit=MAX_POSTS + 1, min_id=max(first - 1, 0), filter=InputMessagesFilterMusic(),
        ):
            seen += 1
            if seen > MAX_POSTS:
                break
            file = message.file
            names = names_of(file.performer, file.title, file.name) if file else None
            if names is None:
                nameless += 1
                continue
            posts.append(Post(message.id, *names, float(file.duration) if file.duration else None,
                              handle(channel_id, message.id, account)))
        posts.reverse()
        return utils.get_display_name(channel), posts, nameless, seen > MAX_POSTS
    return _run(work, LIST_TIMEOUT, account)


def download_post(url: str, output_path: Path) -> Path:
    """Fetch the file of the post this handle names beside `output_path`, once it has proved to be music.

    Named for what is in it, not for what the poster called it. Raises
    ValueError when it is not a whole song of about the length the post says.
    """
    account = _account()
    post = read_handle(url, account)
    if post is None:
        raise TelegramConnectionError("That Telegram post is not from the account connected now; refresh the playlist.")
    channel_id, message_id = post
    arrived = output_path.with_suffix(".attachment")

    async def work(client):
        channel = await _channel(client, channel_id)
        message = await client.get_messages(channel, ids=message_id)
        file = message.file if message else None
        if file is None:
            raise TelegramConnectionError("That Telegram post has gone, or no longer has a file.")
        if (file.size or 0) > MAX_ATTACHMENT_BYTES:
            raise TelegramConnectionError("That Telegram file is too big to be one song.")
        with arrived.open("wb") as target:
            await client.download_media(message, file=target)
        return file.duration

    try:
        claimed = _run(work, DOWNLOAD_TIMEOUT, account)
        return check_attachment(arrived, claimed)
    finally:
        arrived.unlink(missing_ok=True)
