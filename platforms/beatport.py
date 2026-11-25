"""
MusicGrabber - Beatport playlist/chart fetching

Beatport is a Next.js app, so every page ships its data inside a
<script id="__NEXT_DATA__"> JSON blob. We grab that, walk the tree for
objects that look like tracks (name + artists array), and call it a day.

Since November 2026 Cloudflare asks every plain request whether it is a
browser, and a 403 is its way of saying it thinks not (GitLab #115). A plain
request is still tried first, being instant, and a refusal sends the page to
beatportpage.py, which loads it in SeleniumBase, as its own process, in about
ten seconds.

Supports:
  https://www.beatport.com/top-100
  https://www.beatport.com/genre/techno/6/top-100
  https://www.beatport.com/chart/some-chart-name/12345
"""

import html as htmllib
import json
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from fastapi import HTTPException

from core.constants import TIMEOUT_BEATPORT_BROWSER, TIMEOUT_HTTP_SPOTIFY
from platforms.base import Platform, PlaylistRead, read_scraped

_TIMEOUT = TIMEOUT_HTTP_SPOTIFY
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-GB,en;q=0.9",
}
_PAGE_SCRIPT = (Path(__file__).parent / "beatportpage.py").resolve()
# What Cloudflare answers a request it wants a browser for.
_CHALLENGE_CODES = (403, 503)


def fetch_beatport_playlist(url: str) -> dict:
    """Fetch tracks from a Beatport chart or Top 100 URL.

    Returns dict with: tracks (list of "Artist - Title"), playlist_name, count.
    """
    print(f"[Beatport] Fetching: {url}")
    html = _fetch_html(url)
    playlist_name = _extract_page_title(html, url)
    tracks = _extract_tracks(html)

    if not tracks:
        raise HTTPException(
            status_code=422,
            detail=(
                "No tracks found on that Beatport page. "
                "It may be empty, region-locked, or the page structure has changed."
            ),
        )

    print(f"[Beatport] Found {len(tracks)} tracks from '{playlist_name}'")
    return {"tracks": tracks, "playlist_name": playlist_name, "count": len(tracks)}


def _fetch_html(url: str) -> str:
    req = urllib.request.Request(url, headers=_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:  # nosec B310 - http(s) only, and the matcher pinned the host
            return resp.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as exc:
        if exc.code in _CHALLENGE_CODES:
            print(f"[Beatport] HTTP {exc.code} to a plain request, asking a browser instead")
            return _load_in_browser(url)
        raise HTTPException(
            status_code=502,
            detail=f"Beatport returned HTTP {exc.code}. The page may not be publicly accessible.",
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to fetch Beatport page: {exc}")


def _load_in_browser(url: str) -> str:
    """The page's HTML as SeleniumBase rendered it, or an HTTPException."""
    # SeleniumBase writes locks and diagnostics relative to its cwd, so it gets
    # private scratch space, and the page lands there too rather than on stdout.
    with tempfile.TemporaryDirectory(prefix="mg-beatport-") as work_dir:
        out = Path(work_dir) / "page.html"
        env = {**os.environ, "BEATPORT_URL": url, "BEATPORT_OUT": str(out)}
        try:
            result = subprocess.run(
                ["python3", str(_PAGE_SCRIPT)],
                capture_output=True, text=True, env=env, cwd=work_dir,
                timeout=TIMEOUT_BEATPORT_BROWSER,
            )
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=504, detail="Timed out loading the Beatport page in a browser.")
        if result.stderr:
            print(f"[Beatport] browser stderr: {result.stderr[:500]}")
        # SeleniumBase chatters on stdout, so the verdict is the last JSON line.
        verdict = None
        for line in reversed((result.stdout or "").strip().splitlines()):
            if line.strip().startswith("{"):
                try:
                    verdict = json.loads(line)
                    break
                except json.JSONDecodeError:
                    continue
        if not (verdict and verdict.get("success")) or not out.exists():
            error = (verdict or {}).get("error") or (result.stdout or "no answer")[-200:]
            raise HTTPException(status_code=502, detail=f"Could not load the Beatport page: {error}")
        return out.read_text(encoding="utf-8", errors="ignore")


def fetch_beatport_release_info(url: str) -> dict:
    """Fetch just the artist and release title for a Beatport /release/ URL.

    Deliberately targeted rather than reusing _extract_tracks: a release page
    also carries a "recommendations" block, and the generic tree-walk happily
    hoovers that up too, so a one-track single comes back claiming 37 tracks by
    half the label's roster. The release's own object is right there under its
    own query key, so we take it from the horse's mouth.

    Returns {"artist": str|None, "album": str|None}.
    """
    print(f"[Beatport] Fetching release: {url}")
    html = _fetch_html(url)

    match = re.search(
        r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.DOTALL
    )
    if not match:
        return {"artist": None, "album": None}

    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return {"artist": None, "album": None}

    try:
        queries = data["props"]["pageProps"]["dehydratedState"]["queries"]
    except (KeyError, TypeError):
        return {"artist": None, "album": None}

    for query in queries:
        key = query.get("queryKey")
        # The release's own entry is keyed ["release-<id>"]; its recommendations
        # sit under ["release-<id>-recommendations"], which we want no part of.
        if not (isinstance(key, list) and len(key) == 1
                and isinstance(key[0], str)
                and key[0].startswith("release-")
                and not key[0].endswith("-recommendations")):
            continue

        release = (query.get("state") or {}).get("data")
        if not isinstance(release, dict):
            continue

        album = (release.get("name") or "").strip() or None
        artists = release.get("artists") or []
        artist = None
        if isinstance(artists, list) and artists:
            first = artists[0]
            if isinstance(first, dict):
                artist = (first.get("name") or "").strip() or None
        return {"artist": artist, "album": album}

    return {"artist": None, "album": None}


def _extract_page_title(html: str, url: str = "") -> str:
    # For top-100 style URLs, derive a clean name from the URL itself rather than
    # trusting og:title, which Beatport fills with SEO marketing guff.
    if url:
        genre_top100 = re.search(
            r'beatport\.com/genre/([^/]+)/\d+/top-100', url, re.IGNORECASE
        )
        if genre_top100:
            genre = genre_top100.group(1).replace("-", " ").title()
            return f"{genre} Top 100"

        if re.search(r'beatport\.com/top-100', url, re.IGNORECASE):
            return "Beatport Top 100"

    # For named charts, og:title has the actual chart name
    og = re.search(r'property="og:title"\s+content="([^"]+)"', html)
    if og and (title := _tidy_title(og.group(1))):
        return title

    title_tag = re.search(r"<title>([^<]+)</title>", html, re.IGNORECASE)
    if title_tag and (title := _tidy_title(title_tag.group(1))):
        return title

    return "Beatport Chart"


def _tidy_title(title: str) -> str:
    """"10 FAV CHART Chart by yofellas on Beatport | Music Download &amp; Streaming
    on Beatport" is a chart called 10 FAV CHART by yofellas, give or take."""
    title = htmllib.unescape(title).split("|")[0].strip()
    return re.sub(r"\s+on Beatport$", "", title, flags=re.IGNORECASE).strip()


def _extract_tracks(html: str) -> list[str]:
    # Pull the __NEXT_DATA__ JSON blob that Next.js embeds on every page
    match = re.search(
        r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.DOTALL
    )
    if not match:
        return []

    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return []

    seen: list[str] = []
    _walk(data, seen, depth=0)
    return seen


def _walk(obj, seen: list[str], depth: int) -> None:
    """Recursively hunt for Beatport track objects: {name: str, artists: [{name: str}, ...]}."""
    if depth > 25:
        return

    if isinstance(obj, dict):
        name = obj.get("name")
        artists = obj.get("artists")

        if (
            isinstance(name, str)
            and name.strip()
            and isinstance(artists, list)
            and artists
            and isinstance(artists[0], dict)
            and isinstance(artists[0].get("name"), str)
        ):
            artist_str = ", ".join(
                a["name"].strip() for a in artists if isinstance(a.get("name"), str) and a["name"].strip()
            )
            title = name.strip()
            # Beatport often has a mix_name like "Original Mix" - skip it, MusicBrainz
            # won't care and search results are cleaner without it
            if artist_str and title:
                entry = f"{artist_str} - {title}"
                if entry not in seen:
                    seen.append(entry)

        for v in obj.values():
            _walk(v, seen, depth + 1)

    elif isinstance(obj, list):
        for item in obj:
            _walk(item, seen, depth + 1)


# Top 100, genre charts, and editorial/user charts.
_PLAYLIST_RE = re.compile(
    r'https?://(?:www\.)?beatport\.com/(top-100|genre/[^/]+/\d+/top-100|chart/[^/]+/\d+)',
    re.IGNORECASE,
)
# Beatport calls an album a "release": /release/<slug>/<numeric id>.
_RELEASE_RE = re.compile(
    r'^https?://(?:www\.)?beatport\.com/release/[^/?#]+/(\d+)(?:[/?#].*)?$',
    re.IGNORECASE,
)


def _match_playlist(url: str) -> str | None:
    return url if _PLAYLIST_RE.match(url) else None


def _read_playlist(url: str, user_id: str | None) -> PlaylistRead:
    return read_scraped(fetch_beatport_playlist(url))


def _parse_album(url: str) -> dict | None:
    found = _RELEASE_RE.match(url)
    if not found:
        return None
    artist, album = None, None
    try:
        info = fetch_beatport_release_info(url)
        artist, album = info.get("artist"), info.get("album")
    except Exception as exc:
        print(f"Beatport release scrape failed for {url}: {exc}")
    return {"id": found.group(1), "artist": artist, "album": album}


PLATFORMS = (
    Platform("beatport", match_playlist=_match_playlist, read_playlist=_read_playlist, parse_album=_parse_album),
)
