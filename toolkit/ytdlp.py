"""
MusicGrabber - YouTube / yt-dlp Operations

The yt-dlp toolkit: cookie handling, bot backoff, retries and stream URLs.
Playlists, long-form splitting, album URLs and both yt-dlp sources (YouTube
and SoundCloud, in sources/) use it, which is why it is not simply "the
YouTube source". Result scoring lives in scoring.py.
"""

import os
import re
import random
import subprocess
import threading
import time
from pathlib import Path
from typing import NamedTuple

from core.constants import (
    BOT_BACKOFF_MIN_SECONDS, BOT_BACKOFF_MAX_SECONDS,
    COOKIES_FILE, TIMEOUT_YTDLP_PREVIEW,
    YTDLP_403_MAX_RETRIES, YTDLP_403_RETRY_DELAY,
    YTDLP_PLAYER_CLIENT,
)
from core.settings import get_setting, get_setting_int


# YouTube bot/backoff state
_bot_backoff_until = 0.0
_bot_backoff_lock = threading.Lock()
_cookies_disabled_until = 0.0
_cookies_lock = threading.Lock()


def _has_valid_cookie_entries(cookies_text: str) -> bool:
    """Check for at least one Netscape-format cookie entry (tabs-separated)."""
    for raw_line in cookies_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # Netscape format can prefix HttpOnly entries with "#HttpOnly_"
        if line.startswith("#HttpOnly_"):
            if line.count("\t") >= 6:
                return True
            continue
        # Skip comments
        if line.startswith("#"):
            continue
        if line.count("\t") >= 6:
            return True
    return False


def _cookie_lines_for_domain_check(cookies_text: str) -> list[str]:
    """Return cookie lines (including HttpOnly-prefixed entries) for domain checks."""
    lines = []
    for raw_line in cookies_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#HttpOnly_"):
            lines.append(line)
            continue
        if line.startswith("#"):
            continue
        lines.append(line)
    return lines


# Auth cookies are the ones that actually matter for YouTube login. Session/state
# cookies (ST-*, CONSISTENCY, YSC, etc.) are ephemeral noise and don't gate access.
_AUTH_COOKIE_NAMES = {
    "SID", "HSID", "SSID", "APISID", "SAPISID",
    "__Secure-1PSID", "__Secure-3PSID",
    "__Secure-1PAPISID", "__Secure-3PAPISID",
    "__Secure-1PSIDTS", "__Secure-3PSIDTS",
    "__Secure-1PSIDCC", "__Secure-3PSIDCC",
    "LOGIN_INFO",
}


def get_user_cookies_file(user_id: str | None = None) -> "Path":
    """Return the cookie file path for a user, or the global default.

    Per-user cookie files live alongside the global one as cookies-{user_id}.txt.
    Falls back to the global COOKIES_FILE when no user_id is provided.
    """
    if user_id:
        return COOKIES_FILE.parent / f"cookies-{user_id}.txt"
    return COOKIES_FILE


def get_cookies_expiry(cookies_text: str) -> int | None:
    """Return the soonest expiry Unix timestamp among auth cookies, or None if
    no expiry info is found (session cookies with expiry=0 are ignored)."""
    soonest = None
    for raw_line in cookies_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        # Strip #HttpOnly_ prefix so the tab-split works normally
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        name = parts[5]
        if name not in _AUTH_COOKIE_NAMES:
            continue
        try:
            expiry = int(parts[4])
        except ValueError:
            continue
        if expiry <= 0:
            continue  # Session cookie  -  no fixed expiry
        if soonest is None or expiry < soonest:
            soonest = expiry
    return soonest


def clear_expired_cookies(user_id: str | None = None) -> bool:
    """Delete cookies from settings if all auth cookies have expired.

    When user_id is provided, checks and clears that user's cookies.
    Returns True if cookies were cleared, False otherwise.
    """
    from core.settings import get_setting, set_setting, set_user_setting
    cookies_text = get_setting("youtube_cookies", "", user_id=user_id)
    if not cookies_text.strip():
        return False
    expiry = get_cookies_expiry(cookies_text)
    if expiry is None:
        return False
    if time.time() < expiry:
        return False
    # Every auth cookie has expired  -  bin them. Clear the same scope we read,
    # or we wipe the global setting and leave the expired ones exactly where
    # they were, which is the worst of both worlds.
    print("YouTube cookies have expired  -  clearing from settings")
    if user_id:
        set_user_setting(user_id, "youtube_cookies", "")
    else:
        set_setting("youtube_cookies", "")
    _sync_cookies_file(user_id=user_id)
    return True


def _sync_cookies_file(user_id: str | None = None):
    """Write YouTube cookies from settings to the cookie file on disk.

    When a user_id is provided, syncs to the per-user cookies file.
    Without a user_id, syncs the global cookies file.
    Called when settings are saved and at startup.
    """
    cookie_file = get_user_cookies_file(user_id)
    cookies = get_setting("youtube_cookies", "", user_id=user_id)
    if cookies.strip():
        if not _has_valid_cookie_entries(cookies):
            # Avoid writing invalid cookie data that can break yt-dlp
            if cookie_file.exists():
                cookie_file.unlink()
            return
        cookie_file.parent.mkdir(parents=True, exist_ok=True)
        # It is a jar of live session cookies, so keep it to ourselves, and from
        # the moment it exists rather than a moment later. The chmod covers a
        # file that predates this and so kept whatever umask gave it.
        fd = os.open(cookie_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(cookies)
        try:
            cookie_file.chmod(0o600)
        except OSError:
            pass
    elif cookie_file.exists():
        cookie_file.unlink()


def resolve_cookie_file(
    user_id: str | None = None, *, allow_global_fallback: bool = True
) -> "Path | None":
    """Return the cookie file we would actually hand yt-dlp, or None.

    Per-user file wins if it exists and has content; otherwise the global one.
    Ignores the cooldown window, so callers that must be authenticated can ask
    "do we have cookies at all?" separately from "are we currently trusting
    them?".

    With allow_global_fallback off, a named user gets their own cookies or
    nothing. Borrowing the global jar is a fine rescue on an ordinary download,
    where the worst case is somebody else's Premium bitrate, and quietly wrong
    on a personalised playlist, where the answer returned is a stranger's taste
    presented as yours (issue #95).
    """
    cookie_file = get_user_cookies_file(user_id)
    own = cookie_file.exists() and cookie_file.stat().st_size > 0
    if user_id and not own:
        # Before the sync was scoped, saving cookies wrote the global file and
        # left the user's own one missing. Rebuild it from the setting that was
        # saved correctly all along, rather than making everyone re-export.
        # Best effort: if the settings lookup falls over we simply have no
        # per-user cookies, which is what we already believed.
        try:
            _sync_cookies_file(user_id=user_id)
            own = cookie_file.exists() and cookie_file.stat().st_size > 0
        except Exception:
            pass
    if not own:
        if user_id and not allow_global_fallback:
            return None
        cookie_file = COOKIES_FILE
    if cookie_file.exists() and cookie_file.stat().st_size > 0:
        return cookie_file
    return None


# YouTube Music hands every account the *same* playlist id for its personalised
# mixes and serves different tracks depending on who is asking. That is why an
# anonymous request does not 404, it just quietly returns a stranger's taste,
# which is exactly how issue #95 happened. These ids are only meaningful with
# the owner's cookies attached.
#
# Deliberately NOT listed: RDCLAK5uy_* (editorial YTM playlists, identical for
# everyone) and RDMM* (radio seeded from a video, fine anonymously).
_PERSONALISED_YT_PLAYLIST_IDS = frozenset({
    "LM",  # Liked Music / Your Likes
    "WL",  # Watch Later
})
_PERSONALISED_YT_PLAYLIST_PREFIXES = (
    "RDTMAK5uy_",  # My Supermix, Discover Mix, New Release Mix, daily discovery
)


def is_personalised_youtube_playlist(url: str, playlist_id: str | None = None) -> bool:
    """True when a YouTube/YouTube Music playlist is tied to a signed-in account.

    Such a playlist has no honest anonymous answer, so callers should insist on
    cookies rather than accept whatever YouTube offers a logged-out stranger.
    """
    if not playlist_id:
        match = re.search(r'list=([a-zA-Z0-9_-]+)', url or "")
        playlist_id = match.group(1) if match else ""
    if playlist_id in _PERSONALISED_YT_PLAYLIST_IDS:
        return True
    return playlist_id.startswith(_PERSONALISED_YT_PLAYLIST_PREFIXES)


def _ytdlp_base_args(user_id: str | None = None, *, require_cookies: bool = False):
    """Return common yt-dlp arguments (cookies, optional player-client override).
    These should be prepended after 'yt-dlp' in every command.

    When user_id is provided, the per-user cookie file is used if it exists
    and has content; otherwise falls back to the global cookie file.

    With require_cookies, the caller is telling us the request is meaningless
    without an authenticated session, so the temporary cookie cooldown is
    ignored and the global jar is no longer an acceptable stand-in for a named
    user's own cookies. An anonymous answer to "what is in *my* personalised
    playlist" is not a degraded answer, it is somebody else's answer, and so is
    the answer another user's cookies would give. We would rather fail.
    """
    args = []
    if require_cookies or _cookies_allowed():
        cookie_file = resolve_cookie_file(
            user_id, allow_global_fallback=not require_cookies
        )
        if cookie_file:
            args.extend(["--cookies", str(cookie_file)])
    if YTDLP_PLAYER_CLIENT:
        args.extend(["--extractor-args", f"youtube:player_client={YTDLP_PLAYER_CLIENT}"])
    return args


# A standalone 403, not three digits inside a SoundCloud track ID such as
# 2440312345, which used to count as a bot block all by itself.
_STATUS_403_RE = re.compile(r"(?<!\d)403(?!\d)")


def _is_ytdlp_403(stderr: str) -> bool:
    """Check if yt-dlp stderr indicates a YouTube 403/bot-block error."""
    lower = stderr.lower()
    return bool(_STATUS_403_RE.search(lower)) or "forbidden" in lower or "sign in to confirm" in lower


def _strip_cookies_args(cmd: list[str]) -> list[str]:
    """Return a command list with any --cookies args removed."""
    cleaned = []
    skip_next = False
    for arg in cmd:
        if skip_next:
            skip_next = False
            continue
        if arg == "--cookies":
            skip_next = True
            continue
        cleaned.append(arg)
    return cleaned


def _should_retry_without_cookies(stderr: str) -> bool:
    """Decide if a download failure likely stems from cookie/auth issues."""
    lower = stderr.lower()
    return (
        _is_ytdlp_403(stderr)
        or "downloaded file is empty" in lower
        or "http error 403" in lower
        # Cookies from premium/broken sessions can cause YouTube to return a
        # different format manifest where bestaudio/best finds nothing.
        # Retry without cookies  -  the cookieless manifest is usually saner.
        or "requested format is not available" in lower
    )


_YTDLP_DEFINITE_MISSING_SIGNS = (
    "private video",
    "private track",
    "video unavailable",
    "track unavailable",
    "has been removed",
    "no longer available",
    "http error 404",
    "http error 410",
    "not a valid url",
    "incomplete youtube id",
)

_YTDLP_TRANSIENT_SIGNS = (
    "http error 403",
    "forbidden",
    "http error 429",
    "too many requests",
    "http error 500",
    "http error 502",
    "http error 503",
    "http error 504",
    "timed out",
    "timeout",
    "unable to download webpage",
    "unable to download api page",
    "requested format is not available",
    "format manifest",
    "connection reset",
    "remote end closed connection",
    "remote disconnected",
    "temporary failure",
    "network is unreachable",
)


def classify_ytdlp_failure(stderr: str = "", *, timed_out: bool = False) -> str:
    """Classify a yt-dlp failure as ``transient``, ``missing`` or ``permanent``.

    The distinction is deliberately conservative. A definite private/deleted
    item is not improved by hammering the provider, while throttling, reduced
    manifests, gateway failures and network timeouts deserve a few bounded
    attempts. In particular, ``unable to download API page`` is transient: it
    describes a failed request, not proof that the requested media is absent.
    """
    if timed_out:
        return "transient"
    lower = (stderr or "").lower()
    if any(sign in lower for sign in _YTDLP_DEFINITE_MISSING_SIGNS):
        return "missing"
    if _is_ytdlp_403(stderr) or any(sign in lower for sign in _YTDLP_TRANSIENT_SIGNS):
        return "transient"
    return "permanent"


def run_ytdlp_with_retries(
    cmd: list[str],
    timeout_secs: int | float,
    *,
    max_retries: int = YTDLP_403_MAX_RETRIES,
    retry_delay: float = YTDLP_403_RETRY_DELAY,
    allow_cookie_fallback: bool = True,
    operation: str = "yt-dlp request",
    retry_forbidden: bool = True,
) -> tuple[subprocess.CompletedProcess | None, bool]:
    """Run any yt-dlp metadata/download command with one bounded policy.

    Transient failures retry with a short linear backoff. Definite missing,
    private or invalid media returns immediately. When cookies were involved
    and the final failure can plausibly be session-related, one cookieless
    retry cycle is allowed; success disables the suspect cookies temporarily.
    Returns ``(result, timed_out)`` so existing download callers retain their
    useful timeout-specific messages.

    ``retry_forbidden=False`` is for providers whose 403 is a firewall that
    will not change its mind in six seconds: the failure returns at once and
    leaves YouTube's bot backoff alone, since it was not YouTube that said no.
    """
    retries = max(0, int(max_retries))

    def _run_cycle(run_cmd: list[str]) -> tuple[subprocess.CompletedProcess | None, bool]:
        last_result = None
        timed_out = False
        for attempt in range(retries + 1):
            _sleep_if_botted()
            try:
                last_result = subprocess.run(
                    run_cmd,
                    capture_output=True,
                    text=True,
                    timeout=timeout_secs,
                )
                timed_out = False
            except subprocess.TimeoutExpired:
                last_result = None
                timed_out = True

            if last_result is not None and last_result.returncode == 0:
                return last_result, False

            stderr = last_result.stderr if last_result is not None else ""
            failure_kind = classify_ytdlp_failure(stderr, timed_out=timed_out)
            if failure_kind != "transient" or attempt >= retries:
                return last_result, timed_out
            if not retry_forbidden and _is_ytdlp_403(stderr):
                return last_result, timed_out

            if _is_ytdlp_403(stderr):
                _note_bot_block()
            pause = max(0.0, float(retry_delay)) * (attempt + 1)
            print(
                f"{operation} hit a transient provider failure; retrying "
                f"({attempt + 2}/{retries + 1}) in {pause:.1f}s"
            )
            if pause:
                time.sleep(pause)
        return last_result, timed_out

    result, timed_out = _run_cycle(cmd)
    if result is not None and result.returncode == 0:
        return result, False

    stderr = result.stderr if result is not None else ""
    used_cookies = "--cookies" in cmd
    cookie_candidate = timed_out or _should_retry_without_cookies(stderr)
    if allow_cookie_fallback and used_cookies and cookie_candidate:
        cookieless_cmd = _strip_cookies_args(cmd)
        cookieless_result, cookieless_timed_out = _run_cycle(cookieless_cmd)
        if cookieless_result is not None and cookieless_result.returncode == 0:
            print(f"{operation} succeeded without cookies; disabling suspect cookies temporarily")
            _note_cookie_failure()
        return cookieless_result, cookieless_timed_out

    if retry_forbidden and result is not None and _is_ytdlp_403(stderr):
        _note_bot_block()
    return result, timed_out


def _get_bot_backoff_window() -> tuple[float, float]:
    """Return (min,max) seconds for bot backoff, enforcing sane bounds."""
    min_seconds = float(get_setting_int("youtube_bot_backoff_min", BOT_BACKOFF_MIN_SECONDS))
    max_seconds = float(get_setting_int("youtube_bot_backoff_max", BOT_BACKOFF_MAX_SECONDS))
    if min_seconds < 0:
        min_seconds = 0.0
    if max_seconds < 0:
        max_seconds = 0.0
    if max_seconds < min_seconds:
        print(
            f"youtube_bot_backoff_min ({min_seconds}) exceeded max ({max_seconds}); "
            "swapping to enforce sane bounds."
        )
        min_seconds, max_seconds = max_seconds, min_seconds
    return min_seconds, max_seconds


def _note_bot_block() -> None:
    """Record bot-block and extend the global backoff window."""
    now = time.time()
    min_seconds, max_seconds = _get_bot_backoff_window()
    sleep_for = random.uniform(min_seconds, max_seconds) if max_seconds > 0 else 0
    with _bot_backoff_lock:
        global _bot_backoff_until
        _bot_backoff_until = max(_bot_backoff_until, now + sleep_for)


def _sleep_if_botted() -> None:
    """Sleep if a recent bot-block was detected to reduce request pressure."""
    with _bot_backoff_lock:
        wait_for = _bot_backoff_until - time.time()
    if wait_for > 0:
        time.sleep(wait_for)


def _cookies_allowed() -> bool:
    with _cookies_lock:
        return time.time() >= _cookies_disabled_until


def _note_cookie_failure(cooldown_seconds: int = 7200) -> None:
    """Disable cookie usage for a cooldown window after likely cookie-related failures."""
    with _cookies_lock:
        global _cookies_disabled_until
        _cookies_disabled_until = max(_cookies_disabled_until, time.time() + cooldown_seconds)


def stream_url(target_url: str, fmt: str, base_args: list[str] | None = None) -> str:
    """Ask yt-dlp for a directly playable stream URL (previews), without downloading.

    Raises RuntimeError when yt-dlp refuses, LookupError when it answers with
    nothing, and lets subprocess.TimeoutExpired through for the caller to report.
    """
    cmd = [
        "yt-dlp",
        *(base_args or []),
        "-f", fmt,
        "-g",  # Get URL only, don't download
        "--no-warnings",
        "--", target_url,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_YTDLP_PREVIEW)
    if result.returncode != 0:
        raise RuntimeError("Failed to get preview URL")
    audio_url = result.stdout.strip()
    if not audio_url:
        raise LookupError("No audio stream found")
    return audio_url


def youtube_watch_url(video_id: str) -> str:
    """The canonical URL for a YouTube video ID, the yt-dlp pipeline's ID-only jobs."""
    return f"https://www.youtube.com/watch?v={video_id}"


_YOUTUBE_WATCH_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}


def canonical_youtube_video_url(url: str) -> str | None:
    """A pasted YouTube watch or youtu.be link as its canonical watch URL, or None.

    Anything handed to yt-dlp from a request goes through here first, so the
    command only ever sees a URL we built, never an option or another host."""
    from urllib.parse import parse_qs, urlsplit

    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https"):
        return None
    if host == "youtu.be":
        video_id = parts.path.strip("/")
    elif host in _YOUTUBE_WATCH_HOSTS and parts.path == "/watch":
        video_id = (parse_qs(parts.query).get("v") or [""])[0]
    else:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        return None
    return youtube_watch_url(video_id)


class YouTubePlaylistLink(NamedTuple):
    playlist_id: str
    # Rebuilt from checked parts, keeping the host and any video that seeds a Mix.
    url: str


def youtube_playlist_link(url: str) -> YouTubePlaylistLink | None:
    """A YouTube /playlist or /watch link that names one playlist, or None.

    The whole text has to be the link. Finding a YouTube address somewhere in
    it is not enough: that let through yt-dlp options and addresses on the
    server's own network, with the YouTube part tacked on the end."""
    from urllib.parse import parse_qs, urlsplit

    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or host not in _YOUTUBE_WATCH_HOSTS:
        return None
    if parts.path not in ("/playlist", "/watch"):
        return None
    # Blanks kept, so a link that names two playlists or videos is refused even
    # when one of them is empty.
    query = parse_qs(parts.query, keep_blank_values=True)
    lists, videos = query.get("list") or [], query.get("v") or []
    if len(videos) > 1 or len(lists) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]+", lists[0]):
        return None
    playlist_id = lists[0]
    if parts.path == "/watch" and videos:
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", videos[0]):
            return None
        return YouTubePlaylistLink(playlist_id, f"https://{host}/watch?v={videos[0]}&list={playlist_id}")
    return YouTubePlaylistLink(playlist_id, f"https://{host}/playlist?list={playlist_id}")
