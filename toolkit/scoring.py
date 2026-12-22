"""
MusicGrabber - Search result scoring

Query-aware relevance scoring shared by every source: artist and title
matching, stopword-free normalisation, live/remix/variant penalties, the
official-channel bonuses, and the duration sanity checks. It grew up inside
youtube.py because YouTube was the first source, and every source since has
imported YouTube just to be scored, which is how a module about yt-dlp ended
up being load-bearing for Monochrome.
"""

import re

from core.constants import MIN_SONG_DURATION_SECS, QUERY_MISSING_WORD_CAP, QUERY_MISSING_WORD_PENALTY, SEQUENCE_CLASH_PENALTY
from toolkit.matching import (
    compute_match_confidence, sequence_clash, split_lyrics_rating, strip_accents, words_only,
)


def parse_duration(seconds: float) -> str:
    """Convert seconds to MM:SS or HH:MM:SS format"""
    seconds = int(seconds)
    if seconds < 3600:
        return f"{seconds // 60}:{seconds % 60:02d}"
    return f"{seconds // 3600}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"


def parse_duration_string(text: str | None) -> int | None:
    """A result's "M:SS" or "H:MM:SS" duration back into seconds, or None."""
    if not isinstance(text, str):
        return None
    parts = text.split(":")
    try:
        if len(parts) == 2:
            secs = int(parts[0]) * 60 + int(parts[1])
        elif len(parts) == 3:
            secs = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        else:
            return None
    except ValueError:
        return None
    return secs if secs > 0 else None


def positive_seconds(value, scale: float = 1.0) -> float | None:
    """A length from somebody else's data as seconds, or None if it is not one.

    scale is what the source counts in per second: 1000 for milliseconds.
    Booleans, strings, zero, negatives, NaN and infinity all come back None,
    because an API that says a track lasts True seconds is not to be trusted.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not (0 < value < float("inf")):
        return None
    return round(value / scale, 3)


def within_length(actual: float, expected: float, floor_secs: float, ratio: float) -> bool:
    """Whether actual is within floor_secs or ratio of expected, whichever is wider."""
    return abs(actual - expected) <= max(floor_secs, expected * ratio)


def _normalise_search_text(text: str) -> str:
    """Normalise text for loose search matching, in any script."""
    text = re.sub(r'[\(\[][^\)\]]*[\)\]]', '', text.lower())
    return words_only(text)


_ARTIST_MATCH_NOISE = frozenset({
    "feat", "ft", "featuring", "with", "vs", "x", "and", "the",
})


def _normalise_search_title_text(text: str) -> str:
    """Normalise title text while stripping common collaborator clauses."""
    text = _normalise_search_text(text or "")
    text = re.sub(r'\b(?:feat|ft|featuring)\b\s+.*$', '', text).strip()
    return re.sub(r'\s+', ' ', text).strip()


def _artist_match_tokens(text: str) -> set[str]:
    """Return significant artist tokens for loose collaborator/order matching."""
    norm = _normalise_search_text(text or "")
    if not norm:
        return set()
    tokens = {t for t in norm.split() if t and t not in _ARTIST_MATCH_NOISE}
    return tokens or set(norm.split())


def _token_overlap_ratio(expected: set[str], candidate: set[str]) -> float:
    """How much of the smaller token set overlaps with the other."""
    if not expected or not candidate:
        return 0.0
    smaller = min(len(expected), len(candidate))
    if smaller <= 0:
        return 0.0
    return len(expected & candidate) / smaller


def _artist_match_strength(expected_artist: str, *candidate_artists: str) -> float:
    """Return best overlap strength between expected artist and candidate artist text.

    1.0 means the smaller set is fully contained in the larger one, which covers
    collaborator separator changes and artist-order swaps.
    """
    expected_tokens = _artist_match_tokens(expected_artist)
    if not expected_tokens:
        return 0.0
    best = 0.0
    for candidate in candidate_artists:
        strength = _token_overlap_ratio(expected_tokens, _artist_match_tokens(candidate))
        if strength > best:
            best = strength
    return best


_VARIATION_RE = re.compile(
    r'\b(remix|extended|live|acoustic|instrumental|cover|edit|mix|version|'
    r'unplugged|reprise|demo|radio\s+edit|club\s+mix)\b',
    re.IGNORECASE,
)

_LIVE_REQUEST_RE = re.compile(
    r'\b(live|concert|tour|performance|session|sessions|tiny\s+desk|kexp|'
    r'mahogany|colors?\s+show|radio\s*1|from\s+the\s+basement|'
    r'la\s+blogotheque|paste\s+studio|stripped|in\s+studio)\b',
    re.IGNORECASE,
)

_LIVE_RESULT_RE = re.compile(
    r'(?:[\(\[]\s*live\b|[-–]\s*live\b|\blive\s+at\b|\blive\s+from\b|'
    r'\blive\s+version\b|\bin\s+concert\b|\bin\s+session\b|'
    r'\blive\s+on\b|\brecorded\s+live\b|\bperformed\s+live\b|'
    r'\btiny\s+desk\b|\bkexp\b|\bmahogany\b|\bcolors?\s+show\b|'
    r'\bradio\s*1\b|\bfrom\s+the\s+basement\b|\bla\s+blogotheque\b|'
    r'\bpaste\s+studio\b|\bsession[s]?\b|\bstripped\b)',
    re.IGNORECASE,
)

_PLAIN_TITLE_BENIGN_RE = re.compile(
    r'\b(official|vevo|explicit|clean|stereo|mono|lyrics?|lyric\s+video|'
    r'(?:music\s+)?video|audio|visuali[sz]er|hq|hd|4k)\b',
    re.IGNORECASE,
)

_PLAIN_TITLE_VARIANT_RE = re.compile(
    r'\b(live|concert|tour|performance|session|sessions|tiny\s+desk|kexp|'
    r'mahogany|colors?\s+show|radio\s*1|from\s+the\s+basement|'
    r'la\s+blogotheque|paste\s+studio|stripped|acoustic|demo|instrumental|'
    r'remix|edit|mix|version|unplugged|reprise|bootleg|rework|flip|refix|'
    r'cover|tribute|karaoke|orchestral|piano|a\s?capp?ella|vocals?\s+only)\b',
    re.IGNORECASE,
)

_UNKNOWN_SUFFIX_RE = re.compile(r'[\(\[].*?[\)\]]|\s[-–:|]\s+.+$')

def _query_has_variation(query: str) -> bool:
    """Return True if the query explicitly asks for a non-standard version.

    When the user types "abba - mamma mia remix" they want a remix, so we
    shouldn't penalise results that don't match the studio duration. When
    they just type "abba - mamma mia" we can use MusicBrainz to filter out
    the 1:41 DJ medley nonsense.
    """
    return bool(_VARIATION_RE.search(query or ""))


# The kinds of recording people ask for by name, "everlong acoustic", and what
# each is called on a release.
_VERSION_KINDS = {
    "live": re.compile(r"\b(live|unplugged|concert)\b"),
    "acoustic": re.compile(r"\b(acoustic|unplugged)\b"),
    "remix": re.compile(r"\b(remix|remixed|rmx)\b"),
    "demo": re.compile(r"\bdemos?\b"),
    "instrumental": re.compile(r"\binstrumental\b"),
    "cover": re.compile(r"\bcovers?\b"),
}


def _version_kinds(text: str) -> set[str]:
    return {kind for kind, words in _VERSION_KINDS.items() if words.search(text.lower())}


def _query_requests_live(query: str | None) -> bool:
    """Return True when the query explicitly asks for a live/session-style version."""
    return bool(_LIVE_REQUEST_RE.search(query or ""))


def _result_has_plain_title_shape(title: str, expected_title_norm: str) -> bool:
    """Return True when the raw title looks like a plain studio-title presentation."""
    if not expected_title_norm:
        return False
    raw_norm = _normalise_search_title_text(title)
    if raw_norm != expected_title_norm:
        return False
    lower = (title or "").lower()
    return not _UNKNOWN_SUFFIX_RE.search(lower)


def _variant_penalty_from_title(title: str, expected_title_norm: str) -> int:
    """Return a penalty for extra variant-ish text on a plain-title query."""
    if not expected_title_norm:
        return 0
    lower = (title or "").lower()
    if _PLAIN_TITLE_BENIGN_RE.search(lower):
        # Official/promo fluff is handled elsewhere and shouldn't trigger the
        # "this is probably a different version" penalty by itself.
        lower = _PLAIN_TITLE_BENIGN_RE.sub(" ", lower)
    variant_hits = _PLAIN_TITLE_VARIANT_RE.findall(lower)
    penalty = 0
    if variant_hits:
        unique_hits = {re.sub(r"\s+", " ", hit.strip()) for hit in variant_hits if hit.strip()}
        penalty -= 35
        if len(unique_hits) >= 2:
            penalty -= 15
    elif _UNKNOWN_SUFFIX_RE.search(lower):
        penalty -= 18
    return penalty


def _format_score_breakdown(parts: list[str]) -> str:
    """Compact string for logs/debugging."""
    return ", ".join(parts) if parts else "base=100"


def _parse_query_artist_title(query: str) -> tuple[str | None, str | None]:
    if not query:
        return None, None
    for sep in (" - ", " – ", "  -  ", " | "):
        if sep in query:
            artist, title = query.split(sep, 1)
            return artist.strip(), title.strip()
    return None, None


def _parse_result_artist_title(text: str) -> tuple[str | None, str]:
    """Best-effort split for result titles like 'Artist - Title'."""
    artist, title = _parse_query_artist_title(text)
    if artist is None:
        return None, text
    return artist, title or ""


def parse_result_artist_title(text: str) -> tuple[str | None, str]:
    """Split a result title like 'Artist - Title'; the artist is None when it will not split."""
    return _parse_result_artist_title(text)


def lyrics_search_query(query: str, preference: str = "none") -> tuple[str, str]:
    """A rating written in the query takes precedence over the saved preference."""
    artist, title = _parse_query_artist_title(query)
    base, rating = split_lyrics_rating(title if title is not None else query)
    if rating is None:
        return query, preference
    return (f"{artist} - {base}" if artist else base), ("explicit" if rating else "clean")


def result_explicit(result: dict) -> bool | None:
    declared = result.get("explicit")
    if isinstance(declared, bool):
        return declared
    return split_lyrics_rating(result.get("title") or "")[1]


def lyrics_preference_rank(result: dict, preference: str) -> int:
    """Rank the preferred rating above unknown, then the opposite rating."""
    if preference not in ("explicit", "clean"):
        return 0
    rating = result_explicit(result)
    if rating is None:
        return 0
    return 1 if rating == (preference == "explicit") else -1


def _score_search_result_with_breakdown(
    title: str,
    channel: str,
    query: str | None = None,
    duration_seconds: float | None = None,
    view_count: int | None = None,
    album: str | None = None,
    expected_duration_secs: float | None = None,
    catalogue: bool = False,
) -> tuple[int, list[str]]:
    """Score a search result to prioritise official content over live versions

    Higher score = better match
    Lower score = worse match (live, cover, remix, etc.)
    """
    title, _ = split_lyrics_rating(title)
    if query:
        query, _ = lyrics_search_query(query)
    title_lower = title.lower()
    channel_lower = channel.lower()
    album_lower = (album or "").lower()
    score = 100  # Start with base score
    breakdown = ["base=100"]
    query_lower = (query or "").lower()
    query_wants_live = _query_requests_live(query)

    def _bump(delta: int, reason: str) -> None:
        nonlocal score
        if delta == 0:
            return
        score += delta
        breakdown.append(f"{reason}={'+' if delta > 0 else ''}{delta}")

    # Penalties for live performances.
    # Watched playlists should strongly avoid performance variants unless the
    # query explicitly asks for one. The broader regex catches common live branding
    # such as "Tiny Desk", "KEXP", "Mahogany", and "Colors Show", not just "live".
    live_title = bool(_LIVE_RESULT_RE.search(title))
    live_album = bool(_LIVE_RESULT_RE.search(album or ""))
    live_channel = bool(_LIVE_RESULT_RE.search(channel))
    if live_title or live_album or live_channel:
        if query_wants_live:
            _bump(-10, "live_requested")
        elif live_title or live_album:
            _bump(-180, "live_variant")
        else:
            _bump(-120, "live_channel")

    # Absolute disqualifiers: results containing these words are never what anyone wants,
    # regardless of query or context. Scored so low they cannot win even against silence.
    _never_re = r'\b(karaoke|nightcore|sped[- ]up|slowed|8d audio|bass boosted)\b'
    if re.search(_never_re, title_lower) or re.search(_never_re, album_lower):
        _bump(-200, "junk_variant")

    # Bootlegs, flips, and refixes are unofficial fan edits  -  never what we want unless
    # the query explicitly names them (which would be unusual but technically possible).
    _bootleg_re = r'\b(bootleg|flip|refix|rework|mashup)\b'
    if re.search(_bootleg_re, title_lower):
        if not re.search(_bootleg_re, query_lower):
            _bump(-100, "bootleg_edit")

    # Vocals-only uploads are the song with the song taken out, and they match
    # title and duration perfectly, so nothing else catches them. Retail spells
    # it "a cappella"; YouTube manages "acapella", "acappella" and "(Vocals Only)".
    _vocals_only_re = r'\b(a\s?capp?ella|vocals?\s+only|isolated\s+vocals?)\b'
    if re.search(_vocals_only_re, title_lower) or re.search(_vocals_only_re, album_lower):
        if not re.search(_vocals_only_re, query_lower):
            _bump(-100, "vocals_only")

    # Penalties for covers, remixes, instrumentals  -  check title AND album name.
    # Piano cover albums tag the track artist as the original artist, so the
    # album is often the only place the word "cover" appears.
    # Remix/edit penalties are waived when the query itself requests that version.
    _cover_re = r'\b(covers?|remix|instrumental|acoustic version|live session|piano( version| covers?)?|tribute|karaoke)\b'
    if re.search(_cover_re, title_lower) or re.search(_cover_re, album_lower):
        # Don't penalise a remix result when we're explicitly searching for a remix,
        # nor an acoustic version when that is what was asked for
        asked_for_it = _version_kinds(query_lower) & _version_kinds(f"{title_lower} {album_lower}")
        if not asked_for_it and not re.search(r'\b(remix|edit|mix)\b', query_lower):
            _bump(-40, "cover_or_variant")

    # Penalties for lyric videos (usually lower quality)
    if re.search(r'\b(lyric|lyrics)\b', title_lower):
        _bump(-20, "lyric_video")

    # Penalties for fan uploads or unofficial - no cell phone video, thanks
    if re.search(r'\b(fan|unofficial|tribute)\b', title_lower):
        _bump(-30, "unofficial_title")
    unofficial_channel = re.search(r'\b(fan|fanpage|tribute|covers?|karaoke)\b', channel_lower)
    if unofficial_channel:
        _bump(-25, "unofficial_channel")

    # Copyright-filtered uploads: audio muted, pitch-shifted, or otherwise butchered
    # to dodge Content ID. The file is useless. Nuke it from orbit.
    if re.search(r'filter(?:ed)?\s*(?:for\s*)?copyright|copyright\s*filter|pitch\s*shift|freq\s*shift', title_lower):
        _bump(-200, "copyright_dodge")

    # Bonuses for official content
    if re.search(r'\b(official|vevo)\b', title_lower):
        _bump(30, "official_title")

    # Official to do with this search, that is: "Official Sound Studio" is nobody's
    # official anything. VEVO runs the name in ("KendrickLamarVEVO"), hence no spaces.
    if not unofficial_channel and re.search(r'\bofficial\b|vevo\b', channel_lower):
        channel_run = re.sub(r'[\W_]', '', strip_accents(channel_lower))
        if any(len(word) > 2 and word in channel_run
               for word in re.findall(r'\w+', strip_accents(query_lower)) if word != "official"):
            _bump(40, "official_channel")

    # Bonus for "Topic" channels (often official audio)
    if channel_lower.endswith(" - topic"):
        _bump(35, "topic_channel")

    # Bonus for "official music video" or "official video"
    if re.search(r'official\s*(music)?\s*video', title_lower):
        _bump(25, "official_video")

    # Bonus for official audio (best signal for a music grabber)
    if re.search(r'official\s*audio', title_lower):
        _bump(35, "official_audio")

    # Bonus when channel name appears in title (often "Artist - Title")
    if channel_lower and channel_lower in title_lower:
        _bump(10, "channel_in_title")

    # Query-aware matching (helps prefer exact artist/title matches)
    if query:
        query_norm = _normalise_search_text(query)
        title_norm = _normalise_search_text(title)
        channel_norm = _normalise_search_text(channel)
        # Without brackets, since that is where a cover names who it is covering:
        # "(8-Bit Tyla Emulation)", "(made popular by Seether)".
        combined_norm = f"{title_norm} {channel_norm}".strip()
        # Nobody types the é in Beyoncé. Whole words only here, or DELÁ is also
        # found in Glenn DeLaune.
        unaccented = set(strip_accents(combined_norm).split())
        versions_offered = _version_kinds(f"{title} {album or ''}")

        stopwords = {
            "official", "music", "video", "lyrics", "lyric", "audio",
            "hd", "hq", "remaster", "remastered", "live", "full", "album",
        }
        query_tokens = [t for t in query_norm.split() if t not in stopwords]
        if query_tokens:
            # Each word of the query the result cannot account for costs it.
            # In a free-text search ("Radiohead Weird Fishes") the usual missing
            # word is the artist, and this is the only place a cover by somebody
            # else pays for that: the match confidence below needs "Artist -
            # Title". A word every result lacks (a typo, a year) costs them all
            # alike, so it reorders nothing.
            # The one word worth reading in brackets is the version they asked for.
            missing = sum(1 for t in query_tokens
                          if strip_accents(t) not in unaccented
                          and not _version_kinds(t) & versions_offered)
            if not missing:
                _bump(20, "query_full_coverage")
            else:
                _bump(-min(QUERY_MISSING_WORD_CAP, QUERY_MISSING_WORD_PENALTY * missing),
                      f"query_missing_words({missing})")

        # "Vol. 4" asked, "Vol. 6" offered: every word matches, the number is the
        # one that counts. Only when both sides number their instalment.
        if sequence_clash(query, title):
            _bump(-SEQUENCE_CLASH_PENALTY, "sequence_mismatch")

        # Confidence-based title/artist matching (replaces the old token-overlap
        # logic). Uses SequenceMatcher fuzzy similarity, version-aware penalty,
        # and a core-title fast path so "Beyoncé"/"Beyonce", "Don't"/"Dont", and
        # "Stay"/"Stay (Remix)" are all handled in one place rather than as a
        # stack of post-hoc regex compensations.
        expected_artist, expected_title = _parse_query_artist_title(query)
        if expected_title or expected_artist:
            match_conf, _match_breakdown = compute_match_confidence(
                expected_artist=expected_artist,
                expected_title=expected_title or query,
                candidate_title=title,
                candidate_artist=channel,
                candidate_duration_s=duration_seconds,
                expected_duration_s=expected_duration_secs,
                query=query,
                catalogue=catalogue,
            )
            # Map [0,1] confidence to a bump. The poor/mismatch tiers are
            # deliberately huge because they need to exceed the maximum
            # plausible quality bonus from any source. Monochrome HI_RES
            # tops at +210, so a wrong-song penalty needs to dominate that
            # plus the +35 official_audio and other regex bumps the same
            # candidate might be racking up. A wrong-song match must NEVER
            # beat a right-song match, regardless of how lossless and hi-res
            # the wrong song is.
            if match_conf >= 0.95:
                _bump(50, f"match_perfect={match_conf:.2f}")
            elif match_conf >= 0.85:
                _bump(40, f"match_strong={match_conf:.2f}")
            elif match_conf >= 0.70:
                _bump(25, f"match_good={match_conf:.2f}")
            elif match_conf >= 0.55:
                _bump(5, f"match_ok={match_conf:.2f}")
            elif match_conf >= 0.40:
                _bump(-60, f"match_weak={match_conf:.2f}")
            elif match_conf >= 0.25:
                _bump(-280, f"match_poor={match_conf:.2f}")
            else:
                _bump(-400, f"match_mismatch={match_conf:.2f}")

        # Free text only, as the confidence above has the last word on versions when
        # it can tell the title from the artist. The version they named beats the
        # plain song, and the plain song beats some other version. A version they
        # did not name costs a little regardless: "live forever" is not a demo.
        elif asked := _version_kinds(query):
            if asked <= versions_offered:
                _bump(30, "version_requested")
                if versions_offered - asked:
                    _bump(-20, "extra_version")
            else:
                _bump(-20, "version_missing")
                if versions_offered - asked:
                    _bump(-40, "other_version")

        # Verbatim "Artist Title" appearance is a strong concrete signal on top
        # of the fuzzy confidence; keep it as an additive bonus.
        expected_artist_norm = _normalise_search_text(expected_artist or "")
        expected_title_norm = _normalise_search_title_text(expected_title or "")
        if expected_artist_norm and expected_title_norm:
            if f"{expected_artist_norm} {expected_title_norm}" in title_norm:
                _bump(20, "artist_title_phrase")


    # Penalty for reaction videos, compilations
    if re.search(r'\b(reaction|react|compilation|vs)\b', title_lower):
        _bump(-60, "reaction_or_compilation")

    # Penalty for compilation/anthology albums  -  checked on both title and album field.
    # A compilation is still the right song, just not the preferred release context,
    # so the penalty is moderate rather than disqualifying.
    _compilation_album_re = r'\b(anthology|greatest hits|best of|collection|essential|platinum|gold series)\b'
    if re.search(_compilation_album_re, album_lower):
        _bump(-25, "compilation_album")

    # Penalty for extended versions (often DJ mixes)
    if re.search(r'\b(extended|extended mix|extended version)\b', title_lower):
        _bump(-15, "extended_version")

    # Penalties for non-song results or modified audio
    if re.search(r'\b(full album|album|mix|playlist|soundtrack)\b', title_lower):
        _bump(-40, "non_song_result")
    if re.search(r'\b(reverb)\b', title_lower):
        _bump(-45, "reverb")

    # Duration scoring  -  typical songs are 2-6 minutes
    if duration_seconds is not None and duration_seconds > 0:
        if duration_seconds < MIN_SONG_DURATION_SECS:
            _bump(-80, "duration_too_short")   # Previews, intros, clips
        elif duration_seconds < 60:
            _bump(-40, "duration_short")
        elif duration_seconds < 90:
            _bump(-15, "duration_brief")
        elif duration_seconds <= 420:
            _bump(10, "duration_sweet_spot")
        elif duration_seconds <= 720:
            pass          # 7-12 min  -  could be legit long track
        elif duration_seconds <= 1200:
            _bump(-20, "duration_long")
        else:
            _bump(-40, "duration_very_long")

    # View count  -  modest tiebreaker, log-scale to avoid domination
    if view_count is not None and view_count >= 0:
        if view_count < 1_000:
            _bump(-10, "low_views")
        elif view_count >= 100_000:
            _bump(5, "good_views")
            if view_count >= 10_000_000:
                _bump(5, "huge_views")

    # MusicBrainz expected duration scoring  -  the canonical yardstick.
    # If we know how long the studio version should be, results that match
    # get a bonus and results that are wildly off get penalised. This is what
    # stops a 1:41 DJ medley from outranking the actual 3:31 studio track.
    if expected_duration_secs and expected_duration_secs > 0 and duration_seconds and duration_seconds > 0:
        delta_ratio = abs(duration_seconds - expected_duration_secs) / expected_duration_secs
        if delta_ratio <= 0.05:
            _bump(40, "mb_duration_exact")
        elif delta_ratio <= 0.12:
            _bump(20, "mb_duration_close")
        elif delta_ratio <= 0.25:
            pass          # Neutral  -  might be a legit alternate version
        elif delta_ratio <= 0.50:
            _bump(-30, "mb_duration_off")
        else:
            _bump(-60, "mb_duration_way_off")

    return score, breakdown


def score_search_result(
    title: str,
    channel: str,
    query: str | None = None,
    duration_seconds: float | None = None,
    view_count: int | None = None,
    album: str | None = None,
    expected_duration_secs: float | None = None,
) -> int:
    score, _ = _score_search_result_with_breakdown(
        title,
        channel,
        query,
        duration_seconds,
        view_count,
        album,
        expected_duration_secs,
    )
    return score


def score_search_result_with_breakdown(
    title: str,
    channel: str,
    query: str | None = None,
    duration_seconds: float | None = None,
    view_count: int | None = None,
    album: str | None = None,
    expected_duration_secs: float | None = None,
    catalogue: bool = False,
) -> tuple[int, list[str]]:
    return _score_search_result_with_breakdown(
        title,
        channel,
        query,
        duration_seconds,
        view_count,
        album,
        expected_duration_secs,
        catalogue,
    )


def format_score_breakdown(parts: list[str]) -> str:
    return _format_score_breakdown(parts)
