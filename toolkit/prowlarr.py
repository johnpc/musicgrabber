"""
MusicGrabber - Prowlarr client

Prowlarr is the front door to the user's indexers: it searches them all at
once and, asked to grab a release, hands it to whichever download client it is
set up with. It does not track the download (it has no queue to ask), which is
why the SABnzbd client exists.

Results here are releases, whole albums with scene names such as
`George_Michael-Faith-(EPC_460000_2)-CD-FLAC-1987-YARD`, so most of this module
is reading those names: is it this artist's copy of this album, CD, WEB or
vinyl, FLAC or MP3, and in what order to try them.

Usenet only for now. Torrents come through Prowlarr too, and are left out
until there is a client to collect them with.
"""

import re
from datetime import datetime, timezone

import httpx

from core.constants import PROWLARR_SINGLE_MAX_MB, TIMEOUT_PROWLARR_API, TIMEOUT_PROWLARR_SEARCH
from core.settings import get_setting
from toolkit.matching import clean_artist, normalise_string

AUDIO_CATEGORY = 3000
LOSSLESS_CATEGORY = 3040
MP3_CATEGORY = 3010


def prowlarr_configured() -> bool:
    return bool(get_setting("prowlarr_url") and get_setting("prowlarr_api_key"))


def _request(method: str, path: str, url: str | None = None, api_key: str | None = None,
             timeout: float = TIMEOUT_PROWLARR_API, **kwargs) -> httpx.Response:
    base = (url or get_setting("prowlarr_url") or "").strip().rstrip("/")
    key = api_key or get_setting("prowlarr_api_key") or ""
    if not (base and key):
        raise RuntimeError("Prowlarr is not configured")
    resp = httpx.request(method, f"{base}{path}", headers={"X-Api-Key": key}, timeout=timeout, **kwargs)
    resp.raise_for_status()
    return resp


def prowlarr_version() -> str:
    """The cheapest call that proves Prowlarr is up and the key is right."""
    return _request("GET", "/api/v1/system/status").json().get("version", "")


# Prowlarr's shorthand for "every indexer of this kind", so a Usenet search
# does not wait on The Pirate Bay and a torrent search costs no Usenet API hits.
_ALL_INDEXERS = {"usenet": -1, "torrent": -2}


def search_releases(query: str, protocol: str = "usenet") -> list[dict]:
    """Every Usenet (or torrent) release the indexers have for this query, in
    Prowlarr's order.

    Plain text search in the audio category. Neither of the indexers tried
    supports Newznab's structured music search, so asking for it returns nothing.
    """
    resp = _request(
        "GET", "/api/v1/search",
        params={"query": query, "categories": AUDIO_CATEGORY, "type": "search", "limit": 100,
                "indexerIds": _ALL_INDEXERS[protocol]},
        timeout=TIMEOUT_PROWLARR_SEARCH,
    )
    return [r for r in resp.json() if r.get("protocol") == protocol and r.get("guid") and r.get("title")]


def search_album(artist: str, album_titles: list[str], protocol: str = "usenet",
                 various: bool = False, atmos: bool = False) -> list[dict]:
    """Every release the indexers have for this album under any of its titles,
    each once, in Prowlarr's order title by title. A compilation is searched
    for by its title alone: indexers know it as VA, not as its DJ. An Atmos
    search adds the word, or the stereo releases would crowd it out."""
    found, seen = [], set()
    for title in album_titles:
        query = title if various else f"{artist} {title}"
        for release in search_releases(f"{query} Atmos" if atmos else query, protocol):
            if release["guid"] not in seen:
                seen.add(release["guid"])
                found.append(release)
    return found


def grab(release: dict) -> None:
    """Ask Prowlarr to send this release to its download client.

    Going through Prowlarr rather than straight to SABnzbd keeps its grab
    history and indexer statistics honest. It answers with nothing useful
    (no client, no job ID), so the caller finds the job in SABnzbd by name.
    """
    _request("POST", "/api/v1/search", json={"guid": release["guid"], "indexerId": release["indexerId"]})


def usenet_resting_until() -> datetime | None:
    """When the first Usenet indexer is back, if Prowlarr is resting every one.

    Prowlarr stops asking an indexer that keeps failing (a lapsed VIP, an
    outage, a network blip on its side) and backs off for hours at a time.
    While every Usenet indexer is resting, a search comes back empty, which
    looks exactly like the album not being posted. None when any is working.
    """
    indexers = [
        i for i in _request("GET", "/api/v1/indexer").json()
        if i.get("protocol") == "usenet" and i.get("enable")
    ]
    status = {s.get("indexerId"): s for s in _request("GET", "/api/v1/indexerstatus").json()}
    now = datetime.now(timezone.utc)
    back = []
    for indexer in indexers:
        try:
            until = datetime.fromisoformat((status.get(indexer.get("id")) or {}).get("disabledTill") or "")
        except ValueError:
            return None
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        if until <= now:
            return None
        back.append(until)
    return min(back) if back else None


def usenet_categories() -> list[str]:
    """The SABnzbd categories Prowlarr sends Usenet grabs to, one per enabled client."""
    clients = _request("GET", "/api/v1/downloadclient").json()
    return [
        next((f.get("value") or "" for f in client.get("fields") or [] if f.get("name") == "category"), "")
        for client in clients
        if client.get("implementation") == "Sabnzbd" and client.get("enable")
    ]


# The only clients MusicGrabber knows how to watch, by Prowlarr's implementation name.
# Prowlarr will grab to NZBGet or Transmission perfectly happily, and the album then
# waits for a job that never turns up in SABnzbd or qBittorrent.
_WATCHED_CLIENTS = {"usenet": ("Sabnzbd", "SABnzbd"), "torrent": ("QBittorrent", "qBittorrent")}


def check_connection(url: str, api_key: str) -> tuple[bool, str, bool]:
    """For the Settings test button: reachable, key right, and able to grab.

    Returns (usable, message, warning); warning when Prowlarr could send grabs to a
    client MusicGrabber cannot watch.
    """
    try:
        version = _request("GET", "/api/v1/system/status", url=url, api_key=api_key).json().get("version", "")
        clients = _request("GET", "/api/v1/downloadclient", url=url, api_key=api_key).json()
        indexers = _request("GET", "/api/v1/indexer", url=url, api_key=api_key).json()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 401:
            return False, "Prowlarr refused the API key.", False
        return False, f"Prowlarr answered HTTP {exc.response.status_code}.", False
    except httpx.HTTPError as exc:
        return False, f"Could not reach Prowlarr: {exc}", False

    usable, unwatched = [], []
    for protocol, word in (("usenet", "Usenet"), ("torrent", "torrent")):
        implementation, wanted = _WATCHED_CLIENTS[protocol]
        protocol_clients = [c for c in clients if c.get("protocol") == protocol and c.get("enable")]
        protocol_indexers = [i for i in indexers if i.get("protocol") == protocol and i.get("enable")]
        watched = [c for c in protocol_clients if c.get("implementation") == implementation]
        others = [c for c in protocol_clients if c not in watched]
        if watched and protocol_indexers:
            names = ", ".join(c.get("name") or implementation for c in watched)
            usable.append(
                f"{len(protocol_indexers)} {word} indexer{'' if len(protocol_indexers) == 1 else 's'}, "
                f"sending grabs to {names}"
            )
        if others and protocol_indexers:
            names = ", ".join(c.get("name") or c.get("implementation") or "?" for c in others)
            unwatched.append(
                f"Prowlarr {'can also send' if watched else 'sends'} {word} grabs to {names}, "
                f"which MusicGrabber cannot watch; it needs {wanted}."
            )
    if not usable:
        return False, " ".join([
            f"Connected to Prowlarr {version}, but none of its indexers has a download client MusicGrabber "
            "can watch. Add SABnzbd (Usenet) or qBittorrent (torrents) under Settings, Download Clients in Prowlarr.",
            *unwatched,
        ]), False
    return True, " ".join([f"Connected to Prowlarr {version}: {'; '.join(usable)}.", *unwatched]), bool(unwatched)


# ---------------------------------------------------------------------------
# Reading release names
# ---------------------------------------------------------------------------

# Words that mean nothing when comparing names: "The Prodigy" is posted as
# The_Prodigy and Prodigy alike, and "&" comes out as "and" as often as not.
_FILLER = {"the", "and"}

_VINYL_WORDS = {"lp", "2lp", "3lp", "4lp", "vinyl", "2xvinyl", "vls", "tape", "cassette", "mc"}
_WEB_WORDS = {"web", "webflac"}
_CD_WORDS = {"cd", "2cd", "3cd", "4cd", "cdm", "cds", "cda", "eac", "cdr"}
_LOSSLESS_WORDS = {"flac", "alac", "wav", "ape", "wavpack", "wv", "lossless"}
_WAVPACK_WORDS = {"wavpack", "wv"}
_MP3_WORDS = {"mp3", "320", "v0", "320kbps"}
# A one-file album image, or more channels than two: nothing to import track by track.
_UNUSABLE_WORDS = {"image", "multichannel", "dts", "sacd", "quad", "atmos"}
# A concert film or music video disc. Posted in the audio category often enough,
# and gigabytes of it would download only to hold no audio file to import.
_VIDEO_WORDS = {
    "bluray", "mbluray", "bdrip", "bd25", "bd50", "dvd", "dvdrip", "dvd5", "dvd9", "mdvd",
    "720p", "1080p", "1080i", "2160p", "x264", "x265", "h264", "h265", "hevc",
}
# Not the album the user asked for, unless the album's own title says so: other
# takes on it, and the EPs and singles that share its name ("The Grace EP").
_VARIANT_WORDS = {
    "live", "remix", "remixes", "rmx", "instrumental", "instrumentals", "acoustic",
    "unplugged", "karaoke", "acapella", "acappella", "drumless", "demos", "bootleg",
    "ep", "eps", "single", "maxi", "cdm", "cds",
}
# Still the album, but not the plain one, so tried after it.
_EDITION_WORDS = {
    "remaster", "remastered", "deluxe", "anniversary", "expanded", "edition",
    "reissue", "2cd", "3cd", "4cd", "box", "boxset",
    "legacy", "special", "limited", "collectors", "bonus",
}
# What may follow an album's title inside the same part of a release name
# without being more of the title: "Faith Remastered 2CD FLAC 2010 PERFECT" is
# Faith, "Grace_Around_The_World" is not Grace.
_TAG_WORDS = (
    _VINYL_WORDS | _WEB_WORDS | _CD_WORDS | _LOSSLESS_WORDS | _MP3_WORDS | _UNUSABLE_WORDS
    | _VIDEO_WORDS | _VARIANT_WORDS | _EDITION_WORDS | {"16bit", "24bit", "32bit", "hires", "bit", "dolby"}
)
_YEAR_RE = re.compile(r"^(19|20)\d\d$")
# How a compilation's release names say Various Artists, as words.
_VA_FORMS = ([], ["va"], ["v", "a"], ["various"], ["various", "artists"])
# The parts of a scene name: Artist-Album-(catno)-TAGS-YEAR-GROUP. Inside a
# part, the words run together ("True_Faith"); between parts, they do not.
_PART_RE = re.compile(r"\s*-\s*|[()\[\]{}]")


def _words(text: str) -> list[str]:
    # normalise_string turns the scene's _ - . into spaces; commas (as in
    # "Faith-2026,CD,FLAC") need the same treatment before it drops them.
    return [w for w in normalise_string((text or "").replace(",", " ")).split() if w not in _FILLER]


def _words_and_parts(text: str) -> tuple[list[str], list[int]]:
    """A release name's words, and which part of the name each came from."""
    words, parts = [], []
    for number, part in enumerate(_PART_RE.split(text or "")):
        for word in _words(part):
            words.append(word)
            parts.append(number)
    return words, parts


def _album_start(title_words: list[str], parts: list[int], artist_words: list[str],
                 album_words: list[str], various: bool) -> int | None:
    """Where the album's title starts in a release name, or None if it is not there.

    Straight after the artist, a year between them allowed. A compilation may
    also open any part of the name, VA aside: "VA-Ibiza_Annual_2012", "Ministry
    of Sound - Ibiza Annual 2012 [FLAC]", or just "Deep & Chilled EUPHORIA".
    """
    if title_words[:len(artist_words)] == artist_words:
        start = len(artist_words)
        if (start < len(title_words) and _YEAR_RE.match(title_words[start])
                and title_words[start + 1:start + 1 + len(album_words)] == album_words):
            start += 1
        if title_words[start:start + len(album_words)] == album_words:
            return start
    if not various:
        return None
    for start in range(len(title_words)):
        part_opens = parts.index(parts[start])
        if (title_words[part_opens:start] in _VA_FORMS
                and title_words[start:start + len(album_words)] == album_words):
            return start
    return None


def _mixed_by_someone_else(title_words: list[str], artist_words: list[str]) -> bool:
    """ "Ibiza Euphoria - Mixed By Dave Pearce" is not Matt Darey's Ibiza Euphoria."""
    for i in range(len(title_words) - 1):
        if title_words[i] in ("mixed", "mix") and title_words[i + 1] == "by":
            return title_words[i + 2:i + 2 + len(artist_words)] != artist_words
    return False


def describe_release(release: dict, artist: str, album_title: str, various: bool = False,
                     atmos: bool = False) -> dict | None:
    """What a release is, or None when it is not this artist's copy of this album.

    The album has to come straight after the artist (a year between them is
    allowed), so "George_Michael-True_Faith" is not Faith and "Faithful" is not
    either. And it has to stop there: what follows in the same part of the name
    must be tags, so "Grace_Around_The_World" is not Grace. A compilation
    (various) is posted under VA or by its title, so may start elsewhere (see
    _album_start), and when the name says who mixed it, that has to be the
    artist. Returns the source (CD, WEB, Vinyl), the format, the bit depth and
    whether it is a special edition, plus a label for the user to read.

    atmos turns Atmos around: required rather than refused, beside the album's
    own title ("Automatic for the People (Dolby Atmos for Headphones)"). What
    turns up as Atmos in the audio category is binaural or stereo FLAC; anything
    else that is more than two channels, or video, is still no use.
    """
    title_words, parts = _words_and_parts(release.get("title", ""))
    # An album's first track may be "X featuring Y"; the release is X's.
    artist_words = _words(clean_artist(artist))
    album_words = _words(album_title)
    if not (artist_words and album_words):
        return None
    start = _album_start(title_words, parts, artist_words, album_words, various)
    if start is None:
        return None
    end = start + len(album_words)
    if (end < len(title_words) and parts[end] == parts[end - 1]
            and not (title_words[end].isdigit() or title_words[end] in _TAG_WORDS
                     or (various and title_words[end] == "mixed"))):
        return None
    if various and artist_words not in _VA_FORMS and _mixed_by_someone_else(title_words, artist_words):
        return None
    tail = title_words[end:]
    # "[2 CDs]" is two discs, not a CD single.
    extra = {word for i, word in enumerate(tail) if not (word == "cds" and i and tail[i - 1].isdigit())}

    if atmos != ("atmos" in extra):
        return None
    if extra & ((_UNUSABLE_WORDS - {"atmos"}) | _VIDEO_WORDS) or {"5", "1"} <= extra or "channels" in extra:
        return None
    if (extra & _VARIANT_WORDS) - set(album_words):
        return None
    described = _what_it_is(release, extra)
    if atmos:
        described["label"] += ", Dolby Atmos"
    return described


def _what_it_is(release: dict, extra: set[str]) -> dict:
    """Source (CD, WEB, Vinyl), format, bit depth and edition, from the words
    after the title and Prowlarr's categories, plus a label for the user."""
    categories = {c.get("id") for c in release.get("categories") or []}
    if extra & _VINYL_WORDS or {"32bit", "wavpack"} & extra:
        source = "Vinyl"
    elif extra & _WEB_WORDS:
        source = "WEB"
    else:
        # Untagged posts are old scene CD rips by convention.
        source = "CD"

    if extra & _WAVPACK_WORDS:
        fmt = "WavPack"
    elif extra & _LOSSLESS_WORDS or LOSSLESS_CATEGORY in categories:
        fmt = "FLAC"
    elif extra & _MP3_WORDS or MP3_CATEGORY in categories:
        fmt = "MP3"
    else:
        fmt = ""

    if "32bit" in extra or ("32" in extra and "bit" in extra):
        bits = 32
    elif "24bit" in extra or "24" in extra or "hires" in extra:
        bits = 24
    else:
        bits = 16

    lossless = fmt in ("FLAC", "WavPack")
    label = " ".join(part for part in (source, fmt or "audio", f"{bits}-bit" if bits > 16 and lossless else "") if part)
    return {
        "source": source,
        "format": fmt,
        "lossless": lossless,
        "bits": bits,
        "edition": bool(extra & _EDITION_WORDS),
        "label": label,
    }


# What a single, EP or CD single says it is.
_SINGLE_WORDS = {"single", "ep", "cdm", "cds", "maxi", "promo", "vls", "remixes"}
# Another version of the song, which a single often carries beside the one wanted.
_MIX_WORDS = {"remix", "remixes", "rmx", "mix", "edit", "extended", "dub", "vip", "rework", "radio", "club", "version"}
# Between the first artist and the title, a second artist joins with one of these.
_JOINED_RE = re.compile(r"(?i)(\band\b|&|\bfeat|\bft\b|\bvs\b|\bx\b|\bwith\b|,)")
_BRACKETED_RE = re.compile(r"\s*[(\[{][^)\]}]*[)\]}]")


def main_artist(artist: str) -> str:
    """The first of a track's artists, featured ones dropped: "Mr. Probz,
    Robin Schulz" and "Calvin Harris feat. Ellie Goulding" -> their first.
    "Simon and Garfunkel" is one act, and stays whole."""
    first = re.split(r"\s*(?:,|&|\bx\b|\bvs\.?(?=\s))\s*", artist or "", maxsplit=1)[0]
    return clean_artist(first)


def song_title(title: str) -> str:
    """The song a version belongs to: "Waves (Robin Schulz Radio Edit)" and
    "Golden - David Guetta REM/X" -> "Waves", "Golden". A single is named
    after the song, and its versions are files inside it."""
    bare = _BRACKETED_RE.sub("", title or "").split(" - ")[0].strip()
    return bare or (title or "")


def describe_single(release: dict, artist: str, title: str) -> dict | None:
    """What a release is, or None when it is not a single, EP or CD single of
    this artist's song.

    The release has to open with the track's first artist; a second artist
    may follow in the same part of the name ("Calvin_Harris_and_Clementine_
    Douglas-Blessings"), and the song's title opens the next part, or follows
    straight on. Words after the title in its own part must be tags, a
    single's words, or the version asked for ("Blessings_Cassian_Remix" for
    "Blessings (Cassian Remix)"). Live, acoustic and the like are another
    recording, unless the title says so; another mix is allowed, since
    singles carry several and the file inside is matched by its title, but
    is tried after the plain one ("other_mix"). A release whose name does not
    say single is taken for one only if it is no bigger than
    PROWLARR_SINGLE_MAX_MB: past that it is an album named after the song.
    """
    name = release.get("title", "")
    title_words, parts = _words_and_parts(name)
    artist_words = _words(main_artist(artist))
    song_words = _words(song_title(title))
    wanted = set(_words(title))
    if not (artist_words and song_words) or title_words[:len(artist_words)] != artist_words:
        return None
    start = len(artist_words)
    if title_words[start:start + len(song_words)] != song_words:
        # Another artist joined to the first, then the title in the next part.
        artist_part = parts[start - 1]
        start = next((i for i in range(start, len(title_words)) if parts[i] != artist_part), None)
        # The scene's underscores and dots are spaces: "Calvin_Harris_and_Clementine_Douglas".
        first_part = re.sub(r"[_.]", " ", _PART_RE.split(name)[artist_part])
        if (start is None or not _JOINED_RE.search(first_part)
                or title_words[start:start + len(song_words)] != song_words):
            return None
    end = start + len(song_words)
    following = [w for i, w in enumerate(title_words[end:], end) if parts[i] == parts[end - 1]]
    if any(not (w.isdigit() or w in _TAG_WORDS or w in _SINGLE_WORDS or w in wanted) for w in following):
        return None
    tail = title_words[end:]
    extra = {word for i, word in enumerate(tail) if not (word == "cds" and i and tail[i - 1].isdigit())}
    if extra & (_UNUSABLE_WORDS | _VIDEO_WORDS) or {"5", "1"} <= extra or "channels" in extra:
        return None
    if (extra & _VARIANT_WORDS) - _SINGLE_WORDS - _MIX_WORDS - wanted:
        return None
    says_single = bool(extra & _SINGLE_WORDS)
    if not says_single and (release.get("size") or 0) > PROWLARR_SINGLE_MAX_MB * 1_000_000:
        return None
    described = _what_it_is(release, extra)
    described["other_mix"] = bool((extra & _MIX_WORDS) - wanted)
    return described


def rank_singles(releases: list[dict], artist: str, title: str) -> list[dict]:
    """This track's singles, EPs and CD singles in the order to try them: the
    plain one before one named for another mix, then by quality as albums are."""
    ranked = [
        {**release, "described": described}
        for release in releases
        if (described := describe_single(release, artist, title))
    ]
    return sorted(ranked, key=lambda r: (r["described"]["other_mix"], release_preference(r["described"])))


def release_preference(described: dict) -> tuple:
    """Smaller tries first: CD and WEB FLAC at 16-bit, then 24-bit, then MP3,
    then anything of unknown format, and vinyl after all of them. Inside each,
    the plain album before its special editions."""
    if described["source"] == "Vinyl":
        group = 4
    elif described["lossless"]:
        group = 0 if described["bits"] == 16 else 1
    elif described["format"] == "MP3":
        group = 2
    else:
        group = 3
    return (group, not described["lossless"], described["edition"])


def rank_releases(releases: list[dict], artist: str, album_title: str,
                  various: bool = False, other_titles: tuple[str, ...] = (),
                  atmos: bool = False) -> list[dict]:
    """This album's releases in the order to try them, each with its description
    under "described". Anything that is not this album, under its own title or
    one of its other ones, is left out, as is anything that is not its Atmos
    release when atmos asks for that."""
    ranked = []
    for release in releases:
        described = next((
            found for title in (album_title, *other_titles)
            if (found := describe_release(release, artist, title, various, atmos=atmos))
        ), None)
        if described:
            ranked.append({**release, "described": described})
    # sorted() is stable, so Prowlarr's own order settles the ties.
    return sorted(ranked, key=lambda r: release_preference(r["described"]))
