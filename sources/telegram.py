"""
MusicGrabber - Telegram, one post at a time

Delivers the file attached to a post in a watched channel. It is never
searched: a post is only ever asked for by the signed handle its watched
playlist pinned to the song (toolkit/telegram_channel.py).
"""

from pathlib import Path

from sources.base import Source
from toolkit import telegram_channel, telegram_connection


def _owns(url: str) -> bool:
    return telegram_channel.read_handle(url) is not None


def _download(source_url: str, output_path: Path, artist: str = "", title: str = "") -> Path:
    post = telegram_channel.read_handle(source_url)
    if post is None:
        raise RuntimeError("That Telegram post is not from the account connected now; refresh the playlist.")
    try:
        return telegram_channel.download_post(*post, output_path)
    except (ValueError, telegram_connection.TelegramConnectionError) as exc:
        exc.plain = str(exc)  # already fit for the Queue as it stands
        raise


def _health() -> tuple[bool, str]:
    if telegram_connection.status() == "connected":
        return True, ""
    return False, "no Telegram account connected"


SOURCE = Source(
    id="telegram",
    label="Telegram",
    badge="TG",
    colour="#229ed9",
    pipeline="direct",
    search=lambda query, limit: [],
    health=_health,
    owns_url=_owns,
    estimate_tier=lambda result: (0, False),
    max_per_search=0,
    download=_download,
    expected_hosts="a watched Telegram channel",
    pinned_only=True,
)
