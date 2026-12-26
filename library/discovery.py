"""
MusicGrabber - Music discovery

Finding artists a user does not already have. Kept deliberately out of `app.py`,
which is already 6,600 lines and did not need the company.

Design notes, because the measurements behind them are not obvious from the code:

1. **Apple Music leads, ListenBrainz fills in.** Deezer led until it announced
   the end of its public API for January 2027. Apple's web catalogue
   (`toolkit/apple_catalogue.py`) needs no account either and answered for every
   seed tried, two of which Deezer drew a blank on. Its lists stop at twenty
   artists, and in a big library most of the twenty are already owned: The
   Prodigy left one new name, Nine Inch Nails two. So when a list comes up short,
   the artists like *those* artists are asked for as well, which left 30 and 44
   to choose from. ListenBrainz stays for whoever Apple has never heard of.

2. **Resolving the artist is where the real bugs live.** The first search result
   is not always the artist you meant, so the catalogue client takes the closest
   whole-name match, and Apple's own order, best known first, settles ties.

3. **Name matching is `artist_credit_match_score`, not a fresh normaliser.** It
   already understands "feat." and collaborator presentation, and on real
   failures it scores "Jay Burnett" against a suggested "Marcos Brunet" at 0.00
   while still scoring "The Chemical Brothers" against "Chemical Brothers" at
   1.00. Hence the floor at 1.0. Without this, discovery cheerfully recommended
   Spanish-language worship music off the back of a compilation credit, which is
   a memorable way to lose someone's trust.

4. **A suggestion you already own is not a discovery.** Measured before this
   was added: 61% of raw suggestions were already in the library, rising to 90%
   for Taylor Swift and 80% for Nirvana. Filtering against the library index is
   not a refinement, it is the difference between the feature working and not.

5. **Nothing in here may raise into a caller.** Discovery is a nicety. A dead
   upstream returns an empty list and the page says so; it never 500s. If the
   library index cannot say what is owned, nothing is filtered, because showing
   a few familiar names beats showing an empty page.

6. **Taste seeds: Native, then Navidrome, then Plex, then the library, then
   downloads, in that order, never blended.** Native's own play history leads,
   but only once the last thirty days hold twenty plays: it is this account's
   own listening and the most recent signal there is, yet a fresh install has
   three test plays and a media server has years of counts, so a thin history
   must not outvote a rich one. Measured (see docs/music-discovery-research.md
   sections 6 and 9): Navidrome's play counts are the cleanest weighted signal on
   offer when it is configured; Plex's are the same kind of signal, added later
   (2026-11-03) and so far unmeasured on a real library, and sit third only
   because Navidrome was first. The library index is the dependable, unweighted
   floor underneath them, and download history is a distant last, on one real
   box actively led by `jawed`, a YouTube test video, not a taste. Averaging
   signals on different scales would be inventing a ranking none
   of them gave us, the same objection as merging Apple with ListenBrainz
   above, so the first source that answers wins outright. "Various Artists" is
   dropped from every one of them; it is not a taste, it is 128 compilation
   albums on one real library alone.
"""

import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from toolkit import apple_catalogue, listenbrainz
from library import library_index, play_history
from core.constants import (
    MUSIC_DIR,
    NATIVE_SEED_DAYS,
    NATIVE_SEED_MIN_PLAYS,
    TIMEOUT_HTTP_REQUEST,
    LISTENBRAINZ_API_URL,
    TIMEOUT_LISTENBRAINZ,
    VERSION,
)
from core.settings import get_setting
from core.utils import artist_credit_match_score, subsonic_auth_params
from metadata.mbclient import mb_get

# A name has to look like the artist we asked for. 1.0 admits "The Chemical
# Brothers" matching "Chemical Brothers"; the impostors in the docstring all
# score 0.50 or below.
NAME_MATCH_FLOOR = 1.0

# Apple's most, and how many of the closest are asked in turn when that is not enough.
_RELATED_LIMIT = 20
_FURTHER_ARTISTS = 6
_FURTHER_WORKERS = 3
_ROW_WORKERS = 5

# Related artists change on a timescale of months. An hour is plenty, and it
# matters because the point of this feature is clicking through artist after
# artist, which would otherwise be one API round trip per click.
_CACHE_TTL_SECONDS = 3600

# How deep into someone's listening to go looking for seeds. Rows are built from
# a random draw out of this, so it wants to be comfortably bigger than the five
# rows on screen; forty is deep enough that a well-stocked library keeps turning
# up something different, and shallow enough that it is still music you like.
_SEED_POOL = 40

_USER_AGENT = {"User-Agent": f"MusicGrabber/{VERSION} (self-hosted music tool)"}

_LB_ALGORITHM = (
    "session_based_days_7500_session_300_contribution_5"
    "_threshold_10_limit_100_filter_True_skip_30"
)

_cache: dict[tuple[str, str], tuple[float, list]] = {}
_cache_lock = threading.Lock()


def _cached(kind: str, key: str):
    with _cache_lock:
        hit = _cache.get((kind, key.casefold()))
    if hit and time.monotonic() - hit[0] < _CACHE_TTL_SECONDS:
        return hit[1]
    return None


def _remember(kind: str, key: str, value: list) -> list:
    with _cache_lock:
        _cache[(kind, key.casefold())] = (time.monotonic(), value)
    return value


def reset_cache() -> None:
    """Forget everything. Tests, and anyone debugging a stale suggestion."""
    with _cache_lock:
        _cache.clear()


# ── Apple Music ─────────────────────────────────────────────────────────

def resolve_artist(name: str) -> dict | None:
    """The Apple artist a name actually refers to, as {"id", "name"}, or None."""
    name = (name or "").strip()
    if not name:
        return None
    cached = _cached("resolve", name)
    if cached is not None:
        return cached[0]
    try:
        artist = apple_catalogue.find_artist(name)
    except Exception:
        return None          # a transient upstream is not worth remembering
    # A name nothing matches is cached too. "No such artist" is a real answer and
    # re-asking about it on every hop through the rabbit hole is rude.
    _remember("resolve", name, [artist])
    return artist


def _related_to(artist_id: str) -> list[dict]:
    """Apple's artists like this one, closest first. [] when it cannot say."""
    cached = _cached("related", artist_id)
    if cached is not None:
        return cached
    try:
        found = apple_catalogue.similar_artists(artist_id, _RELATED_LIMIT)
    except Exception:
        return []
    # The id comes along because resolving the same artist by name later is a
    # whole extra round trip, and this feature's entire shape is clicking from
    # one artist to the next.
    return _remember("related", artist_id, [
        {"artist": a["name"], "apple_id": a["id"], "picture": a["picture"]} for a in found
    ])


def _apple_related(name: str) -> list[dict]:
    artist = resolve_artist(name)
    return _related_to(artist["id"]) if artist else []


def _apple_related_further(name: str) -> list[dict]:
    """Artists like the closest few, everyone's best match first."""
    nearest = _apple_related(name)[:_FURTHER_ARTISTS]
    if not nearest:
        return []
    with ThreadPoolExecutor(max_workers=_FURTHER_WORKERS) as pool:
        lists = list(pool.map(lambda a: _related_to(a["apple_id"]), nearest))
    return [found[depth] for depth in range(_RELATED_LIMIT) for found in lists if depth < len(found)]


def top_songs(artist: dict, limit: int) -> list[dict]:
    """An artist's best-known songs that can be previewed, best known first.

    Songs they only guest on are left out while there are others: Apple counts
    "Bad Habits (feat. Bring Me the Horizon)" as one of theirs, and an Ed Sheeran
    single is a strange way to introduce anybody.
    """
    songs = [s for s in apple_catalogue.top_songs(artist["id"], limit) if s["title"] and s["preview"]]
    name = artist["name"].casefold()
    return [s for s in songs if name in s["artist"].casefold()] or songs


# ── ListenBrainz ────────────────────────────────────────────────────────

def _listenbrainz_related(name: str) -> list[dict]:
    """The original source. Kept as a supplement, no longer relied upon."""
    try:
        mb = mb_get(
            "https://musicbrainz.org/ws/2/artist",
            params={"query": name, "limit": 1, "fmt": "json"},
            timeout=TIMEOUT_LISTENBRAINZ,
        )
        if mb.status_code != 200:
            return []
        hits = mb.json().get("artists", []) or []
        if not hits:
            return []
        with httpx.Client(timeout=TIMEOUT_LISTENBRAINZ, headers=_USER_AGENT) as client:
            lb = client.get(
                "https://labs.api.listenbrainz.org/similar-artists/json",
                params={"artist_mbids": hits[0]["id"], "algorithm": _LB_ALGORITHM},
            )
            if lb.status_code != 200:
                return []
            return [
                {"artist": e["name"], "apple_id": None, "picture": None}
                for e in lb.json() if e.get("name")
            ]
    except Exception:
        return []


# ── Public API ──────────────────────────────────────────────────────────

def _owned_artists(user_id: str | None) -> set[str] | None:
    """The identities already in this user's library, or None if we cannot tell.

    None and the empty set mean very different things here, which is why the
    index distinguishes them: None is "I could not look", and must never be
    treated as "they own nothing", or discovery would confidently re-suggest
    their entire record collection back at them.
    """
    root = str(Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id)))
    cached = _cached("owned", root)
    if cached is not None:
        return cached[0]
    try:
        owned = library_index.known_artists(root)
    except Exception:
        owned = None
    _remember("owned", root, [owned])
    return owned


def _identity(name: str) -> str | None:
    from library.library_index import _tag_keys
    return _tag_keys(name, "x")[0]


def similar_artists(
    name: str,
    limit: int = 25,
    *,
    user_id: str | None = None,
    exclude_owned: bool = True,
) -> list[dict]:
    """Artists resembling `name` that the user does not already have.

    Apple's closest artists lead, then the artists like those, and ListenBrainz
    only when both leave the list short. Each is appended rather than merged by
    rank: they score on different scales, and pretending otherwise would be
    inventing a ranking none of them gave us.

    `exclude_owned` is the difference between discovery and a list of records
    already on the shelf. It is skipped, deliberately and silently, when the
    index cannot say what is owned: a page with a few familiar names on it is a
    great deal more use than an empty one.

    An empty list means nobody could help, which is a normal answer here.
    """
    name = (name or "").strip()
    if not name:
        return []
    cache_key = f"{name}\x00{user_id or ''}\x00{int(exclude_owned)}"
    cached = _cached("similar", cache_key)
    if cached is not None:
        ordered, exhausted = cached
        if exhausted or len(ordered) >= limit:
            return ordered[:limit]

    owned = _owned_artists(user_id) if exclude_owned else None

    seen: set[str] = set()
    ordered: list[dict] = []
    sources = (_apple_related, _apple_related_further, _listenbrainz_related)
    for source in sources:
        for entry in source(name):
            artist = entry["artist"]
            key = artist.casefold()
            if key in seen or artist_credit_match_score(name, artist) >= NAME_MATCH_FLOOR:
                continue          # not itself, and not the same name twice
            if owned is not None:
                identity = _identity(artist)
                if identity and identity in owned:
                    continue      # they have this one already
            seen.add(key)
            ordered.append(entry)
        if len(ordered) >= limit:
            break                 # enough; no need to trouble anybody else

    _remember("similar", cache_key, [ordered, source is sources[-1]])
    return ordered[:limit]


def artist_taster(
    name: str,
    *,
    apple_id: str | None = None,
    user_id: str | None = None,
) -> dict | None:
    """One track to introduce an artist by, with a preview.

    Not simply their biggest hit. The whole premise is that the listener does not
    know this artist, so a track they already own is a wasted introduction, and
    the most famous song is the one they are most likely to have. We take the top
    ten and offer the highest-ranked one that is not already in their library.

    If they own all ten, the hit is returned anyway and flagged as owned; at that
    point the honest thing is to say "you have this" rather than dig for an
    obscurity nobody chose.

    Apple's preview is an AAC clip of up to 90 seconds on its own CDN, needs no key and no
    account, and is what makes hovering to listen possible at all.
    """
    artist = {"id": apple_id, "name": name} if apple_id else resolve_artist(name)
    if not artist:
        return None
    name = artist["name"]

    cache_key = f"{artist['id']}\x00{user_id or ''}"
    cached = _cached("taster", cache_key)
    if cached is not None:
        return cached[0]

    try:
        tracks = top_songs(artist, 10)
    except Exception:
        return None
    if not tracks:
        return None

    root = str(Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id)))
    chosen = tracks[0]
    for track in tracks:
        try:
            hits = library_index.find_by_tags(root, name, track["title"])
        except Exception:
            hits = None
        if hits is not None and not hits:
            chosen = track        # a completed index says they have not got this one
            break

    taster = {
        "artist": name,
        "title": chosen["title"],
        "preview_url": chosen["preview"],
        "apple_id": artist["id"],
        "duration": chosen["duration"],
        "cover": chosen["cover"],
        "owned": chosen is tracks[0] and _owns(root, name, tracks[0]["title"]),
    }
    _remember("taster", cache_key, [taster])
    return taster


def _owns(root: str, artist: str, title: str) -> bool:
    try:
        hits = library_index.find_by_tags(root, artist, title)
    except Exception:
        return False
    return bool(hits)


# ── Taste seeds ─────────────────────────────────────────────────────────

def _is_various_artists(name: str | None) -> bool:
    return (name or "").strip().casefold() == "various artists"


def _native_seeds(user_id: str | None, limit: int) -> list[dict]:
    """Seed artists from what this account has played in Native lately.

    Our own scrobbles (`library/play_history.py`), so no service to configure and
    no other account's listening mixed in. It answers only when the recent window
    holds `NATIVE_SEED_MIN_PLAYS` real plays: below that it is a handful of test
    plays rather than a taste, and the rest of the chain, which has far more to go
    on, should be asked instead. "Various Artists" is not a taste here either.
    """
    try:
        artists = play_history.top_artists(user_id, days=NATIVE_SEED_DAYS, limit=limit + 1)
    except Exception:
        return []

    artists = [a for a in artists if a.get("artist") and not _is_various_artists(a["artist"])]
    if sum(int(a.get("plays") or 0) for a in artists) < NATIVE_SEED_MIN_PLAYS:
        return []
    return [
        {
            "artist": a["artist"],
            "reason": f"Because you have been playing {a['artist']}",
            "weight": int(a["plays"]),
        }
        for a in artists[:limit]
    ]


def _navidrome_seeds(user_id: str | None, limit: int) -> list[dict]:
    """Seed artists from Navidrome's most-played albums.

    The cleanest weighted signal available, when Navidrome is configured at
    all. `getAlbumList2?type=frequent` is Navidrome's own most-played sort, so
    the summing here is only needed to fold multiple albums by one artist
    together, not to do the ranking ourselves.
    """
    url = get_setting("navidrome_url", user_id=user_id)
    user = get_setting("navidrome_user", user_id=user_id)
    passwd = get_setting("navidrome_pass", user_id=user_id)
    if not (url and user and passwd):
        return []

    try:
        params = subsonic_auth_params(user, passwd)
        params.update({"type": "frequent", "size": 120})
        resp = httpx.get(
            f"{url.rstrip('/')}/rest/getAlbumList2",
            params=params,
            timeout=TIMEOUT_HTTP_REQUEST,
            headers=_USER_AGENT,
        )
        if resp.status_code != 200:
            return []
        data = resp.json().get("subsonic-response", {})
        if data.get("status") != "ok":
            return []
        albums = data.get("albumList2", {}).get("album", []) or []
    except Exception:
        return []

    counts: dict[str, int] = {}
    for album in albums:
        artist = (album.get("artist") or "").strip()
        if not artist or _is_various_artists(artist):
            continue          # 128 compilation albums, not a taste
        counts[artist] = counts.get(artist, 0) + int(album.get("playCount") or 0)

    ranked = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    return [
        {"artist": artist, "reason": f"Because you listen to {artist}", "weight": count}
        for artist, count in ranked[:limit]
    ]


def _plex_seeds(user_id: str | None, limit: int) -> list[dict]:
    """Seed artists from Plex's most-played tracks.

    Plex keeps a play count on every track (`viewCount`) and sorts by it, so each
    music section is asked for its most-played tracks, folded into artists as the
    Navidrome seed folds albums: into the album artist (`grandparentTitle`). A
    track's `originalTitle` is its own artist tag, verbatim, wherever that differs,
    so it is used only on a "Various Artists" album, where it is the one name
    worth having. Anywhere else it is "Massive Attack feat. Horace Andy", which
    would split the band's plays and seed a search for an artist nobody is.
    """
    url = get_setting("plex_url", user_id=user_id)
    token = get_setting("plex_token", user_id=user_id)
    if not (url and token):
        return []

    counts: dict[str, int] = {}
    try:
        headers = {**_USER_AGENT, "X-Plex-Token": token, "Accept": "application/json"}
        with httpx.Client(timeout=TIMEOUT_HTTP_REQUEST, headers=headers) as client:
            sections = client.get(f"{url.rstrip('/')}/library/sections").json()
            for section in sections.get("MediaContainer", {}).get("Directory", []) or []:
                if section.get("type") != "artist":
                    continue          # films and TV, not a taste in music
                resp = client.get(
                    f"{url.rstrip('/')}/library/sections/{section['key']}/all",
                    params={"type": 10, "sort": "viewCount:desc",
                            "X-Plex-Container-Start": 0, "X-Plex-Container-Size": 500},
                )
                if resp.status_code != 200:
                    continue
                for track in resp.json().get("MediaContainer", {}).get("Metadata", []) or []:
                    plays = int(track.get("viewCount") or 0)
                    artist = (track.get("grandparentTitle") or "").strip()
                    if not artist or _is_various_artists(artist):
                        artist = (track.get("originalTitle") or "").strip()
                    if not plays or not artist or _is_various_artists(artist):
                        continue
                    counts[artist] = counts.get(artist, 0) + plays
    except Exception:
        return []

    ranked = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    return [
        {"artist": artist, "reason": f"Because you listen to {artist}", "weight": count}
        for artist, count in ranked[:limit]
    ]


def _listenbrainz_seeds(user_id: str | None, limit: int) -> list[dict]:
    """Seed artists from ListenBrainz's weekly top artists for this account.

    Native's plays reach ListenBrainz through scrobbling, and so may every other
    player the person owns, so this can know a taste Native alone never saw.
    Only listenbrainz.org keeps the statistics: an account pointed at a
    compatible server (Maloja, Koito) has none to ask, so it is skipped.
    The username is the one its Test (or Save's config check) filled in.
    """
    username = get_setting("listenbrainz_user", "", user_id=user_id)
    server = (get_setting("listenbrainz_url", "", user_id=user_id) or "").strip().rstrip("/")
    if not username or (server and server != LISTENBRAINZ_API_URL.rstrip("/")):
        return []
    try:
        artists = listenbrainz.top_artists(username, limit + 1)
    except Exception:
        return []
    return [
        {"artist": artist, "reason": f"Because you have been listening to {artist}", "weight": listens}
        for artist, listens in artists
        if not _is_various_artists(artist)
    ][:limit]


def _library_seeds(user_id: str | None, limit: int) -> list[dict]:
    """Seed artists by track count from the library index.

    The dependable floor: no external service to configure, and it knows what
    you own even if it has no idea what you actually play.
    """
    root = str(Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id)))
    try:
        with library_index.index_conn(read_only=True) as conn:
            rows = conn.execute(
                """
                SELECT artist, COUNT(*) n FROM library_files
                WHERE root_path = ? AND artist IS NOT NULL AND artist != ''
                GROUP BY artist_key
                ORDER BY n DESC
                LIMIT ?
                """,
                (root, limit + 1),          # +1 headroom for a filtered "Various Artists"
            ).fetchall()
    except Exception:
        return []

    seeds = []
    for artist, n in rows:
        if not artist or _is_various_artists(artist):
            continue
        seeds.append({
            "artist": artist,
            "reason": f"Because your library is full of {artist}",
            "weight": int(n),
        })
        if len(seeds) >= limit:
            break
    return seeds


def _download_seeds(limit: int) -> list[dict]:
    """Seed artists from completed download jobs.

    The weakest signal by a distance. On a real box the top "artist" by
    download count was `jawed`, a YouTube test video, followed by `Test
    Artist`; still worth a try when nothing else is configured.
    """
    from core.db import db_conn

    try:
        with db_conn() as conn:
            rows = conn.execute(
                """
                SELECT artist, COUNT(*) n FROM jobs
                WHERE status LIKE 'completed%' AND artist IS NOT NULL AND artist != ''
                AND (source IS NULL OR source != 'library_rebuild')
                GROUP BY LOWER(artist)
                ORDER BY n DESC
                LIMIT ?
                """,
                (limit + 1,),          # +1 headroom for a filtered "Various Artists"
            ).fetchall()
    except Exception:
        return []

    seeds = []
    for artist, n in rows:
        if not artist or _is_various_artists(artist):
            continue
        seeds.append({
            "artist": artist,
            "reason": f"Because you downloaded {artist}",
            "weight": int(n),
        })
        if len(seeds) >= limit:
            break
    return seeds


def pick_seeds(pool: list[dict], limit: int) -> list[dict]:
    """`limit` seeds drawn from a ranked pool, favouring the top without marrying it.

    Handing back the same top five every time means the same five rows every
    time, which goes stale in roughly two visits. Drawing purely at random goes
    too far the other way and buries what you actually listen to under the one
    album you bought by mistake in 2009.

    So the draw is weighted by *rank*, not by the play count itself: one artist
    with ten times everyone else's plays would otherwise win every single draw,
    which is how we ended up here. Your favourite comes up often, the long tail
    comes up sometimes, and the page is different on every refresh.
    """
    remaining = list(pool)
    picked: list[dict] = []
    while remaining and len(picked) < limit:
        # 1/2, 1/3, 1/4 ... against position in what is left, so the top of the
        # pile stays the likeliest without ever being a foregone conclusion.
        weights = [1.0 / (i + 2) for i in range(len(remaining))]
        picked.append(remaining.pop(random.choices(range(len(remaining)), weights=weights)[0]))
    return picked


def taste_seeds(user_id: str | None = None, limit: int = 12) -> tuple[list[dict], str]:
    """Artists to build "Find New Artists" rows from, and which source they came from.

    Native's own play history (once there is enough of it), then Navidrome, then
    Plex, then ListenBrainz's weekly top artists, then the library index, then
    download history, in that fixed order; the
    first one that yields anything wins outright, never a blend. The signals
    live on different scales, so averaging them would invent a ranking none of
    them actually gave us. See point 6 for the measurements behind the ordering.

    Whichever source answers is asked for a deep pool and then drawn from at
    random by `pick_seeds`, so two visits are not the same five rows. Ranking
    still matters; it decides the odds, not the outcome.

    Never raises. A source that cannot answer is skipped, not fatal; if
    nothing can answer at all, that is `([], "none")`, which is a normal
    result here, not an error.
    """
    for signal, source in (
        ("native", lambda: _native_seeds(user_id, _SEED_POOL)),
        ("navidrome", lambda: _navidrome_seeds(user_id, _SEED_POOL)),
        ("plex", lambda: _plex_seeds(user_id, _SEED_POOL)),
        ("listenbrainz", lambda: _listenbrainz_seeds(user_id, _SEED_POOL)),
        ("library", lambda: _library_seeds(user_id, _SEED_POOL)),
        ("downloads", lambda: _download_seeds(_SEED_POOL)),
    ):
        try:
            seeds = source()
        except Exception:
            seeds = []
        if seeds:
            return pick_seeds(seeds, limit), signal
    return [], "none"


def discovery_rows(
    user_id: str | None = None, limit: int = 5, per_row: int = 10
) -> tuple[list[dict], str]:
    """Rows of "artists like X" built from `taste_seeds`, and where the seeds came from.

    Returns the signal alongside the rows so a caller wanting both does not have
    to pick the seeds twice; the empty-page message depends on knowing whether we
    had nothing to go on or simply found nothing new, and asking again would mean
    a second trip to Navidrome or the database for an answer we already had.

    Ownership filtering already happens inside `similar_artists`; this does
    not repeat it. A seed whose suggestions all turn out to be things the user
    already owns comes back empty and is skipped rather than shown as a row
    with nothing in it, which is why more seeds are asked for than rows are
    needed: `taste_seeds`'s own default of up to twelve gives this room to
    skip a few duds and still fill the page. They are asked for a pageful at a
    time, side by side, because somebody is watching a spinner.
    """
    seeds, signal = taste_seeds(user_id=user_id)

    def row(seed):
        try:
            artists = similar_artists(seed["artist"], limit=per_row, user_id=user_id)
        except Exception:
            artists = []
        return {"seed": seed["artist"], "reason": seed["reason"], "artists": artists}

    rows: list[dict] = []
    with ThreadPoolExecutor(max_workers=_ROW_WORKERS) as pool:
        for start in range(0, len(seeds), limit):
            # An empty row was all owned already, or nobody answered.
            rows += [r for r in pool.map(row, seeds[start:start + limit]) if r["artists"]]
            if len(rows) >= limit:
                break
    return rows[:limit], signal
