"""
MusicGrabber - Telegram channels as watched playlists

The link is https://t.me/c/<channel>?from=<message>, made by the channel
picker: "start with the last 50 songs" is settled once, as the post to start
from, and every refresh reads from there. Each song is pinned to its own post,
so the channel's file is what gets downloaded (sources/telegram.py).
"""

import re
from urllib.parse import parse_qs, urlsplit

from fastapi import HTTPException

from platforms.base import Platform, PlaylistRead, length_item, with_details
from toolkit import telegram_channel
from toolkit.telegram_connection import TelegramConnectionError

_HOSTS = {"t.me", "www.t.me", "telegram.me"}
# Telegram marks a channel's id by putting -100 in front of it.
_MARK = "-100"


def channel_link(channel_id: int, first: int) -> str:
    return f"https://t.me/c/{str(channel_id).removeprefix(_MARK)}?from={first}"


def _parse(url: str) -> tuple[int, int] | None:
    parts = urlsplit(url)
    path = re.fullmatch(r"/c/(\d{1,16})/?", parts.path)
    first = parse_qs(parts.query).get("from", [""])[0]
    return (int(_MARK + path[1]), int(first)) if path and re.fullmatch(r"\d{1,12}", first) else None


def _match_playlist(url: str) -> str | None:
    try:
        host = urlsplit(url or "").hostname
    except ValueError:
        return None
    if host not in _HOSTS:
        return None
    if _parse(url) is None:
        raise HTTPException(400, "Add a Telegram channel from the picker in Settings, Connections, Telegram.")
    return url


def _read_playlist(url: str, user_id: str | None) -> PlaylistRead:
    channel_id, first = _parse(url)
    try:
        name, posts, nameless, partial = telegram_channel.audio_posts(channel_id, first)
        handles = [telegram_channel.handle(channel_id, post.message_id) for post in posts]
    except TelegramConnectionError as exc:
        # Not a 404: a channel out of reach today is not a playlist that has gone.
        raise HTTPException(502, str(exc)) from None
    warning = None
    if nameless:
        warning = f"Skipped {nameless} audio post{'s' * (nameless != 1)} with no artist and title to go by."
    return with_details(
        PlaylistRead([(p.artist, p.title) for p in posts], name, warning, handles, partial=partial),
        [length_item(p.artist, p.title, p.seconds) for p in posts],
    )


PLATFORMS = (
    Platform("telegram", match_playlist=_match_playlist, read_playlist=_read_playlist,
             append_only=True, admin_only=True, channel_link=channel_link),
)
