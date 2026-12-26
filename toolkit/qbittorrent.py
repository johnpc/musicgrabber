"""
MusicGrabber - qBittorrent client

Prowlarr hands a torrent to qBittorrent and then forgets about it, as it does
with SABnzbd, so MusicGrabber asks qBittorrent itself: is the torrent there,
how far along, is anybody seeding it, and where are its files.

Read-only: nothing here adds, stops, removes or deletes a torrent. Prowlarr
adds them and the user owns them. The importer only ever copies files out, so
everything carries on seeding.

qBittorrent's Web API v2 (qBittorrent 4.1 and later). Many setups let their
own network in without a login; when one is set in Settings and qBittorrent
asks for it, MusicGrabber logs in and keeps the session cookie.
"""

import base64
import re
import threading
from dataclasses import dataclass

import httpx

from core.constants import TIMEOUT_QBITTORRENT_API
from core.settings import get_setting

# Still finding out what the torrent holds: a magnet without its metadata yet.
_FETCHING_METADATA = {"metaDL", "forcedMetaDL"}
# Downloaded and seeding (or stopped after finishing): the files are all there.
_FINISHED = {"uploading", "stalledUP", "queuedUP", "forcedUP", "stoppedUP", "pausedUP", "checkingUP"}

# Each server's session cookies, whatever they are called: "SID" up to 5.1,
# "QBT_SID_<port>" from 5.2.
_cookies: dict[str, dict[str, str]] = {}
_cookies_lock = threading.Lock()


@dataclass(frozen=True)
class Torrent:
    hash: str
    name: str
    # qBittorrent's own state: downloading, stalledDL, metaDL, queuedDL,
    # stoppedDL (pausedDL before 5.0), uploading, stalledUP, error, missingFiles...
    state: str
    progress: float          # 0 to 1
    downloaded: int          # bytes, this torrent's lifetime
    dlspeed: int             # bytes a second
    seeds: int               # seeds connected now
    availability: float      # complete copies among the peers it can see; -1 unknown
    eta: int                 # seconds; qBittorrent says 8640000 for never
    added_on: int            # epoch seconds
    content_path: str        # the folder (or single file), as qBittorrent sees it
    has_metadata: bool

    @property
    def fetching_metadata(self) -> bool:
        return not self.has_metadata or self.state in _FETCHING_METADATA

    @property
    def finished(self) -> bool:
        return self.progress >= 1 and self.state in _FINISHED


def qbittorrent_configured() -> bool:
    return bool((get_setting("qbittorrent_url") or "").strip())


def _login(client: httpx.Client, base: str, username: str, password: str) -> None:
    resp = client.post(f"{base}/api/v2/auth/login", data={"username": username, "password": password},
                       headers={"Referer": base})
    # 5.3 says yes with an empty 204 and no with a 401 (issue #106). Older ones
    # answer 200 both ways, "Ok." or "Fails.", and a 200 saying anything else
    # (a reverse proxy's own login page) is no login either.
    if resp.status_code == 401:
        raise RuntimeError("qBittorrent refused the username or password")
    resp.raise_for_status()
    if resp.status_code == 200 and resp.text.strip() != "Ok.":
        raise RuntimeError("qBittorrent refused the username or password")
    with _cookies_lock:
        _cookies[base] = dict(resp.cookies)


def _get(path: str, url: str | None = None, username: str | None = None,
         password: str | None = None, **params) -> httpx.Response:
    """One GET, logging in first if qBittorrent wants a login and one is set."""
    base = (url or get_setting("qbittorrent_url") or "").strip().rstrip("/")
    if not base:
        raise RuntimeError("qBittorrent is not configured")
    username = username if username is not None else (get_setting("qbittorrent_username") or "")
    password = password if password is not None else (get_setting("qbittorrent_password") or "")
    with httpx.Client(timeout=TIMEOUT_QBITTORRENT_API, headers={"Referer": base}) as client:
        # Cookies live on the client: httpx 0.29 deprecates passing them per request,
        # and a login's Set-Cookie lands in this jar by itself.
        with _cookies_lock:
            client.cookies.update(_cookies.get(base) or {})
        resp = client.get(f"{base}/api/v2{path}", params=params)
        if resp.status_code == 403 and username:
            _login(client, base, username, password)
            resp = client.get(f"{base}/api/v2{path}", params=params)
        if resp.status_code == 403:
            raise RuntimeError("qBittorrent wants a login (set its username and password in Settings)")
        resp.raise_for_status()
        return resp


def _torrent(raw: dict) -> Torrent:
    return Torrent(
        hash=(raw.get("hash") or "").lower(),
        name=raw.get("name") or "",
        state=raw.get("state") or "unknown",
        progress=float(raw.get("progress") or 0),
        downloaded=int(raw.get("downloaded") or 0),
        dlspeed=int(raw.get("dlspeed") or 0),
        seeds=int(raw.get("num_seeds") or 0),
        availability=float(raw.get("availability") if raw.get("availability") is not None else -1),
        eta=int(raw.get("eta") or 0),
        added_on=int(raw.get("added_on") or 0),
        content_path=raw.get("content_path") or "",
        # Older qBittorrent lacks the field; a magnet still fetching says metaDL.
        has_metadata=bool(raw.get("has_metadata", True)),
    )


def torrent(info_hash: str) -> Torrent | None:
    found = _get("/torrents/info", hashes=info_hash.lower()).json()
    return _torrent(found[0]) if found else None


def torrents(category: str | None = None) -> list[Torrent]:
    params = {"category": category} if category is not None else {}
    return [_torrent(raw) for raw in _get("/torrents/info", **params).json()]


def files(info_hash: str) -> list[str]:
    """The torrent's file names, relative to its save folder. Empty until the
    metadata has arrived."""
    return [f.get("name") or "" for f in _get("/torrents/files", hash=info_hash.lower()).json()]


def save_path() -> str:
    """qBittorrent's default save folder, as qBittorrent sees it."""
    return (_get("/app/preferences").json().get("save_path") or "").rstrip("/")


def hash_of(release: dict) -> str:
    """A Prowlarr release's torrent hash, lower-case hex, or "" when it has none.

    Prowlarr gives infoHash for most torrent indexers; otherwise the magnet
    link carries it, sometimes in base32."""
    found = (release.get("infoHash") or "").strip()
    if not found:
        match = re.search(r"urn:btih:([A-Za-z0-9]+)", release.get("magnetUrl") or "")
        found = match.group(1) if match else ""
    if len(found) == 32:
        try:
            found = base64.b32decode(found.upper()).hex()
        except ValueError:
            return ""
    return found.lower() if re.fullmatch(r"[0-9a-fA-F]{40}", found) else ""


def check_connection(url: str, username: str, password: str) -> tuple[bool, str]:
    """For the Settings test button: reachable, logged in if it needs it."""
    try:
        version = _get("/app/version", url=url, username=username, password=password).text.strip()
        folder = (_get("/app/preferences", url=url, username=username, password=password)
                  .json().get("save_path") or "")
    except httpx.HTTPError as exc:
        return False, f"Could not reach qBittorrent: {exc}"
    except RuntimeError as exc:
        return False, str(exc)
    return True, f"Connected to qBittorrent {version}, saving to {folder.rstrip('/') or 'its default folder'}."
