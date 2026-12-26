"""
MusicGrabber - What a source is

A source delivers audio. Everything core needs to know about one lives in its
Source, so search, preview, download, health checks and upgrade ranking can all
work without ever naming it. Monochrome has moved house three times in a year;
the next move should be an edit to sources/monochrome.py and nothing else.

Rules, enforced by tests/test_source_layering.py:

- A module in sources/ may import toolkit and lookup modules (ytdlp, slskd,
  scoring, matching, deezer, monochrome_tracks, settings, constants, utils).
  It never imports core (downloads, search, app, servicecheck, ...) and never
  another source.
- Core reaches sources only through the registry in sources/__init__.py.
"""

import html
import re
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlsplit

import httpx

from core.constants import SERVICECHECK_TIMEOUT
from core.settings import get_setting_bool

# How the bytes arrive. The pipelines themselves live in downloads.py, because
# everything after the bytes land (integrity, metadata, tagging, filing) is
# shared; a source only says which one carries it.
#   direct  the source's download() puts the audio at a path
#   ytdlp   yt-dlp fetches it (YouTube, SoundCloud)
#   slskd   queued, transferred and collected through slskd
PIPELINES = ("direct", "ytdlp", "slskd")

# What identifies one of its results when the browser asks for a download or a
# preview:
#   url       the result's source_url, checked against owns_url
#   video_id  a YouTube video ID, which the yt-dlp pipeline turns into a URL
#   slskd     a peer's username and file path (and its size)
IDENTITIES = ("url", "video_id", "slskd")


@dataclass(frozen=True)
class Verification:
    """A source whose sessions need a person now and then (a captcha its own
    automation could not pass). status() -> {"verified", "expires_at", ...};
    start() -> the same plus "url", a page for the person to open, unless a
    session came at once; finish(text) -> status, from whatever that page gave
    them to paste back, raising ValueError for text it cannot use; keep_alive()
    refreshes a live session so they are asked as seldom as possible, and never
    starts a verification itself."""
    status: Callable[[], dict]
    start: Callable[[], dict]
    finish: Callable[[str], dict]
    keep_alive: Callable[[], None] | None = None


@dataclass(frozen=True)
class Source:
    id: str
    label: str
    badge: str
    colour: str
    pipeline: str
    # (query, limit) -> list of result dicts, newest-shape as project_search_result expects.
    # Every caller uses it, automated flows (bulk, fallback, upgrades) included,
    # so it must stay cheap: see search_deep for the person at the search box.
    search: Callable[[str, int], list[dict]]
    # () -> (healthy, reason). The cheapest check that proves it can deliver.
    health: Callable[[], tuple[bool, str]]
    # (source_url) -> bool. The trust boundary: does this URL really belong here?
    owns_url: Callable[[str], bool]
    # (result) -> (tier, verified). Quality before download, for upgrades.
    estimate_tier: Callable[[dict], tuple[int, bool]]
    # Merge cap in a multi-source search, so one prolific source cannot flood it.
    max_per_search: int
    # Where its results rank in automatic picks when they declare no quality.
    # Unknown bitrate is not promoted to lossless merely because the provider is
    # capable of it; direct MP3 sites still precede opaque streaming formats.
    unknown_quality_rank: int = 0
    # Human-readable hosts for the "that URL is not ours" refusal.
    expected_hosts: str = "the source's own hosts"
    identified_by: str = "url"
    default_enabled: bool = True
    # Quick enough for the interactive all-sources search. Soulseek is not:
    # a network-wide peer search takes tens of seconds.
    quick: bool = True
    # When this source is the only one searching and comes back empty, wait this
    # many seconds and ask once more. 0 never retries.
    retry_empty_after: float = 0.0
    # direct pipeline: (source_url, output_path, artist, title) -> Path | None,
    # raising on failure. Return the actual staging path if a fallback changes format.
    download: Callable | None = None
    # (command, user_id=None) -> command, for a source's isolated yt-dlp runtime.
    # Used for both metadata and download; ordinary yt-dlp sources leave it unset.
    ytdlp_command: Callable[..., list[str]] | None = None
    # direct pipeline: the extension the downloaded bytes arrive as.
    download_ext: str = ".mp3"
    # direct pipeline: (source_url) -> that extension, for a source whose results
    # differ (one release is FLAC, the next MP3). download_ext otherwise.
    download_ext_of: Callable[[str], str] | None = None
    # Its volume is a lottery (uploads range from whisper to jet engine), so the
    # opt-in loudness normalisation applies. Proper masters and rips are never
    # rewritten.
    normalise_loudness: bool = False
    # (video_id, source_url, artist, title) -> a URL the browser can play.
    # Raises ValueError for a bad request, LookupError for "nothing to play".
    preview: Callable | None = None
    # Optional capabilities, each None when the source cannot do it.
    # (query, limit) -> results, like search, but for somebody typing into the
    # Tracks box, so it may spend a few extra requests finding what search
    # misses. Never used by automated flows or by a caller searching as its
    # user types (timeout_secs), which would multiply those requests.
    search_deep: Callable[[str, int], list[dict]] | None = None
    # (text) -> [result] when the text pasted into the search box is a link to
    # one of its tracks, [] when it is its link but there is nothing usable
    # there, None when it is not its link at all. No network before the text
    # matches. A claimed link is answered by this source alone, unless its
    # result carries "search_also": "Artist - Title". Then the result is pinned
    # first and every source is searched for that text beneath it, for a link
    # to something rarely the best copy going (a YouTube video).
    resolve_link: Callable[[str], list[dict] | None] | None = None
    # (source_url) -> the ISRC baked into it, for exact MusicBrainz lookups.
    isrc_of: Callable[[str], str] | None = None
    # (result id) -> {"album", "year", "album_artist", "barcode"} as the source
    # itself files the track, for tagging when MusicBrainz knows nothing. Missing
    # keys are fine.
    tags_of: Callable[[str], dict] | None = None
    # An album the source lists itself, for music MusicBrainz has never heard of
    # (a film soundtrack). Its results carry an "album_id". album_of(album_id) ->
    # {"title", "artist", "year", "tracks": [{"title", "artist", "seconds"}, ...]}
    # in tracklist order, or None when it does not know the album.
    # album_picks(album_id, titles) -> {index: result}: the tracks of that album
    # matched to titles, each pinned to the source's own copy, like resolve_album
    # but for one named album rather than a search for it.
    album_of: Callable[[str], dict | None] | None = None
    album_picks: Callable[[str, list[str]], dict] | None = None
    # (isrc, artist, title) -> a result pinned to that exact recording, or None.
    resolve_isrc: Callable | None = None
    # Another source id reaching the same catalogue at the same quality by a
    # different road (Zarz's Tidal leg and its Amazon one). A download that
    # fails before any bytes arrive tries the same song there first, even
    # for a result somebody picked by hand.
    alternate_route: str = ""
    # Original recording length in seconds, when known, before switching routes.
    duration_of: Callable[[str], float] | None = None
    # The source this one is a road into, when it is not a source in its own
    # right (Amazon Music, a second route through the Zarz gateway). It shares
    # that source's on/off switch, chip and health light, and is left out of
    # every list a person picks sources from; choosing the parent chooses it too.
    route_of: str = ""
    # (artist, album_title, titles, *, various, other_titles) -> {index: result} for
    # the tracks it can pin. artist is the album's own; various and other_titles
    # as for fetch_album below.
    resolve_album: Callable | None = None
    # Its pinned picks should compete with normal search results rather than
    # bypass them (a pinned MP3 need not be the best available source).
    rank_picks_with_search: bool = False
    # (artist, album_title, titles, *, lengths, alone, various, other_titles, progress, atmos)
    # -> {index: result}, like resolve_album, but it downloads a whole release
    # before it can answer (Prowlarr), so it is asked first and may take minutes. artist is the
    # album's own. lengths are the tracks' lengths in seconds, aligned with
    # titles, None where unknown. alone says no other source is in play, so it
    # may keep trying past its usual limit. various says most tracks are by
    # other artists (a compilation, or a DJ mix credited to the DJ), so releases
    # may go by VA or by title alone. other_titles are the album's other names
    # (the chosen pressing's title, where MusicBrainz names the album in another
    # language), to be searched for too. progress(text) says what it is doing, for
    # the user to see, and returns False once the import has been cancelled.
    # atmos asks for the album's Dolby Atmos release instead, and nothing else.
    fetch_album: Callable | None = None
    # Its fetch_album can take hours (a torrent swarm), so it is asked after
    # the sources that answer an album in seconds, rather than before them.
    fetch_album_last: bool = False
    # A last resort for one track, in background work only (bulk imports,
    # watched playlists, an album's missing tracks), once every other source
    # has had its go. find_single (artist, title) -> its releases of that one
    # track (a single, EP or CD single), best first: one quick search, nothing
    # downloaded, [] if none. fetch_single (artist, title, releases, *,
    # progress) -> a result pinned to the track's file once a release is
    # down, or None; it may take minutes, so progress(text) says what it is
    # doing and keeps the job alive, and returns False once it is cancelled.
    find_single: Callable | None = None
    fetch_single: Callable | None = None
    # (handle) -> True when that track is one rip of a whole release (Usenet,
    # torrents), matched to the album with the rest of the rip, so MusicBrainz's
    # length for the recording is not held against it: it is that pressing's own
    # cut, a DJ mix's 109-second edit, or a CD the sleeve timings got wrong. A
    # single's track is checked like any other.
    whole_release: Callable[[str], bool] | None = None
    # Finds whole albums, never single tracks: left out of the track search and
    # the search source picker, and asked only when an album is wanted.
    albums_only: bool = False
    # Delivers only what a playlist pinned to it by source_url (a Telegram post):
    # it cannot be searched, so no search, picker, or health light offers it.
    pinned_only: bool = False
    # () -> the Settings "does this actually download" report.
    diagnostic: Callable[..., dict] | None = None
    # Verification by hand, offered in Settings (see Verification above).
    verification: Verification | None = None
    # The Settings connections it cannot work without, by their Test name
    # (slskd, prowlarr, sabnzbd, qbittorrent), so Check my config can say when
    # it is switched on with them not set up, or set up with it switched off.
    services: tuple[str, ...] = ()

    def __post_init__(self):
        if self.pipeline not in PIPELINES:
            raise ValueError(f"{self.id}: unknown pipeline {self.pipeline!r}")
        if self.pipeline == "direct" and self.download is None:
            raise ValueError(f"{self.id}: a direct source needs a download function")
        if self.identified_by not in IDENTITIES:
            raise ValueError(f"{self.id}: unknown identity {self.identified_by!r}")
        if bool(self.album_of) != bool(self.album_picks):
            raise ValueError(f"{self.id}: album_of and album_picks come as a pair")
        if self.albums_only and not (self.fetch_album or self.resolve_album):
            raise ValueError(f"{self.id}: an albums-only source needs a way to find albums")

    def enabled(self, user_id: str | None = None) -> bool:
        switch = self.route_of or self.id
        return get_setting_bool(f"source_{switch}_enabled", self.default_enabled, user_id=user_id)

    @property
    def metadata_label(self) -> str:
        """Metadata source label when AcoustID and MusicBrainz both draw a blank."""
        return f"{self.id}_guessed"


# ---------------------------------------------------------------------------
# Helpers sources share, so each one does not grow its own
# ---------------------------------------------------------------------------

def _host_matches(hostname: str, allowed: tuple[str, ...]) -> bool:
    """Exact host or a subdomain of it, and nothing that merely looks similar."""
    hostname = (hostname or "").lower().rstrip(".")
    return any(hostname == host or hostname.endswith(f".{host}") for host in allowed)


def hosts(*allowed: str) -> Callable[[str], bool]:
    """An owns_url for http(s) URLs on these hosts or their subdomains.

    Substring tests like `"soundcloud.com" in url` are not a boundary;
    `https://soundcloud.com.evil.tld/` and `http://10.0.0.5/?q=soundcloud.com`
    both sail straight through one. Hostname suffix matching is the point.
    """
    def owns(url: str) -> bool:
        parts = urlsplit((url or "").strip())
        if parts.scheme not in ("http", "https"):
            return False
        try:
            hostname = parts.hostname
        except ValueError:
            # Malformed authority (a bracketed IPv6 literal that isn't one, say).
            return False
        return _host_matches(hostname or "", allowed)
    return owns


def scheme(name: str) -> Callable[[str], bool]:
    """An owns_url for a private handle such as monochrome://<id>?isrc=...

    Nothing with one of these is ever handed to a fetcher as-is; the source
    turns it into a real stream server-side.
    """
    prefix = f"{name}://"
    return lambda url: (url or "").strip().startswith(prefix)


def http_alive(url: str, method: str = "GET") -> tuple[bool, str]:
    """A health check for sources that only need their site to answer.

    Any non-5xx means the host is up and serving; a 4xx still proves that.
    """
    try:
        resp = httpx.request(
            method, url,
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0"},
            timeout=SERVICECHECK_TIMEOUT,
            follow_redirects=True,
        )
        if resp.status_code < 500:
            return True, ""
        return False, f"HTTP {resp.status_code}"
    except Exception as exc:
        return False, f"unreachable ({exc})"


# Something every catalogue has, so an empty answer is the source's fault.
HEALTH_SEARCH_QUERY = "Queen Bohemian Rhapsody"


def finds_something(search: Callable[[str, int], list], alive: Callable[[], tuple[bool, str]]):
    """A health check that proves the search still finds things.

    A site can answer its front door perfectly while its search page has been
    rearranged underneath the scraper, which is how zvu4no spent days returning
    nothing while reporting healthy. So: check the door (which names the fault
    when the host is down, where a search would only say "nothing"), then run a
    real, small search. One empty answer is asked again before it counts.
    """
    def check() -> tuple[bool, str]:
        healthy, reason = alive()
        if not healthy:
            return healthy, reason
        for _attempt in range(2):
            try:
                if search(HEALTH_SEARCH_QUERY, 3):
                    return True, ""
            except Exception as exc:
                return False, f"search failed ({exc})"
        return False, "site is up, but a test search found nothing"
    return check


def declared_kbps(quality: str) -> int | None:
    """The bitrate a quality label states, such as "320kbps", "AAC 160kbps" or a
    bare "192", if any. The digits in a format's name are not one: "MP3" and
    "M4A" say nothing about bitrate, and used to read as 3 and 4 kbps."""
    match = re.search(r"(\d+)\s*k", quality or "", re.IGNORECASE) or re.fullmatch(r"\s*(\d+)\s*", quality or "")
    return int(match.group(1)) if match else None


_RE_TAGS = re.compile(r"<[^>]+>")


def html_text(value: str) -> str:
    """A scraped HTML fragment as plain text: tags gone, entities decoded."""
    return html.unescape(_RE_TAGS.sub("", value or "")).strip()


def clock_seconds(clock: str) -> int:
    """'3:45' or '1:02:03' as seconds; 0 for anything else."""
    try:
        parts = [int(part) for part in clock.strip().split(":")]
    except (ValueError, AttributeError):
        return 0
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    return 0


def stream_url_preview(video_id: str, source_url: str, artist: str = "", title: str = "") -> str:
    """Preview for sources whose result URL is already a playable stream.

    The browser fetches it, not the server, so there is nothing to resolve.
    """
    if not source_url:
        raise ValueError("Preview requires the result's url")
    return source_url
