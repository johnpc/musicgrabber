"""
MusicGrabber - Which song is that line from?

Typing half a remembered lyric into YouTube finds the song far more often than
any lyrics API does (LRCLIB only searches title, artist, and album). So: search
the line, read the video titles, turn each into an artist and a title, and offer
a handful of distinct songs. One tap on a suggestion runs the normal multi-source
search, so source choice and quality ranking are exactly what they always were.

The source is asked through the registry, never by name in a branch (the
layering test cares), and its id is a constant in core/constants.py.
"""

import re

import sources
from core.constants import LYRIC_SUGGEST_FETCH, LYRIC_SUGGEST_MAX, LYRIC_SUGGEST_SOURCE
from search.engine import search_plain
from toolkit.matching import clean_artist, clean_title, is_junk_artist
from toolkit.scoring import parse_result_artist_title


class SuggestionsUnavailable(RuntimeError):
    """The source that names songs is switched off or missing; the message says so in plain English."""


# A lone dash is the separator; the en and em dash versions get turned into one.
_FANCY_DASH_RE = re.compile("\\s[\u2013\u2014]\\s")
_BRACKET_RE = re.compile(r"\(([^()]*)\)|\[([^\[\]]*)\]")
# A trailing "quoted phrase" (people paste the lyric into the video title), straight or curly.
_TRAILING_QUOTE_RE = re.compile("\\s+[\"\u201c\u201e][^\"\u201c\u201d]*[\"\u201d]\\s*$")
_WORD_RE = re.compile(r"[^\W_]+")

# A bracketed group made only of these is packaging, not part of the title.
_NOISE_WORDS = frozenset({
    "official", "music", "video", "videoclip", "lyric", "lyrics", "audio", "hd", "hq", "4k", "8k", "1080p",
    "remaster", "remastered", "remastering", "visualiser", "visualizer", "tiktok", "song", "explicit",
    "clean", "mv", "version", "new", "with", "sub", "subtitulado", "espanol", "español", "en", "full",
})
# ...and a group naming one of these is a different recording or not a song at all.
_VERSION_WORDS = frozenset({
    "live", "karaoke", "loop", "remix", "cover", "reaction", "flashmob", "nightcore", "slowed", "sped", "mashup",
})
# Packaging with no brackets, only ever taken off the end: "Hurt Lyrics Video".
_TRAILING_NOISE_WORDS = frozenset({
    "official", "lyric", "lyrics", "video", "audio", "hd", "hq", "4k", "visualiser", "visualizer",
})

_TOPIC_RE = re.compile(r"\s*-\s*Topic$", re.IGNORECASE)
_VEVO_RE = re.compile(r"\s*VEVO$", re.IGNORECASE)
_OFFICIAL_RE = re.compile(r"\s+Official$", re.IGNORECASE)
_NO_CHANNEL = {"", "unknown", "na", "none", "null"}

MAX_ARTIST_CHARS = 60
MAX_TITLE_CHARS = 90
# How much of an unsplit video title may be the very words that were typed in
# before it is the lyric itself, not a song, and is dropped.
ECHO_SHARE = 0.8


def _tokens(text: str) -> list[str]:
    return _WORD_RE.findall(text.casefold())


def _group_text(match) -> str:
    return match.group(1) if match.group(1) is not None else match.group(2)


def _is_noise_group(content: str) -> bool:
    tokens = _tokens(content)
    return bool(tokens) and all(t in _NOISE_WORDS or t.isdigit() for t in tokens)


def _strip_packaging(text: str) -> str | None:
    """The title without its "(Official Video)" and friends, or None for a version we do not want."""
    previous = None
    while previous != text:
        previous = text
        for match in _BRACKET_RE.finditer(text):
            if _VERSION_WORDS & set(_tokens(_group_text(match))):
                return None
        text = _BRACKET_RE.sub(lambda m: "" if _is_noise_group(_group_text(m)) else m.group(0), text)
        text = _TRAILING_QUOTE_RE.sub("", " ".join(text.split()))
        parts = text.split()
        while len(parts) > 1 and _tokens(parts[-1]) and all(t in _TRAILING_NOISE_WORDS for t in _tokens(parts[-1])):
            parts.pop()
        text = " ".join(parts)
    return text.strip(" -")


def _clean_channel(channel: str | None) -> str | None:
    name = " ".join((channel or "").split())
    name = _OFFICIAL_RE.sub("", _VEVO_RE.sub("", _TOPIC_RE.sub("", name))).strip()
    return None if name.casefold() in _NO_CHANNEL else name


def _pre_split(title: str) -> str:
    """The title up to any '|' tail, with en and em dashes made into plain ones."""
    return _FANCY_DASH_RE.sub(" - ", (title or "").split("|")[0])


def parse_video_title(title: str, channel: str | None = None) -> tuple[str, str] | None:
    """(artist, title) for a YouTube video title, or None when it is not a usable song.

    Splits on ' - ' after the packaging comes off; with nothing to split on, the
    channel (minus ' - Topic' and VEVO) is the artist.
    """
    stripped = _strip_packaging(_pre_split(title))
    if not stripped:
        return None
    artist, song = parse_result_artist_title(stripped)
    if artist is None:
        # Nothing to split on, so the uploader stands in for the artist. That is a
        # guess, and a lyrics channel or a flashmob is not a good one.
        artist = _clean_channel(channel)
        song = stripped
        if _VERSION_WORDS & set(_tokens(stripped)) or {"lyric", "lyrics"} & set(_tokens(artist or "")):
            return None
    artist, song = (artist or "").strip(" -"), song.strip(" -")
    if not artist or not song or is_junk_artist(artist):
        return None
    if len(artist) > MAX_ARTIST_CHARS or len(song) > MAX_TITLE_CHARS:
        return None
    return artist, song


def suggestions_from_results(results: list[dict], line: str) -> list[dict]:
    """Up to LYRIC_SUGGEST_MAX distinct songs, in the order the results came."""
    typed = set(_tokens(line))
    found, seen = [], set()
    for result in results:
        video_title = result.get("title") or ""
        parsed = parse_video_title(video_title, result.get("channel"))
        if not parsed:
            continue
        artist, song = parsed
        song_words = _tokens(song)
        unsplit = parse_result_artist_title(_pre_split(video_title))[0] is None
        if unsplit and song_words and sum(w in typed for w in song_words) / len(song_words) >= ECHO_SHARE:
            continue  # the video is just somebody's upload of the words themselves
        key = (clean_artist(artist) or artist.casefold(), clean_title(song) or song.casefold())
        if key in seen:
            continue
        seen.add(key)
        found.append({"artist": artist, "title": song, "video_title": video_title})
        if len(found) >= LYRIC_SUGGEST_MAX:
            break
    return found


def suggest(line: str) -> list[dict]:
    """Songs the line might come from, as [{"artist", "title", "video_title"}]. May be empty.

    Raises SuggestionsUnavailable when the naming source is off, and lets a
    search failure through, so the route can say so rather than call it a miss.
    """
    source = sources.get(LYRIC_SUGGEST_SOURCE)
    if source is None or not source.enabled():
        label = source.label if source else LYRIC_SUGGEST_SOURCE
        raise SuggestionsUnavailable(f"{label} is switched off, so there are no song suggestions.")
    results = search_plain(LYRIC_SUGGEST_SOURCE, line, LYRIC_SUGGEST_FETCH)
    return suggestions_from_results(results, line)
