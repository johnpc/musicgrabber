"""Signed-out Amazon Music catalogue: track search and album tracklists.

Independent of download verification. Search results carry no track lengths,
so album_tracks() reads them off the album page, once per album per process.
"""

import json
import re
from collections import OrderedDict
import threading
import time
from urllib.parse import quote
from uuid import uuid4

import httpx

from core.constants import (
    AMAZON_ALBUM_CACHE_SIZE, AMAZON_CATALOGUE_SESSION_SECONDS, AMAZON_CATALOGUE_TIMEOUT,
    AMAZON_CATALOGUE_URL, AMAZON_MUSIC_URL,
)

_USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36")
_lock = threading.Lock()
_session = None
_expires = 0.0
_album_lengths = OrderedDict()  # album ASIN -> {track ASIN: seconds}, newest last
_albums_lock = threading.Lock()
_TRACK_ITEMS = {"DescriptiveRowItemElement", "SquareHorizontalItemElement"}
_TRACK_PATH = re.compile(r"^/tracks/(B[0-9A-Z]{9})(?:[/?#]|$)")


def _configuration(stale=None):
    global _session, _expires
    with _lock:
        if _session is not stale and _session is not None and time.monotonic() < _expires:
            return _session
        response = httpx.post(
            f"{AMAZON_MUSIC_URL}/config.json",
            params={"skipToken": "false", "clientApplication": "skyfire"},
            headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
            timeout=AMAZON_CATALOGUE_TIMEOUT,
        )
        response.raise_for_status()
        config = response.json()
        csrf = config.get("csrf") or {}
        if not all((config.get("deviceId"), config.get("sessionId"), config.get("version"),
                    csrf.get("token"), csrf.get("ts"), csrf.get("rnd"))):
            raise RuntimeError("Amazon Music did not issue a catalogue session")
        _session = config
        _expires = time.monotonic() + AMAZON_CATALOGUE_SESSION_SECONDS
        return _session


def _request(endpoint, page, fields, config):
    """One signed-out catalogue call, posted as the web player posts it."""
    csrf = config["csrf"]
    # The signed-out web player sends these fields inside the text/plain body.
    headers = {
        "x-amzn-authentication": json.dumps({
            "interface": "ClientAuthenticationInterface.v1_0.ClientTokenElement", "accessToken": "",
        }),
        "x-amzn-csrf": json.dumps({
            "interface": "CSRFInterface.v1_0.CSRFHeaderElement",
            "token": csrf["token"], "timestamp": csrf["ts"], "rndNonce": csrf["rnd"],
        }),
        "x-amzn-device-id": config["deviceId"],
        "x-amzn-session-id": config["sessionId"],
        "x-amzn-application-version": config["version"],
        "x-amzn-device-language": config.get("displayLanguage") or "en_US",
        "x-amzn-device-family": "WebPlayer",
        "x-amzn-device-model": "WEBPLAYER",
        "x-amzn-device-width": "1920",
        "x-amzn-device-height": "1080",
        "x-amzn-device-time-zone": "UTC",
        "x-amzn-currency-of-preference": "USD",
        "x-amzn-os-version": "1.0",
        "x-amzn-music-domain": "music.amazon.com",
        "x-amzn-page-url": page,
        "x-amzn-user-agent": _USER_AGENT,
        "x-amzn-request-id": uuid4().hex,
        "x-amzn-timestamp": str(time.time_ns() // 1_000_000),
    }
    return httpx.post(
        f"{AMAZON_CATALOGUE_URL}/{endpoint}",
        headers={"Content-Type": "text/plain;charset=UTF-8", "User-Agent": _USER_AGENT,
                 "Origin": AMAZON_MUSIC_URL, "Referer": page},
        content=json.dumps({
            **fields,
            "userHash": json.dumps({"level": "LIBRARY_MEMBER"}),
            "headers": json.dumps(headers),
        }),
        timeout=AMAZON_CATALOGUE_TIMEOUT,
    )


def _template(endpoint, page, fields, kind, config):
    response = _request(endpoint, page, fields, config)
    if response.status_code in (401, 403):
        return None
    response.raise_for_status()
    for method in response.json().get("methods") or []:
        template = method.get("template") or {}
        if template.get("interface", "").endswith(kind):
            return template
    # Expired sessions can answer HTTP 200 with a dialog instead of results.
    return None


def _ask(endpoint, page, fields, kind):
    config = _configuration()
    template = _template(endpoint, page, fields, kind, config)
    if template is None:
        template = _template(endpoint, page, fields, kind, _configuration(stale=config))
    if template is None:
        raise RuntimeError(f"Amazon Music did not return a {kind} page")
    return template


def search(query):
    return _ask("showSearch", f"{AMAZON_MUSIC_URL}/search/{quote(query, safe='')}", {
        "filter": json.dumps({"IsLibrary": ["false"]}),
        "keyword": json.dumps({
            "interface": "Web.TemplatesInterface.v1_0.Touch.SearchTemplateInterface.SearchKeywordClientInformation",
            "keyword": query,
        }),
        "suggestedKeyword": query,
    }, "SearchTemplate")


def track_items(node):
    """Every track row or tile in a catalogue template, however deep."""
    if isinstance(node, dict):
        if node.get("interface", "").rsplit(".", 1)[-1] in _TRACK_ITEMS:
            yield node
            return
        for value in node.values():
            yield from track_items(value)
    elif isinstance(node, list):
        for value in node:
            yield from track_items(value)


def _clock(text):
    """'03:57' or '1:02:03' as seconds; 0 for anything else."""
    parts = (text or "").strip().split(":")
    if not 2 <= len(parts) <= 3 or not all(p.isascii() and p.isdigit() for p in parts):
        return 0
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds


def album_lengths(album_asin):
    """{track ASIN: seconds} for one album, read off its catalogue page.

    Cached, and only the lengths: an album's running order does not change
    between two searches, and the page itself is mostly recommendations.
    """
    with _albums_lock:
        if album_asin in _album_lengths:
            _album_lengths.move_to_end(album_asin)
            return _album_lengths[album_asin]
    template = _ask("showCatalogAlbum", f"{AMAZON_MUSIC_URL}/albums/{album_asin}",
                    {"id": album_asin}, "Template")
    lengths = {}
    for row in track_items(template):
        link = (row.get("primaryTextLink") or {}).get("deeplink") or ""
        found = _TRACK_PATH.match(link)
        seconds = _clock(row.get("secondaryText3") if isinstance(row.get("secondaryText3"), str) else "")
        if found and seconds:
            lengths[found.group(1)] = seconds
    with _albums_lock:
        _album_lengths[album_asin] = lengths
        while len(_album_lengths) > AMAZON_ALBUM_CACHE_SIZE:
            _album_lengths.popitem(last=False)
    return lengths
