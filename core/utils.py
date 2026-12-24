"""
MusicGrabber - Common Utilities

Filename sanitisation, title cleaning, track hashing, duplicate detection.
"""

import hashlib
import os
import re
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Collection
from pathlib import Path
from typing import NamedTuple, Optional
from urllib.parse import parse_qs, unquote, urlparse

import shutil

from core.constants import (
    AUDIO_EXTENSIONS, MAX_FILENAME_LENGTH, MUSIC_DIR,
    MAX_FILENAME_BYTES, FILENAME_STEM_RESERVE_BYTES,
    EXCLUDED_SCAN_DIR_NAMES, EXCLUDED_SCAN_DIR_PREFIXES, EXCLUDED_SCAN_DIR_ROOT_ONLY,
)
from core.settings import get_singles_dir, get_albums_dir, get_download_dir, get_playlists_dir, get_trash_dir, get_setting
from toolkit.matching import (
    _CANONICAL_MIX_RE, _CREDIT_SEPARATOR_RE, _HEAVY_VERSION_KEYWORDS, _NAMED_MIX_RE, core_string,
    _SEQUENCE_RE, sequence_numbers, strip_accents, words_only,
)


def truncate_to_bytes(name: str, max_bytes: int) -> str:
    """Truncate `name` so its UTF-8 encoding is at most `max_bytes` bytes.

    Filesystem name limits (NAME_MAX) count bytes, not characters, so a long
    title full of accented or CJK glyphs can overflow even when it looks short.
    We cut on a character boundary so we never emit half a multi-byte glyph.
    """
    encoded = name.encode("utf-8")
    if len(encoded) <= max_bytes:
        return name
    # errors="ignore" discards any partial trailing character left by the slice.
    return encoded[:max_bytes].decode("utf-8", "ignore").rstrip()


def cap_filename_stem(stem: str) -> str:
    """Cap a combined filename stem to fit the filesystem's per-component limit.

    sanitize_filename caps each part (artist, title) at MAX_FILENAME_LENGTH
    characters, but 'Artist - Title' can still combine to well over the 255-byte
    NAME_MAX limit and crash a download with [Errno 36] File name too long, which
    also stalls the rest of a playlist. We keep a little headroom below NAME_MAX
    for the extension, yt-dlp's temp suffixes (.fNNN/.part/.temp) and dedup
    numbering. Apply this to the final stem, not to individual parts.
    """
    return truncate_to_bytes(stem, MAX_FILENAME_BYTES - FILENAME_STEM_RESERVE_BYTES)


# Artist/track titles arrive with all sorts of "smart" hyphen and dash lookalikes
# (MusicBrainz, YouTube uploaders and co all have their favourites). They're
# valid UTF-8 and look fine in a terminal, but plenty of SFTP clients, older
# SMB shares and non-UTF-8-locale tools mangle them into a "?" on disk, which
# is a right pain when it's sitting in the middle of your folder name. Fold
# them down to a plain ASCII hyphen so the filename actually travels.
_UNICODE_DASH_TRANSLATION = str.maketrans({
    "‐": "-",  # hyphen
    "‑": "-",  # non-breaking hyphen
    "‒": "-",  # figure dash
    "–": "-",  # en dash
    "—": "-",  # em dash
    "―": "-",  # horizontal bar
    "−": "-",  # minus sign
})


_CONTROL_CHARS_RE = re.compile(r'[\x00-\x1f\x7f-\x9f]')


def sanitize_filename(name: str) -> str:
    """Remove/replace characters that are problematic in filenames.

    Returns an empty string for a name that is nothing but dots and whitespace,
    so `.` and `..` can never reach a path join and walk out of the library.
    Callers build paths with `base / sanitize_filename(x)`, which with an empty
    component simply stays in `base`. Leading and trailing dots are left alone
    on purpose: `R.E.M.` is a real folder, and so is `...And You Will Know Us`.
    """
    name = name.translate(_UNICODE_DASH_TRANSLATION)
    name = re.sub(r'[<>:"/\\|?*]', '', name)
    name = re.sub(r'\s+', ' ', name)
    name = _CONTROL_CHARS_RE.sub('', name).strip()
    name = name[:MAX_FILENAME_LENGTH]
    # NAME_MAX is a byte budget; a MAX_FILENAME_LENGTH-char multi-byte name can
    # still overflow it, so trim directory/standalone components to bytes too.
    name = truncate_to_bytes(name, MAX_FILENAME_BYTES)
    if not name.strip(' .'):
        return ""
    return name


def _fallback_name_from_url(value: str) -> str:
    """Return a short label from a playlist/import URL for filesystem fallback."""
    try:
        parsed = urlparse(value)
    except Exception:
        return value
    if not parsed.scheme or not parsed.netloc:
        return value

    query = parse_qs(parsed.query)
    for key in ("list", "id"):
        if query.get(key):
            return unquote(query[key][0])

    path_parts = [unquote(p) for p in parsed.path.split("/") if p]
    if path_parts:
        return path_parts[-1]
    return parsed.netloc.removeprefix("www.")


def sanitize_playlist_name(name: str | None, fallback: str | None = None) -> str:
    """Return a non-empty filesystem-safe playlist/M3U stem.

    `fallback` can be an import URL, playlist ID, or other stable label. It is
    only used when the user/upstream name sanitizes to empty.
    """
    safe = sanitize_filename(name or "")
    if safe:
        return safe

    fallback_label = _fallback_name_from_url(fallback or "")
    safe = sanitize_filename(fallback_label)
    return safe or "Playlist"


def is_valid_youtube_id(video_id: str) -> bool:
    """Basic validation for YouTube video/playlist IDs."""
    return bool(re.match(r'^[A-Za-z0-9_-]+$', video_id or ""))


def clean_title(title: str) -> str:
    """Clean up YouTube title by removing common suffixes and annotations"""
    # Remove common bracketed annotations (lyrics, remaster, official, etc.)
    title = re.sub(
        r'\s*[\(\[][^\)\]]*(?:official|lyrics?|lyric|audio|h[dq]|remaster|music\s*video)[^\)\]]*[\)\]]',
        lambda match: match.group() if _VERSION_BRACKET_RE.search(match.group()) else '',
        title,
        flags=re.IGNORECASE
    )
    # Remove standalone "Official (Music) Video" text
    title = re.sub(r'\s*official\s*(music\s*)?video', '', title, flags=re.IGNORECASE)

    # Remove trailing dash-separated suffixes: "- Official Audio", "- Official Music Video", etc.
    title = re.sub(
        r'\s+[-–—]\s+(?:official\s+)?(?:music\s+)?(?:audio|video|lyric\s+video)\s*$',
        '',
        title,
        flags=re.IGNORECASE
    )

    # Remove trailing pipe-separated promo/session suffixes.
    # Example: "A Couple Minutes | A COLORS SHOW" -> "A Couple Minutes"
    title = re.sub(
        r'\s*\|\s*(?:a\s+colors?\s+show|colors?\s+show|'
        r'(?:official\s+)?(?:music\s+)?(?:audio|video)|'
        r'lyric(?:\s+video|s)?|visuali[sz]er|session)\s*$',
        '',
        title,
        flags=re.IGNORECASE,
    )

    # Strip any trailing dangling separators left after cleanup (e.g. "Title -")
    title = re.sub(r'\s+[-–—]\s*$', '', title)

    return title.strip()


# The matcher's own idea of "a different recording", so the dupe check and the
# matcher cannot drift apart on what counts as the same song.
_VERSION_BRACKET_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(kw) for kw in _HEAVY_VERSION_KEYWORDS) + r")\b",
    re.IGNORECASE,
)


def _keep_version_bracket(match: re.Match) -> str:
    bracket = match.group(0)
    if _VERSION_BRACKET_RE.search(bracket):
        return bracket
    if sequence_numbers(bracket):
        return bracket
    if _NAMED_MIX_RE.search(bracket) and not _CANONICAL_MIX_RE.search(bracket):
        return bracket
    return ""


# "- 2004 Remaster", "- Remastered 2011", "- Radio Edit": the same recording, said with a dash.
_PLAIN_SUFFIX_RE = re.compile(
    r"\s+[-\u2013\u2014]\s+(?:(?:\d{4}\s+)?(?:digital(?:ly)?\s+)?remaster(?:ed)?(?:\s+\d{4})?(?:\s+version)?"
    r"|(?:radio|single|album|original)\s+(?:edit|version|mix))\s*$",
    re.IGNORECASE,
)


def _normalise_duplicate_stem(stem: str) -> str:
    """Normalise a filename stem for duplicate comparisons.

    A bracket that names a different recording is part of its identity, so
    ``Thriller (Instrumental)``, ``(Live at Wembley)`` or ``(Devonshire Mix)``
    stays put; treating the instrumental as ``Thriller`` let it block the
    actual song. So does a numbered instalment, ``(Vol. 6)`` or ``(Part 2)``:
    volume 10 of a mix series is not volume 6. Every other bracket is
    presentation and goes, so
    ``(feat. Someone)``, ``[Explicit]``, ``(Single Version)`` and
    ``(Original Mix)`` still match the plain title and do not earn you a
    second copy of something you already own. The same goes for "Song - 2004
    Remaster", which is how Spotify writes it. Accents are folded last, so
    "Beyoncé" and "Beyonce" are one artist.
    """
    s = _PLAIN_SUFFIX_RE.sub("", clean_title(stem or ""))
    s = s.replace("’", "'").replace("‘", "'").replace("`", "'")
    s = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", _keep_version_bracket, s)
    return strip_accents(words_only(s.lower()))


_ANY_BRACKET_RE = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]")
_SPACED_DASH_SUFFIX_RE = re.compile(r"\s+[-\u2013\u2014]\s+.*$")


def bare_title_key(title: str) -> str:
    """A title with every bracket and spaced-dash suffix gone, for near-misses.

    Looser than ``_normalise_duplicate_stem`` on purpose: ``Song (Live)``,
    ``Song - 2011 Remaster`` and ``Song (Radio Edit)`` all come out as ``song``.
    That is far too loose to call two files the same recording, so it only ever
    decides what to ask a human about (an Unsure job, GitLab #109), never what
    to skip. Empty when nothing is left, which callers take as "no idea".
    """
    s = (title or "").replace("’", "'").replace("‘", "'").replace("`", "'")
    s = _SPACED_DASH_SUFFIX_RE.sub("", _ANY_BRACKET_RE.sub("", s)).strip()
    return words_only(s.lower()) if s else ""


_PLAIN_EDIT_RE = re.compile(r"\b(?:radio|single|album|original)\s+(?:edit|version|mix)\b|^\W*edit\W*$", re.IGNORECASE)
_UNBRACKETED_GUEST_RE = re.compile(r"\s(?:feat|ft|featuring)\b\.?\s(?:(?!\s[-\u2013\u2014]\s|\s*[(\[]).)*", re.IGNORECASE)


def _version_words(title: str) -> tuple[set[str], frozenset]:
    """What a title's brackets and dash suffixes say about the recording: the words
    ("live", "todd terry remix") and any part or volume number. An edit for radio
    or a single is still the same recording, so it says nothing."""
    unbracketed = _ANY_BRACKET_RE.sub("", title)
    extras = _ANY_BRACKET_RE.findall(title) + re.split(r"\s+[-\u2013\u2014]\s+", unbracketed)[1:]
    words: set[str] = set()
    for extra in extras:
        extra = _PLAIN_EDIT_RE.sub("", extra)
        if _VERSION_BRACKET_RE.search(extra) or _NAMED_MIX_RE.search(extra):
            words |= set(words_only(extra.casefold()).split())
    return words, sequence_numbers(" ".join(extras))


# What a bracket may say without meaning another recording: guests, a remaster or a
# new mixdown, the album or single cut, a lyrics rating, a bonus track, the film it is
# from. Listed rather than the words that do, because the list of those never ends.
_HARMLESS_EXTRA_RE = re.compile(
    r"\b(?:(?:feat|ft|featuring|from|aka)\b.*$"
    r"|(?:\d{4}\s+)?(?:digital(?:ly)?\s+)?remaster(?:ed)?(?:\s+\d{4})?(?:\s+(?:version|edition))?"
    r"|(?:\d{4}|mono|stereo|digital)\s+(?:(?:mono|stereo)\s+)?(?:re)?mix"
    r"|(?:radio|single|album|original|main|lp|full[ -]length)\s+(?:edit|version|mix)"
    r"|(?:mono|stereo|explicit|clean|uncensored|censored|deluxe|bonus|hidden)(?:\s+(?:version|edition|track))?)(?!\w)",
    re.IGNORECASE,
)
_VERSION_SHAPE_RE = re.compile(
    r"\b(?:mix|remix(?:es)?|edit|dub|version|takes?|sessions?|multitrack|outtakes?|reprise|commentary)(?:\s+by\b.*|\W*)$", re.IGNORECASE)
# Words that say a bracket is a version without saying which.
_LOOSE_VERSIONS = frozenset({"live", "acoustic", "unplugged", "demo", "instrumental"})
_VERSION_FILLER = frozenset("version take takes recording track mix edit the a at in of s".split())


def _title_extras(title: str) -> list[str]:
    """A title's brackets and dash suffixes, without those that are harmless as a
    whole: "(Radio Edit)" goes, "(Jason Nevins Radio Edit)" stays."""
    title = _UNBRACKETED_GUEST_RE.sub("", title or "")
    extras = _ANY_BRACKET_RE.findall(title) + re.split(r"\s+[-\u2013\u2014]\s+", _ANY_BRACKET_RE.sub("", title))[1:]
    return [extra for extra in extras if re.search(r"\w", _HARMLESS_EXTRA_RE.sub("", extra))
            and not re.fullmatch(r"\W*edit\W*", extra, re.IGNORECASE)]


def _telling_words(extras: list[str]) -> set[str]:
    return {word for extra in extras
            for word in re.findall(r"[^\W_]+", _SEQUENCE_RE.sub("", extra).casefold())} - _VERSION_FILLER


def version_named(title: str) -> set[str]:
    """The words of the version a title says it is: {"acoustic", "session"} for "Song
    (Acoustic Session)". Empty for the plain song, whatever subtitle it carries."""
    return _telling_words([extra for extra in _title_extras(title)
                           if _VERSION_BRACKET_RE.search(extra) or _VERSION_SHAPE_RE.search(extra)])


def names_another_version(title: str, other: str) -> bool:
    """Whether title's brackets or dash suffix say something that other does not, and
    that is not known to be harmless. Strict: for pairing two track lists, where a
    pair refused costs one search and a wrong one files the wrong song."""
    extras, others = _title_extras(title), _title_extras(other)
    if sequence_numbers(" ".join(extras)) - sequence_numbers(other):
        return True
    words, known = _telling_words(extras), _telling_words(others)
    # "(Live)" may leave out where; "(Remix)" may not leave out whose.
    fewer, more = sorted((words, known), key=len)
    return bool(words) and words != known and not (fewer and fewer <= more and fewer <= _LOOSE_VERSIONS)


def file_title_answers(wanted: str, filed: str) -> bool:
    """Whether a file with this title can stand for the track asked for.

    A file that says it is live, or a remix, is not the plain song. The other way
    about it gets the benefit of the doubt: plenty of files lose their "(Acoustic)"
    to a tidy MusicBrainz title, and refusing those would fetch them for ever.
    It may add where or when it was live, but not a second kind of version:
    "(Live Acoustic)" is not the "(Acoustic)" one.
    """
    wanted, filed = (_UNBRACKETED_GUEST_RE.sub("", title or "") for title in (wanted, filed))
    if core_string(wanted) and core_string(wanted) == core_string(filed):
        return True
    bare = core_string(bare_title_key(wanted))
    if not bare or bare != core_string(bare_title_key(filed)):
        return False
    (asked, asked_part), (got, got_part) = _version_words(wanted), _version_words(filed)
    if asked_part != got_part or (asked and _VERSION_BRACKET_RE.search(" ".join(got - asked))):
        return False
    return not got or bool(asked) and (got <= asked or asked <= got)


_FEATURED_ARTIST_SUFFIX_RE = re.compile(
    r"\s*(?:[\(\[]\s*)?\b(?:feat(?:uring)?|ft)\.?\s+.*$",
    re.IGNORECASE,
)
_ARTIST_CREDIT_NOISE = frozenset({
    "feat", "featuring", "ft", "with", "vs", "x", "and", "the",
})


def artist_credit_lookup_variants(artist: str) -> list[str]:
    """Return useful lookup forms for a service-supplied artist credit.

    Playlist services commonly join their artist array as ``Primary, Guest``,
    while the file, Navidrome, and Lidarr retain only ``Primary``. Keep the full
    credit first, then add an explicit feat.-free or comma-primary fallback.
    Exact/full-credit paths therefore still win for genuine comma-bearing band
    names; the shorter form is only tried when the literal lookup failed.
    """
    original = re.sub(r"\s+", " ", (artist or "").strip())
    if not original:
        return []

    variants = [original]
    without_feature = _FEATURED_ARTIST_SUFFIX_RE.sub("", original).strip(" ,;-")
    if without_feature and without_feature.casefold() != original.casefold():
        variants.append(without_feature)

    # Spotify-style multi-artist credits are stored as comma-separated text.
    # This is deliberately a fallback after the complete name because commas
    # are also legal inside a real artist name.
    primary = without_feature.split(",", 1)[0].strip()
    if primary and all(primary.casefold() != value.casefold() for value in variants):
        variants.append(primary)
    return variants


def lead_artist(artist: str) -> str:
    """The lead of a credit when all we have is its text: "Calvin Harris feat.
    Ellie Goulding" is Calvin Harris.

    Only a feat. guest is dropped. A comma or an "&" can sit inside one act's
    name (Tyler, The Creator; Simon & Garfunkel), so splitting those is left to
    MusicBrainz, which lists a credit's artists one by one.
    """
    original = re.sub(r"\s+", " ", (artist or "").strip())
    return _FEATURED_ARTIST_SUFFIX_RE.sub("", original).strip(" ,;-") or original


def _artist_credit_tokens(artist: str) -> set[str]:
    text = (artist or "").casefold()
    text = text.replace("’", "'").replace("‘", "'").replace("`", "'")
    text = re.sub(r"[^\w]+", " ", text, flags=re.UNICODE)
    tokens = {token for token in text.split() if token not in _ARTIST_CREDIT_NOISE}
    return tokens or set(text.split())


def _artist_credit_identity(artist: str) -> str:
    text = (artist or "").strip().casefold()
    text = text.replace("’", "'").replace("‘", "'").replace("`", "'")
    return re.sub(r"\s+", " ", text)


def artist_credit_match_score(expected: str, candidate: str) -> float:
    """Score compatible artist credits, including omitted featured artists."""
    expected_identity = _artist_credit_identity(expected)
    candidate_identity = _artist_credit_identity(candidate)
    if not expected_identity or not candidate_identity:
        return 0.0
    if expected_identity == candidate_identity:
        return 2.0

    expected_variants = {
        _artist_credit_identity(value)
        for value in artist_credit_lookup_variants(expected)
    }
    candidate_variants = {
        _artist_credit_identity(value)
        for value in artist_credit_lookup_variants(candidate)
    }
    if expected_variants & candidate_variants:
        return 1.5

    expected_tokens = _artist_credit_tokens(expected)
    candidate_tokens = _artist_credit_tokens(candidate)
    if not expected_tokens or not candidate_tokens:
        return 0.0
    if expected_tokens == candidate_tokens:
        return 1.0
    if (
        expected_tokens.issubset(candidate_tokens)
        or candidate_tokens.issubset(expected_tokens)
    ):
        intersection = len(expected_tokens & candidate_tokens)
        return intersection / max(len(expected_tokens), len(candidate_tokens))
    return 0.0


def artist_credits_match(expected: str, candidate: str) -> bool:
    """True when two credits differ only by collaborator presentation."""
    return artist_credit_match_score(expected, candidate) > 0


def normalise_track_for_hash(artist: str, title: str) -> str:
    """Normalise artist/title for consistent hashing across playlist checks.

    Examples:
    "Daft Punk feat. Pharrell Williams | Get Lucky (Radio Edit)"
        -> "daft punk | get lucky"
    "SZA - Kill Bill [Official Lyric Video]"
        -> "sza | kill bill"
    """
    text = f"{artist}|{title}".lower()
    # Remove feat./ft./featuring and everything after
    text = re.sub(r'\s*(feat\.?|ft\.?|featuring)\s+.*?\|', '|', text)
    text = re.sub(r'\s*(feat\.?|ft\.?|featuring)\s+.*$', '', text)
    # Remove common suffixes in parens/brackets
    text = re.sub(r'\s*[\(\[].*?[\)\]]', '', text)
    # Remove punctuation except pipe separator
    text = re.sub(r'[^\w\s|]', '', text)
    # Collapse whitespace
    text = re.sub(r'\s+', ' ', text).strip()
    return text


def hash_track(artist: str, title: str) -> str:
    """Generate hash for track identification in watched playlists"""
    normalised = normalise_track_for_hash(artist, title)
    return hashlib.sha256(normalised.encode()).hexdigest()[:16]


def _channel_artist(channel: str) -> str:
    """The artist a channel name stands for, without its VEVO or label trimmings."""
    # Remove common channel suffixes like "VEVO", "Official", "- Topic"
    artist = re.sub(r'\s*[-–—]\s*Topic$', '', channel, flags=re.IGNORECASE)
    artist = re.sub(r'\s*(VEVO|Official|Music)$', '', artist, flags=re.IGNORECASE)
    # Strip common label/distributor prefixes used in channel names:
    # "Premiere Eczko" → "Eczko", "Monstercat Silk" → "Silk", etc.
    return re.sub(r'^(?:Premiere|Monstercat|NCS|UKF|Proximity|Majestic|Trap Nation|Bass Nation)\s+', '', artist, flags=re.IGNORECASE)


def _names_uploader(part: str, channel: str) -> bool:
    """True when this half of a title is the uploader's own name.

    The channel may carry more after a name of two words or more ("Two Friends
    Mixes 2"). A single word has to be the whole channel, or "Joji - Lofi" on
    the Lofi Girl channel would come out as a song called Joji.
    """
    wanted = words_only(part.casefold()).strip()
    uploader = words_only(_channel_artist(channel).casefold()).strip()
    if not wanted:
        return False
    return uploader == wanted or (" " in wanted and uploader.startswith(wanted + " "))


def extract_artist_title(full_title: str, channel: str) -> tuple[str, str]:
    """Try to extract artist and title from YouTube video title"""
    # Guard against None  -  some YouTube videos have no channel/uploader in their metadata
    full_title = full_title or "Unknown Title"
    channel = channel or "Unknown Artist"

    # Some uploaders prefix titles with a label or channel tag: "[UKF release] Artist - Title"
    # or "(Monstercat) Artist - Title". Strip the prefix and try the clean remainder first,
    # but only when what's left starts with a real word (no leading punctuation), so we don't
    # accidentally eat bracketed artist names like "[IVY], A Little Sound - Can't Love Me".
    _prefix_stripped = re.sub(r'^\s*[\(\[][^\)\]]+[\)\]]\s*', '', full_title)
    titles_to_try = [full_title]
    if _prefix_stripped and _prefix_stripped != full_title and re.match(r'^[A-Za-z0-9]', _prefix_stripped):
        titles_to_try = [_prefix_stripped, full_title]

    # Common patterns: "Artist -- Title", "Artist - Title", "Artist  -  Title", "Artist | Title"
    # Require spaces around hyphens to avoid splitting compound words like "T-4"
    patterns = [
        r'^(.+?)\s+--\s+(.+)$',
        r'^(.+?)\s+[-–—]\s+(.+)$',
        r'^(.+?)\s*\|\s*(.+)$',
    ]

    for try_title in titles_to_try:
        for pattern in patterns:
            match = re.match(pattern, try_title)
            if match:
                artist, title = match.groups()
                cleaned_title = clean_title(title)
                # "Big Bootie Mix, Volume 26 - Two Friends" uploaded by Two
                # Friends is "Title - Artist". Read the usual way round, every
                # volume became a song called "Two Friends", and the first one
                # downloaded was "already in your library" for all the rest.
                if _names_uploader(title, channel) and not _names_uploader(artist, channel):
                    swapped_title = clean_title(artist)
                    if swapped_title:
                        return title.strip(), swapped_title
                # If suffix stripping nukes the whole title (e.g. "... - Official Video"),
                # treat this split as invalid and try other patterns/fallback.
                if cleaned_title:
                    return artist.strip(), cleaned_title

    # Fallback: use channel as artist, full title as title
    artist = _channel_artist(channel)
    fallback_title = clean_title(full_title)
    if not fallback_title:
        fallback_title = full_title.strip() or "Unknown Title"
    return artist.strip() or "Unknown Artist", fallback_title


def is_excluded_scan_dir(name: str, *, top_level: bool = True) -> bool:
    """True if a directory of this name should never be walked by a library scan.

    Deleted files do not always leave the building. Synology, QNAP and Windows
    SMB shares all park them in a hidden bin *inside* the share, so a naive
    recursive walk happily counts last month's deletions as part of the library
    and, worse, offers to upgrade them.

    Matches on the bare directory name, case-insensitively. The NAS bins sit at
    the top of the share and nowhere else, so the plain names (`Recycler`,
    `lost+found`, `#recycle` and friends) only count when `top_level` is true;
    otherwise ZZ Top's *Recycler* would vanish from `Albums/ZZ Top/`. Dot-names,
    the staging folder and Synology's `@eaDir` (which turns up in every folder)
    match at any depth. A caller with no idea of depth gets the cautious answer.
    """
    if not name:
        return False
    lowered = name.strip().lower()
    if lowered in EXCLUDED_SCAN_DIR_NAMES:
        return top_level or lowered not in EXCLUDED_SCAN_DIR_ROOT_ONLY
    return lowered.startswith(EXCLUDED_SCAN_DIR_PREFIXES)


def path_has_excluded_scan_dir(path: Path, root: Path | None = None) -> bool:
    """True if any directory component of `path` is an excluded scan folder.

    When `root` is given, only the part below it is inspected, so a library
    that legitimately lives under, say, /volume1/#recycle-archive/Music is not
    excluded on the strength of its parents. Nobody should do that. Somebody
    will.

    Depth matters (see `is_excluded_scan_dir`). Below a root, or for a relative
    path (which the library index passes, already root-relative), the first
    component is the top level. An absolute path with no root gives no clue where
    the top is, so every component is judged as if it were.
    """
    top_known = root is not None or not path.is_absolute()
    try:
        relative = path.relative_to(root) if root else path
    except ValueError:
        relative = path
        top_known = not path.is_absolute()
    return any(
        is_excluded_scan_dir(part, top_level=(i == 0 or not top_known))
        for i, part in enumerate(relative.parts)
    )


class LibraryFile(NamedTuple):
    """One audio file, with the metadata the directory read already gave us.

    Yielded by `iter_library_audio_files`. `stat` is a plain `os.stat_result`,
    so `st_size`, `st_mtime`, `st_mtime_ns`, `st_dev` and `st_ino` are all there
    for the taking without going back to the disk for them.
    """

    path: Path
    stat: os.stat_result


def iter_library_audio_files(root: Path, extensions=None, *, strict=False, skip_dirs=()):
    """Walk `root` yielding audio files, skipping trash bins and symlinks.

    The single walker every full-library scan should use. Yields `LibraryFile`
    tuples: the path, plus the `os.stat_result` the directory read had to fetch
    anyway. Callers that need size, mtime or inode take them from there instead
    of paying for a second `stat()` of their own, which over a network mount is
    a round trip nobody enjoys.

    Built on `os.scandir` rather than `os.walk` for exactly that reason. On
    Linux the directory entry already carries the file type, so the symlink and
    directory tests below cost nothing at all.

    Symlinks are not followed: a symlinked directory is never descended into and
    a symlinked file is never yielded. Nothing this walker hands back can
    therefore have left `root` by way of a symlink, so a helpful shortcut to
    /mnt/everything cannot quietly turn a library scan into a whole-NAS scan.

    `skip_dirs` names folders inside `root` that are not walked either, for a
    caller with its own no-go areas beyond the bins every scan already skips.
    Paths are compared as built from `root`, so pass them in the same form.

    The one thing it does besides look: a placement scratch file a crash left
    behind (see `_is_stale_scratch`) is deleted on the way past, and its folder
    pruned if that empties it. The daily index pass walks everything, so no
    leftover outlives it by more than a day, at no extra IO.
    """
    if not root:
        return
    exts = tuple(ext.lower() for ext in (extensions or AUDIO_EXTENSIONS))
    root = Path(root)
    skip_dirs = {Path(d) for d in skip_dirs}
    try:
        if not root.exists():
            if strict:
                raise FileNotFoundError(f"Library directory is unavailable: {root}")
            return
    except OSError:
        if strict:
            raise
        return

    # Breadth first, in the order directories are discovered, which is as
    # deterministic as the old os.walk ever was and rather less recursive.
    queue = deque([root])
    while queue:
        current = queue.popleft()
        stale_scratch = []
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            child = Path(entry.path)
                            if not is_excluded_scan_dir(entry.name, top_level=(current == root)) \
                                    and child not in skip_dirs:
                                queue.append(child)
                            continue
                        if entry.name.startswith(".mg-") and _is_stale_scratch(Path(entry.path)):
                            stale_scratch.append(Path(entry.path))
                            continue
                        if os.path.splitext(entry.name)[1].lower() not in exts:
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        # One unreadable entry is not a reason to abandon the
                        # library; the directory-level failure above still is.
                        continue
                    yield LibraryFile(Path(entry.path), st)
        except FileNotFoundError as exc:
            # A folder its parent listed a moment ago and that is now gone was
            # deleted or moved mid-walk (a download tidied away, an organiser
            # at work): an empty folder, not a failed scan. If the parent has
            # gone as well, that is the library leaving, which strict callers
            # still need to hear about.
            if strict and (current == root or not current.parent.is_dir()):
                raise exc
            continue
        except OSError as exc:
            if strict:
                raise exc
            continue
        # Swept once the folder has been read, not while scandir still has it open.
        for scratch in stale_scratch:
            try:
                scratch.unlink()
                print(f"Library walk: removed crash leftover {scratch}")
            except OSError:
                pass
        if stale_scratch:
            prune_empty_parents(current, root)


def _find_audio_match_in_dir(
    directory: Path, stems: list[str], accepts: Callable[[Path], bool] | None = None,
) -> Optional[Path]:
    """List the directory once, then match by exact, case-insensitive, or normalised stem."""
    by_ext: dict[str, list[os.DirEntry]] = {ext: [] for ext in AUDIO_EXTENSIONS}
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                _, dot, suffix = entry.name.rpartition(".")
                ext = dot + suffix
                if ext in by_ext:
                    by_ext[ext].append(entry)
    except OSError:
        return None

    def is_file(entry: os.DirEntry) -> bool:
        try:
            return entry.is_file() and (accepts is None or accepts(directory / entry.name))
        except OSError:
            return False

    audio_entries = {entry.name: entry for entries in by_ext.values() for entry in entries}
    for stem in stems:
        for ext in AUDIO_EXTENSIONS:
            entry = audio_entries.get(f"{stem}{ext}")
            if entry is not None and is_file(entry):
                return directory / entry.name

    stem_lowers = {s.lower() for s in stems if s}
    if stem_lowers:
        for ext, entries in by_ext.items():
            for entry in entries:
                stem = entry.name[:-len(ext)] or entry.name
                if stem.lower() in stem_lowers and is_file(entry):
                    return directory / entry.name

    norm_targets = {_normalise_duplicate_stem(s) for s in stems if s}
    if norm_targets:
        for ext, entries in by_ext.items():
            for entry in entries:
                stem = entry.name[:-len(ext)] or entry.name
                if _normalise_duplicate_stem(stem) in norm_targets and is_file(entry):
                    return directory / entry.name

    return None


def authoritative_audio_file(raw_path: str | None, user_id: str | None = None, *,
                             extensions: Collection[str] = AUDIO_EXTENSIONS) -> Optional[Path]:
    """Vet a stored path before we serve, retag, move or delete whatever it points at.

    `jobs.final_path` and `*.resolved_path` are the fast route to a file, and were
    trusted on the strength of "absolute, and it exists". That is a low bar. It
    says nothing about the file still living in the user's library, and a symlink
    dropped in place of a track would happily lead a delete or a retag off into
    the rest of the container.

    So: it must be a real regular file (not a symlink, not a directory), carry an
    extension we actually deal in, and resolve to somewhere inside this user's
    music root. The unresolved path is handed back so downstream behaviour and
    stored paths do not change on installs where /music is itself a symlink.
    Returns None if anything looks off; callers fall back to check_duplicate().
    """
    if not raw_path:
        return None
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        return None
    try:
        if candidate.is_symlink() or not candidate.is_file():
            return None
        resolved = candidate.resolve(strict=True)
        music_root = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id)).resolve()
    except OSError:
        return None
    if resolved.suffix.lower() not in extensions:
        return None
    if music_root not in resolved.parents:
        return None
    return candidate


def _tag_identity(artist: str, title: str) -> tuple[str, str]:
    """Return a stable Artist/Title key for library metadata lookups.

    A guest named in the title without brackets ("SexyBack ft. Timbaland") is
    dropped from the title only: the artist key is also how the players list artists.
    """
    song = _UNBRACKETED_GUEST_RE.sub("", title or "").strip() or title
    return (_normalise_duplicate_stem(artist), _normalise_duplicate_stem(song))


# "Metallica & San Francisco Symphony" is a different recording from Metallica's.
_ORCHESTRA_WORDS = frozenset({"symphony", "orchestra", "orchestre", "orquesta", "philharmonic", "choir"})


def _guest_credit_answers(asked: str, filed: str) -> bool:
    """Whether a file credited to `filed` is the song `asked` for, guests aside.

    "Rihanna, Calvin Harris" answers "Rihanna". The lead has to be the same act:
    a cover featuring Dolly Parton is not Dolly Parton's. Nor may the guests
    disagree, and an orchestra nobody mentioned makes it another recording.
    """
    wanted, got = (_artist_credit_tokens(strip_accents(credit)) for credit in (asked, filed))
    if not (wanted <= got or got <= wanted) or (got - wanted) & _ORCHESTRA_WORDS:
        return False
    leads = {_normalise_duplicate_stem(variant) for variant in artist_credit_lookup_variants(asked)}
    return any(
        _normalise_duplicate_stem(filed[:separator.start()]) in leads
        for separator in _CREDIT_SEPARATOR_RE.finditer(filed)
    )


def duplicate_album_key(album: str) -> str:
    """Comparable album name, ignoring punctuation, spacing, and case."""
    return words_only((album or "").casefold()).strip()


def album_variant_stem(stem: str, album: str) -> str:
    """Keep an album label visible even when the original filename is long."""
    label = truncate_to_bytes(sanitize_filename(album), 60) or "Album"
    suffix = f" ({label})"
    budget = MAX_FILENAME_BYTES - FILENAME_STEM_RESERVE_BYTES - len(suffix.encode())
    return truncate_to_bytes(stem, budget) + suffix


def _tagged_duplicate(
    artist: str, title: str, user_id: str | None = None,
    accepts: Callable[[Path], bool] | None = None, *, guests: bool = True,
) -> Optional[Path]:
    """A library file carrying these Artist and Title tags, wherever it is filed.

    This is what recognises a track after MusicBee, beets or another organiser
    has renamed and moved it. Only the persistent library index is asked: until
    its first scan of this root completes it answers None, and the filename
    checks before this are the whole answer in the meantime.
    """
    from library.library_index import find_by_tags, find_with_guests

    root = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))
    variants = artist_credit_lookup_variants(artist) or [artist]

    def first_usable(candidates: list[Path]) -> Optional[Path]:
        for candidate in candidates:
            if path_has_excluded_scan_dir(candidate, root=root):
                continue
            safe_hit = authoritative_audio_file(str(candidate), user_id=user_id)
            if safe_hit and (accepts is None or accepts(safe_hit)):
                return safe_hit
        return None

    owned = first_usable(find_by_tags(str(root), variants, title) or [])
    if owned or not guests:
        return owned
    return first_usable([
        path for path, credit in find_with_guests(str(root), variants, title)
        if _guest_credit_answers(artist, credit)
    ])


def check_duplicate(
    artist: str, title: str, user_id: str | None = None, *, album: str = "", guests: bool = True,
) -> Optional[Path]:
    """Check if a track already exists anywhere in the local library.

    `guests=False` is for "which file did this job make?" rather than "do we own
    this song?": a file credited to more people than were asked for is a fair
    answer to the second, and no basis for playing or binning things on the first.

    Searches Singles in both flat and artist-subfolder layouts, then scans
    playlist folders too so a track already downloaded for one playlist can be
    reused by another without being treated as missing.
    """
    try:
        album_key = duplicate_album_key(album)

        def same_album(path: Path) -> bool:
            from metadata.tags import read_basic_tags

            return duplicate_album_key(read_basic_tags(path)["album"]) == album_key

        accepts = same_album if album_key else None
        sanitized_title = sanitize_filename(title)
        artist_variants = artist_credit_lookup_variants(artist) or [artist or ""]
        stems = [sanitized_title] if sanitized_title else []
        for artist_variant in artist_variants:
            sanitized_artist = sanitize_filename(artist_variant)
            if sanitized_artist:
                # Match the capping the download path applies so long names still resolve.
                stems.append(
                    cap_filename_stem(f"{sanitized_artist} - {sanitized_title}")
                )
        if album_key:
            stems += [album_variant_stem(stem, album) for stem in stems]

        checks = []
        for artist_variant in artist_variants:
            checks.extend([
                get_download_dir(artist_variant, user_id=user_id),
                get_singles_dir(user_id=user_id)
                / sanitize_filename(artist_variant),
            ])
        checks.append(get_singles_dir(user_id=user_id))
        seen = set()
        for directory in checks:
            d_str = str(directory)
            if d_str in seen:
                continue
            seen.add(d_str)
            match = _find_audio_match_in_dir(directory, stems, accepts)
            if match:
                return match

        # Auto-album routing moves singles into Artist/Album/ subfolders.
        # Scan one level deeper so re-downloads find the routed copy.
        artist_dirs_to_scan = []
        for artist_variant in artist_variants:
            safe_artist = sanitize_filename(artist_variant)
            singles_artist = get_singles_dir(user_id=user_id) / safe_artist
            if singles_artist.exists():
                artist_dirs_to_scan.append(singles_artist)
            albums_artist = get_albums_dir(user_id=user_id) / safe_artist
            if albums_artist.exists():
                artist_dirs_to_scan.append(albums_artist)
        for artist_dir in artist_dirs_to_scan:
            try:
                for subdir in artist_dir.iterdir():
                    if not subdir.is_dir():
                        continue
                    d_str = str(subdir)
                    if d_str in seen:
                        continue
                    seen.add(d_str)
                    match = _find_audio_match_in_dir(subdir, stems, accepts)
                    if match:
                        return match
            except OSError:
                pass

        playlists_dir = get_playlists_dir(user_id=user_id)
        if playlists_dir and playlists_dir.exists():
            for playlist_dir in sorted(playlists_dir.iterdir(), key=lambda p: p.name.casefold()):
                if not playlist_dir.is_dir():
                    continue
                d_str = str(playlist_dir)
                if d_str in seen:
                    continue
                seen.add(d_str)
                match = _find_audio_match_in_dir(playlist_dir, stems, accepts)
                if match:
                    return match

        # Last resort: query Artist/Title identity, which survives external renames.
        return _tagged_duplicate(artist, title, user_id=user_id, accepts=accepts, guests=guests)
    except Exception:
        return None


def check_near_miss(artist: str, title: str, user_id: str | None = None) -> Optional[dict]:
    """A library file that might be this track, when check_duplicate found none.

    Same artist (any form of the credit), same title once every bracket and
    " - " suffix is ignored: "Song (Live)" for "Song", say. Only the persistent
    tag index is asked, and only files with Artist and Title tags can answer.
    Returns {"path", "artist", "title", "album"} for the first safe hit, or None,
    including whenever the index is not ready: a question nobody needed asking
    is worse than a download that would have happened anyway.
    """
    from library.library_index import find_near_misses

    try:
        root = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))
        variants = artist_credit_lookup_variants(artist) or [artist]
        for hit in find_near_misses(str(root), variants, title) or []:
            if path_has_excluded_scan_dir(hit["path"], root=root):
                continue
            safe_hit = authoritative_audio_file(str(hit["path"]), user_id=user_id)
            if safe_hit:
                return {**hit, "path": safe_hit}
    except Exception:
        pass
    return None


# A placement's `.mg-*.part` scratch file lives for the length of one rename (or
# one copy, on a NAS that will not rename), so one this old was left by a crash.
_STALE_SCRATCH_SECONDS = 3600


def _is_stale_scratch(path: Path) -> bool:
    """Whether this is a placement scratch file abandoned long ago, not one in flight."""
    if not (path.name.startswith(".mg-") and path.name.endswith(".part")):
        return False
    try:
        return time.time() - path.stat().st_mtime > _STALE_SCRATCH_SECONDS
    except OSError:
        return False


def prune_empty_parents(start: Path, stop_at: Path) -> None:
    """Remove `start` and each parent above it while empty, never `stop_at` or beyond.

    Containment is judged by path components, so `/music-flac/x` is not inside
    `/music`. Stops at the first folder that still has something in it. A stale
    placement scratch file left by a crash is not company; it goes, and the
    folder with it. A fresh one is somebody's placement in flight, so it stays.
    """
    stop_at = Path(stop_at)
    parent = Path(start)
    while parent != stop_at and parent.is_relative_to(stop_at):
        try:
            if parent.exists():
                contents = list(parent.iterdir())
                if not all(_is_stale_scratch(child) for child in contents):
                    break
                for child in contents:
                    child.unlink()
                parent.rmdir()
        except OSError:
            break
        parent = parent.parent


def _first_free_bin_slot(dest: Path, with_sidecar: bool) -> Path:
    """`dest`, or `Name (2).ext`, `Name (3).ext` and so on until nothing is in the way.

    The bin exists so that nothing is lost, so a second binned copy of the same
    track must not flatten the first. When a .lrc is travelling too, its slot
    has to be free as well, or the sidecar would overwrite an older one.
    """
    def taken(path: Path) -> bool:
        return path.exists() or path.is_symlink()

    candidate = dest
    n = 2
    while taken(candidate) or (with_sidecar and taken(candidate.with_suffix(".lrc"))):
        candidate = dest.with_name(f"{dest.stem} ({n}){dest.suffix}")
        n += 1
    return candidate


def move_to_trash(file_path: Path, user_id: str | None = None, as_path: Path | None = None) -> Path | None:
    """Move a file to the trash directory, preserving its relative path.

    Returns the trash path on success, None on failure. Also moves the
    matching .lrc sidecar if one exists. If the bin already holds a file of that
    name it is kept and the newcomer becomes `Title (2).opus`.

    `as_path` is for a file that never reached the library, such as a download
    rejected while still in staging: it is binned where it would have lived, so
    Restore puts it back at its library path rather than in a staging folder.
    Only the bin position comes from `as_path`; the file, its sidecar and the
    empty-folder tidy-up are all about the real `file_path`.
    """
    try:
        music_dir = Path(get_setting("music_dir", str(Path(os.getenv("MUSIC_DIR", "/music"))), user_id=user_id))
        trash_dir = get_trash_dir(user_id=user_id)
        rel = (as_path or file_path).relative_to(music_dir)
        lrc = file_path.with_suffix(".lrc")
        has_lrc = lrc != file_path and lrc.exists()  # binning a bare .lrc is no sidecar's business
        dest = _first_free_bin_slot(trash_dir / rel, has_lrc)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(file_path), str(dest))
        set_file_permissions(dest)

        # Drag the lyrics along for the ride
        if has_lrc:
            lrc_dest = dest.with_suffix(".lrc")
            shutil.move(str(lrc), str(lrc_dest))
            set_file_permissions(lrc_dest)

        # Tidy up empty parent directories back to music_dir
        prune_empty_parents(file_path.parent, music_dir)

        # The bin sits under /data, outside every library root, so the index
        # reads this as a departure rather than a rename. It works that out for
        # itself; we just tell it both ends of the journey. A file that was
        # never in the library has no row to depart.
        if not as_path:
            from library.library_index import move_file
            move_file(file_path, dest)

        return dest
    except Exception as e:
        print(f"[trash] Failed to move {file_path} to trash: {e}")
        return None


def trash_restore_target(trash_path: Path, user_id: str | None = None) -> Path:
    """Where a binned file would go back to. Raises ValueError if it is not in the bin."""
    trash_dir = get_trash_dir(user_id=user_id)
    music_dir = Path(get_setting("music_dir", str(Path(os.getenv("MUSIC_DIR", "/music"))), user_id=user_id))
    return music_dir / trash_path.relative_to(trash_dir)


def restore_from_trash(trash_path: Path, user_id: str | None = None) -> Path | None:
    """Restore a file from trash back to its original library location.

    Returns the restored path on success, None on failure. Never overwrites:
    if something already sits at the original path (a fresh download of the same
    track, say) it is left alone and this returns None. Callers that want to tell
    the user why can check `trash_restore_target(...).exists()` first.
    """
    try:
        trash_dir = get_trash_dir(user_id=user_id)
        dest = trash_restore_target(trash_path, user_id=user_id)
        if dest.exists() or dest.is_symlink():
            print(f"[trash] Not restoring {trash_path}: {dest} is already occupied")
            return None
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(trash_path), str(dest))
        set_file_permissions(dest)

        # Restore lyrics sidecar too, unless a newer one has taken its place
        lrc_trash = trash_path.with_suffix(".lrc")
        lrc_dest = dest.with_suffix(".lrc")
        if lrc_trash.exists() and not lrc_dest.exists():
            shutil.move(str(lrc_trash), str(lrc_dest))
            set_file_permissions(lrc_dest)

        # Tidy up empty trash subdirectories
        prune_empty_parents(trash_path.parent, trash_dir)

        # And back the other way: an arrival, so the index reads the file once
        # here rather than leaving the next upgrade scan to rediscover it.
        from library.library_index import move_file
        move_file(trash_path, dest)

        return dest
    except Exception as e:
        print(f"[trash] Failed to restore {trash_path}: {e}")
        return None


def check_trash_duplicate(artist: str, title: str, user_id: str | None = None) -> Path | None:
    """Check if a trashed copy of this track exists and can be restored.

    Scans .trash/ mirroring the same directory structure as the library.
    Returns the trash path if found, None otherwise.
    """
    try:
        trash_dir = get_trash_dir(user_id=user_id)
        if not trash_dir.exists():
            return None

        sanitized_title = sanitize_filename(title)
        sanitized_artist = sanitize_filename(artist or "")
        # Match the capping the download path applies so long names still resolve.
        artist_title_stem = cap_filename_stem(f"{sanitized_artist} - {sanitized_title}") if sanitized_artist else sanitized_title
        stems = [s for s in (sanitized_title, artist_title_stem) if s]

        # Walk every directory under .trash/ looking for a match
        for dirpath, _dirnames, _filenames in os.walk(trash_dir):
            match = _find_audio_match_in_dir(Path(dirpath), stems)
            if match:
                return match

        return None
    except Exception:
        return None


def set_file_permissions(file_path: Path):
    """Set file permissions for NAS/SMB compatibility.

    Files get 0o666 or 0o777 depending on the setting.
    Directories need the execute bit to be traversable, so they always get 0o777.
    Also fixes permissions on parent directories up to (but not including) the
    music root, because mkdir() inherits the container's umask, which leaves
    artist/album folders at 0o755 and upsets NAS shares.
    """
    mode_str = get_setting("file_permissions", "666")
    file_mode = 0o777 if mode_str == "777" else 0o666
    # Directories always need execute bits or nobody can cd into them
    dir_mode = 0o777

    try:
        if file_path.is_file():
            os.chmod(file_path, file_mode)
        elif file_path.is_dir():
            os.chmod(file_path, dir_mode)
    except OSError:
        pass

    # Walk up and fix parent directories that mkdir may have created with
    # restrictive umask permissions. Stop at the music root so we don't
    # go stomping on system directories.
    try:
        music_root = Path(get_setting("music_dir", str(Path(os.getenv("MUSIC_DIR", "/music")))))
        parent = file_path.parent if file_path.is_file() else file_path
        while parent != music_root and parent.is_relative_to(music_root):
            os.chmod(parent, dir_mode)
            parent = parent.parent
    except OSError:
        pass  # Best effort; we might not own every directory in the chain


def subsonic_auth_params(username: str, password: str) -> dict:
    """Build Subsonic API authentication parameters (for Navidrome)."""
    salt = secrets.token_hex(8)
    # Subsonic's token scheme is md5(password + salt); the server dictates it, not us.
    token = hashlib.md5(f"{password}{salt}".encode()).hexdigest()  # nosec B324
    return {
        "u": username,
        "t": token,
        "s": salt,
        "v": "1.16.1",
        "c": "MusicGrabber",
        "f": "json",
    }


def spawn_daemon_thread(target, *args, **kwargs) -> None:
    """Start a daemon thread for background work."""
    thread = threading.Thread(target=target, args=args, kwargs=kwargs, daemon=True)
    thread.start()
