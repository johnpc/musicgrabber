"""
MusicGrabber, song matching primitives.

Confidence-based fuzzy matching for picking the right candidate out of a
search result list. Designed to give Soulseek/slskd path-shaped filenames
the per-segment treatment they need; slskd results look like
``Various/[2003] Hits/Artist - Track.flac`` and you cannot just throw the
whole thing at a YouTube-style title scorer.

Returns 0.0-1.0 confidence with a useful breakdown for logs.

Heavily inspired by the SoulSync project's matching engine. The core ideas
adopted: SequenceMatcher fuzzy similarity, per-path-segment scoring, core
title fast path, version-aware penalty inside the score, junk artist gate.
"""

import re
import unicodedata
from difflib import SequenceMatcher
from typing import Iterable


# A feat. clause is stripped up to a " - " separator, never across one. An
# upload shaped "Beyoncé featuring Jack White - Don't Hurt Yourself" carries
# the credit in the ARTIST half, and a strip-to-end deleted the title with it,
# scoring a perfect upload 0.24 and failing the gate. Stopping at the separator
# (rather than not stripping at all) keeps "Song feat. Guest - Radio Edit" as
# "song radio edit", version and all, without the guest's name in the way.
_FEAT_TO_SEPARATOR = r'(?:(?!\s-\s).)*'
_FEAT_PATTERNS = (
    re.compile(r'\s*\(feat\.?[^)]*\)', re.IGNORECASE),
    re.compile(r'\s*\(ft\.?[^)]*\)', re.IGNORECASE),
    re.compile(r'\s*\(featuring[^)]*\)', re.IGNORECASE),
    re.compile(r'\s+feat\.?\s' + _FEAT_TO_SEPARATOR, re.IGNORECASE),
    re.compile(r'\s+ft\.?\s' + _FEAT_TO_SEPARATOR, re.IGNORECASE),
    re.compile(r'\s+featuring\s' + _FEAT_TO_SEPARATOR, re.IGNORECASE),
)

_TITLE_NOISE = (
    re.compile(r'\s*\(explicit\)', re.IGNORECASE),
    re.compile(r'\s*\(clean\)', re.IGNORECASE),
)

_ARTIST_FEAT = (
    re.compile(r'\s*\bfeat\.?.*$', re.IGNORECASE),
    re.compile(r'\s*\bft\.?\s.*$', re.IGNORECASE),
    re.compile(r'\s*\bfeaturing\b.*$', re.IGNORECASE),
)

# Words that mean a result is the wrong version of the song. SoulSync uses
# similar lists; tuned slightly for what slskd folks actually share.
_HEAVY_VERSION_KEYWORDS = (
    "remix", "rmx", "club mix", "vip mix", "extended mix",
    "live", "live at", "live from", "concert", "in concert",
    "acoustic", "unplugged", "stripped",
    "slowed", "reverb", "sped up", "speed up",
    "instrumental", "karaoke",
    # Vocals-only rips, spelt every way uploaders manage
    "a cappella", "a capella", "acappella", "acapella",
    "vocals only", "vocal only", "isolated vocals",
    "demo", "rough cut", "medley",
    "radio edit", "radio version", "single edit",
    "8d audio", "bass boosted", "nightcore",
)
_LIGHT_VERSION_KEYWORDS = ("remaster", "remastered")

_JUNK_ARTIST_TOKENS = frozenset({
    "various artists", "various artist", "va",
    "unknown artist", "unknown album", "unknown",
    "compilation",
})

# Path segments below this length are too generic to score against, "01" or
# "cd1" should not earn an artist-match bonus.
_MIN_SEGMENT_CHARS = 3


def _has_cjk(text: str) -> bool:
    """True if any character is in the CJK / Hiragana / Katakana / Hangul / Halfwidth ranges."""
    for c in text:
        cp = ord(c)
        if (0x2E80 <= cp <= 0x9FFF       # CJK radicals + unified ideographs
                or 0x3040 <= cp <= 0x30FF  # Hiragana + Katakana
                or 0xFF00 <= cp <= 0xFFEF  # Halfwidth/Fullwidth
                or 0xAC00 <= cp <= 0xD7AF):  # Hangul syllables
            return True
    return False


# Cyrillic folded to Latin, for comparison only. MusicBrainz routinely credits
# an act in its own script ("Молчат Дома") while the streaming service that
# named the album romanises it ("Molchat Doma"); without this the two never
# meet, because no character is shared. The stored metadata keeps the original
# script either way, this is only ever a second opinion for similarity().
_CYRILLIC_LOWER_MAP = {
    'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ё': 'e',
    'ж': 'zh', 'з': 'z', 'и': 'i', 'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm',
    'н': 'n', 'о': 'o', 'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u',
    'ф': 'f', 'х': 'kh', 'ц': 'ts', 'ч': 'ch', 'ш': 'sh', 'щ': 'shch',
    'ъ': '', 'ы': 'y', 'ь': '', 'э': 'e', 'ю': 'yu', 'я': 'ya',
    # Ukrainian and Belarusian letters, same catalogues.
    'і': 'i', 'ї': 'yi', 'є': 'ye', 'ґ': 'g', 'ў': 'u',
}
_CYRILLIC_MAP = str.maketrans({
    **_CYRILLIC_LOWER_MAP,
    **{k.upper(): v.capitalize() for k, v in _CYRILLIC_LOWER_MAP.items()},
})


def _transliterate(text: str) -> str:
    """Fold Cyrillic to Latin; leave every other script untouched."""
    return text.translate(_CYRILLIC_MAP) if text else ""


_LATIN_EXTENDED_MAP = str.maketrans({
    # NFKD doesn't decompose these because the diacritic is part of the
    # glyph itself, not a combining mark. Common in metal track names
    # ("ØUTSIDER", "Mötley Crüe", "Æquinox").
    'Ø': 'O', 'ø': 'o',
    'Æ': 'AE', 'æ': 'ae',
    'Œ': 'OE', 'œ': 'oe',
    'Þ': 'Th', 'þ': 'th',
    'Ð': 'D', 'ð': 'd',
    'ß': 'ss',
    'Ł': 'L', 'ł': 'l',
})


_CYRILLIC_RUN_RE = re.compile(r'([\u0400-\u04FF]+)')


def _strip_diacritics(text: str) -> str:
    """NFKD fold accented Latin characters back to ASCII; leave CJK and Cyrillic alone.

    Cyrillic is excluded from the decomposition rather than merely kept: й and ё
    decompose to и/е plus a combining mark, and stripping that mark turns
    "Рыжий" into "Рыжии" and "Мой" into "Мои", losing the y the transliteration
    fallback needs and quietly giving two different words the same form.

    Composed (NFC) first, because macOS and some SMB shares hand over filenames
    already decomposed, and "й" arriving as "и" plus a loose mark would lose
    its mark here while the tag's precomposed "й" kept it.
    """
    if not text:
        return ""
    text = unicodedata.normalize('NFC', text)
    if _has_cjk(text):
        return text
    text = text.translate(_LATIN_EXTENDED_MAP)
    parts = _CYRILLIC_RUN_RE.split(text)
    return ''.join(
        part if index % 2 else ''.join(
            c for c in unicodedata.normalize('NFKD', part)
            if not unicodedata.combining(c)
        )
        for index, part in enumerate(parts)
    )


def normalise_string(text: str) -> str:
    """Lowercase, fold accents, collapse separators to spaces, drop punctuation.

    Keeps the dollar sign so A$AP Rocky still matches itself, and keeps letters
    and digits from *every* script. An ASCII-only filter used to delete
    Cyrillic, Greek and Arabic outright, so "Фильмы" normalised to the empty
    string and matched nothing at all; the CJK carve-out was the same bug
    noticed earlier and only patched for one script.
    """
    if not text:
        return ""
    text = _strip_diacritics(text).lower()
    text = re.sub(r'[._/&\-]+', ' ', text)
    # \w is every script's letters and digits (plus the underscore, already
    # turned into a space above), so this is the C-speed form of keeping them.
    text = re.sub(r'[^\w\s$]', '', text)
    return re.sub(r'\s+', ' ', text).strip()


def core_string(text: str) -> str:
    """Strip everything except letters and numbers, used for an exact-match
    shortcut where punctuation and spacing cannot be trusted."""
    return re.sub(r'[^\w]', '', normalise_string(text))


# Numbered instalments: "Vol. 6", "Volume 6", "Part 2", "Pt. II", "Episode 12".
# Vol. 6 and Vol. 10 of a mix series are different recordings, but strip the
# bracket and they are the same words, so every volume after the first used to
# count as already owned. Roman numerals only after the words that use them, so
# "(No I Won't)" is not mistaken for number one. A bare "(2)" is not a sequence:
# that is how a second copy of a filename is spelt.
_SEQUENCE_RE = re.compile(
    r"\b(?:(vol(?:ume)?|part|pt|book|act|chapter)\.?\s*(\d+|[ivxlc]+)"
    r"|(no|ep(?:isode)?|ch|mvt|movement)\.?\s*(\d+))\b",
    re.IGNORECASE,
)
_SEQUENCE_KIND = {"volume": "vol", "pt": "part", "episode": "ep", "movement": "mvt"}
_ROMAN = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100}


def _roman_value(numeral: str) -> int | None:
    values = [_ROMAN[ch] for ch in numeral.lower()]
    total = sum(-v if i + 1 < len(values) and v < values[i + 1] else v for i, v in enumerate(values))
    return total or None


def sequence_numbers(text: str) -> frozenset[tuple[str, int]]:
    """The instalment numbers a title carries, as ("vol", 6) pairs; empty if none."""
    found = set()
    for match in _SEQUENCE_RE.finditer(text or ""):
        kind, number = (match.group(1), match.group(2)) if match.group(1) else (match.group(3), match.group(4))
        kind = kind.lower()
        value = int(number) if number.isdigit() else _roman_value(number)
        if value is not None:
            found.add((_SEQUENCE_KIND.get(kind, kind), value))
    return frozenset(found)


def sequence_clash(wanted: str, offered: str) -> bool:
    """True when both titles number their instalment and the numbers disagree."""
    want, have = sequence_numbers(wanted), sequence_numbers(offered)
    return bool(want and have and not want & have)


def volume_clash(wanted: str, offered: str) -> bool:
    """An explicit volume is part of the recording's identity, even on a fuzzy search."""
    def volumes(text: str) -> set[int]:
        # Search also accepts "Vol. #4". Ignore unrelated numbers such as
        # "Part 1", which two different volumes can have in common.
        return {n for kind, n in sequence_numbers((text or "").replace("#", " ")) if kind == "vol"}

    want = volumes(wanted)
    if not want:
        return False
    have = volumes(offered)
    return bool(have and want.isdisjoint(have))


def words_only(text: str) -> str:
    """Collapse everything that is not a letter or digit into single spaces.

    The script-agnostic version of the ``[^a-z0-9]+`` squash that album, file
    and duplicate matching all used to do by hand, each of which silently
    deleted every non-ASCII title it was handed. Composed (NFC) first, so a
    decomposed filename's accent marks are not taken for word breaks.

    A title that is nothing but symbols ("?", "÷", "( )") keeps its symbols
    instead of collapsing to "": an album really is called "?", and two empty
    strings comparing equal made every such title look like every other one.
    """
    if not text:
        return ""
    return (
        re.sub(r'[\W_]+', ' ', unicodedata.normalize('NFC', text)).strip()
        or _symbol_form(text)
    )


def _symbol_form(text: str) -> str:
    """Whitespace-collapsed, case-folded text with its punctuation intact."""
    return re.sub(r'\s+', ' ', unicodedata.normalize('NFC', text or '')).strip().casefold()


_LYRICS_LABEL = r"explicit(?: lyrics)?|uncensored|clean(?: lyrics)?|censored"
_LYRICS_EDIT = r"(?:\s+(?:edit|version))?"
_LYRICS_RATING_RE = re.compile(
    rf"\s*(?:\((?P<round>{_LYRICS_LABEL}){_LYRICS_EDIT}\)"
    rf"|\[(?P<square>{_LYRICS_LABEL}){_LYRICS_EDIT}\]"
    rf"|\s+[-\u2013|]\s+(?P<suffix>{_LYRICS_LABEL})\s+(?:edit|version))"
    r"(?=\s*(?:$|[\[(]))",
    re.IGNORECASE,
)


def split_lyrics_rating(title: str) -> tuple[str, bool | None]:
    """Remove clear edition labels, preserving ordinary title words."""
    match = _LYRICS_RATING_RE.search(title or "")
    if not match or not title[:match.start()].strip():
        return title, None
    label = next(group for group in match.groups() if group is not None).casefold()
    return (title[:match.start()] + title[match.end():]).strip(), label.startswith(("explicit", "uncensored"))


def clean_title(title: str) -> str:
    """Remove feat./ft. clauses and explicit/clean tags, then normalise.

    Important: do NOT strip remix/live/acoustic/version annotations here.
    Those are real differences between recordings and the version-aware
    similarity check below depends on them surviving.
    """
    if not title:
        return ""
    cleaned, _ = split_lyrics_rating(title)
    for pat in _FEAT_PATTERNS:
        cleaned = pat.sub('', cleaned)
    for pat in _TITLE_NOISE:
        cleaned = pat.sub('', cleaned)
    return normalise_string(cleaned) or _symbol_form(cleaned)


def clean_artist(artist: str) -> str:
    """Strip feat. clauses from an artist name, leave & and "and" in place
    so "Daryl Hall & John Oates" survives."""
    if not artist:
        return ""
    cleaned = artist
    for pat in _ARTIST_FEAT:
        cleaned = pat.sub('', cleaned)
    return normalise_string(cleaned) or _symbol_form(cleaned)


def is_junk_artist(text: str) -> bool:
    """True for Various Artists / VA / Unknown folder labels."""
    if not text:
        return False
    norm = normalise_string(text)
    if not norm:
        return False
    return norm in _JUNK_ARTIST_TOKENS


_TYPO_RATIO_FLOOR = 0.85


def similarity(a: str, b: str) -> float:
    """Fuzzy similarity 0.0-1.0 with a version-aware penalty.

    Falls back to a transliterated comparison when the direct score is low and
    either side is non-Latin: "Молчат Дома" against "Molchat Doma" shares no
    character at all, and a release-group credit is often in the act's own
    script while the streaming service romanises the same name.
    """
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    score = _similarity_core(a, b)
    if score >= _TYPO_RATIO_FLOOR:
        return score
    folded_a, folded_b = _transliterate(a), _transliterate(b)
    if folded_a != a or folded_b != b:
        return max(score, _similarity_core(folded_a, folded_b))
    return score


def fold_script(text: str) -> str:
    """The comparison form of a name, with Cyrillic folded to Latin.

    Callers that compare artist credits by equality rather than by similarity()
    need this to see "Молчат Дома" and "Molchat Doma" as one act. Never store
    the result; it is for comparisons only.
    """
    return _transliterate(text)


def _similarity_core(a: str, b: str) -> float:
    """Direct character comparison behind similarity(), no cross-script help.

    If one string is the prefix of the other and the trailing content names
    a different version (remix, live, acoustic), the score collapses so
    "Stay" never matches "Stay (Live in Tokyo)" above the confidence floor.

    Also guards against SequenceMatcher inflating short unrelated strings
    that happen to share characters; "silver" and "utsider" both contain
    s/i/e/r and would otherwise score 0.6 despite being different songs.
    """
    base = SequenceMatcher(None, a, b).ratio()

    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if longer.startswith(shorter):
        extra = longer[len(shorter):].strip(' -()[]')
        for kw in _HEAVY_VERSION_KEYWORDS:
            if kw in extra:
                # Heavy penalty: caps the score so a remix never beats the
                # original at the 0.55 threshold.
                return min(base, 0.30)
        for kw in _LIGHT_VERSION_KEYWORDS:
            if kw in extra:
                # Remaster is the same recording with different mastering.
                # Floor at 0.75 so the SequenceMatcher dip from the longer
                # string doesn't push it below threshold.
                return max(base, 0.75)

    # No-shared-token guard. SequenceMatcher rewards character overlap, but
    # for genuinely different words the only honest signal is high overlap
    # (typo territory, >= 0.85). Below that floor, with no shared tokens,
    # demote hard.
    a_tokens = {t for t in a.split() if t}
    b_tokens = {t for t in b.split() if t}
    if a_tokens and b_tokens and not (a_tokens & b_tokens) and base < _TYPO_RATIO_FLOOR:
        return min(base, 0.25)
    return base


def duration_similarity(a_secs: float | None, b_secs: float | None) -> float:
    """Closeness of two durations on 0.0-1.0. Neutral 0.5 when either is unknown."""
    if not a_secs or not b_secs or a_secs <= 0 or b_secs <= 0:
        return 0.5
    if abs(a_secs - b_secs) <= 5:
        return 1.0
    diff_ratio = abs(a_secs - b_secs) / max(a_secs, b_secs)
    return max(0.0, 1.0 - diff_ratio * 5)


def query_requests_variant(query: str) -> bool:
    """True if the user's own query asks for a remix/live/acoustic.

    Used so we don't penalise a remix result when the user explicitly typed
    'mamma mia remix'.
    """
    if not query:
        return False
    q = split_lyrics_rating(query)[0].lower()
    return any(kw in q for kw in _HEAVY_VERSION_KEYWORDS)


# How alike two track titles must be, once punctuation has failed to settle it.
# High on purpose: inside one album's folder the right file is nearly always an
# exact match, and a near miss is far more often a different song.
ALBUM_TRACK_TITLE_FLOOR = 0.9
# One side leaves off a subtitle the other carries. Short of exact, so a file
# that does carry it still wins, but comfortably over the floor.
ALBUM_TRACK_SUBTITLE_SCORE = 0.95

# "Mary's Song (Oh My My My)" on the album, "Mary's Song" in the folder: the
# brackets hold the song's other name. Unless they name a different recording,
# that is: a mix, an edit, a take, a part, a reprise, the mono one. The album's
# own version is the album's own version, so that passes.
_SUBTITLE_RE = re.compile(r"^(.+?)\s*[(\[]([^)\]]+)[)\]]\s*$")
_RECORDING_WORDS_RE = re.compile(
    r"\b(mix|mixed|edit|dub|version|take|session|sessions|rehearsal|outtake|"
    r"alternate|alt|reprise|part|pt|mono|stereo)\b", re.I,
)
_ALBUM_OWN_VERSION_RE = re.compile(r"\b(original|album|main)\s+(mix|edit|version)\b", re.I)


def _without_subtitle(title: str) -> str | None:
    """The title minus a trailing bracketed subtitle, or None if it has none worth dropping."""
    match = _SUBTITLE_RE.match(title)
    if not match:
        return None
    subtitle = match.group(2)
    if query_requests_variant(subtitle):
        return None
    if _RECORDING_WORDS_RE.search(subtitle) and not _ALBUM_OWN_VERSION_RE.search(subtitle):
        return None
    return match.group(1)


def album_track_title_score(expected: str, found: str) -> float:
    """How surely a file in an album's folder is this track; 0.0 when it plainly is not.

    Exact once punctuation is gone, or very nearly the same and not a live or
    remixed take standing in for the studio one, or the same bar a subtitle one
    side leaves off. Shared by Soulseek's album folders, Usenet and torrent
    releases, and cue sheets, which all pose the same question.
    """
    if not (expected and found):
        return 0.0
    if core_string(expected) == core_string(found):
        return 1.0
    if query_requests_variant(found) and not query_requests_variant(expected):
        return 0.0
    for longer, shorter in ((expected, found), (found, expected)):
        trimmed = _without_subtitle(longer)
        if trimmed and core_string(trimmed) == core_string(shorter):
            return ALBUM_TRACK_SUBTITLE_SCORE
    score = similarity(clean_title(expected), clean_title(found))
    return score if score >= ALBUM_TRACK_TITLE_FLOOR else 0.0


def split_path_segments(filename: str) -> list[str]:
    """Split a Soulseek/slskd filename on path separators and the YouTube
    pipe delimiter, drop empty segments, return raw segments (caller normalises)."""
    if not filename:
        return []
    return [s for s in re.split(r'[\\/|]+', filename) if s.strip()]


def _segment_match(target_norm: str, segments_norm: Iterable[str]) -> float:
    """Best per-segment similarity for a normalised target.

    Word-boundary substring match scores 1.0; falls back to SequenceMatcher.
    """
    if not target_norm or len(target_norm) < 2:
        return 0.0
    target_re = re.compile(r'\b' + re.escape(target_norm) + r'\b')
    best = 0.0
    for seg in segments_norm:
        if not seg or len(seg) < _MIN_SEGMENT_CHARS:
            continue
        if target_re.search(seg):
            return 1.0
        ratio = SequenceMatcher(None, target_norm, seg).ratio()
        if ratio > best:
            best = ratio
    return best


def _basename_no_ext(filename: str) -> str:
    """Last path segment with the extension stripped, suitable for title scoring."""
    if not filename:
        return ""
    last = re.split(r'[\\/]+', filename)[-1]
    return re.sub(r'\.[^.]+$', '', last)


def _strip_track_number(name: str) -> str:
    """Strip leading "01 - ", "01. ", "01_" track number prefixes."""
    return re.sub(r'^\s*\d{1,3}[\s.\-_]+', '', name)


# A track number behind an artist's name: "Artist - 04 - Title", "Artist - 04. Title".
# Stricter than the leading kind, which has the filename's start to vouch for it:
# here "7 Years" and "1-800-273-8255" are songs.
TRACK_NUMBER_AFTER_ARTIST_RE = re.compile(r'^\s*(\d{1,3})(?:\s*[-–]\s+|\.\s+)')


def _strip_artist_prefix(name: str, artist_norm: str) -> str:
    """"Artist - Title" less its "Artist - ", when that is the artist expected.

    Scored whole, the artist's name diluted the title, and the shorter the
    title the worse: the exact "Kings of Leon - Use.flac" scored 0.386 and was
    dropped. Anybody else's name stays, so it still counts against the file.
    """
    parts = _TITLE_SEPARATOR_RE.split(name, maxsplit=1)
    if artist_norm and len(parts) == 2 and clean_artist(parts[0]) == artist_norm:
        return TRACK_NUMBER_AFTER_ARTIST_RE.sub("", parts[1], count=1)
    return name


# Title weight kept at 0.55 so a strong title match plus a decent artist
# clears 0.55 even if duration is unknown:
#   0.85 * 0.55 + 0.7 * 0.30 + 0.5 * 0.10 + 0 * 0.05 = 0.7275
_W_TITLE = 0.55
_W_ARTIST = 0.30
_W_DURATION = 0.10
_W_ALBUM = 0.05

CORE_TITLE_FAST_PATH = 0.90
WRONG_VERSION_PENALTY = 0.4
TITLE_GATE_THRESHOLD = 0.4  # Title sim below this scales whole confidence down
ARTIST_GATE_THRESHOLD = 0.5  # Artist sim below this does the same: right song, wrong act

# A bracketed qualifier on an artist name marks a different act sharing it:
# Deezer's "Nirvana (UK)" is the 1960s British band, not the one from Aberdeen,
# Washington. Branding in brackets ("(Official)", "(VEVO)") is not a new act.
_ARTIST_QUALIFIER_RE = re.compile(r"^(.+?)\s*[(\[]([^)\]]+)[)\]]\s*$")
_ARTIST_BRANDING_RE = re.compile(r"\b(official|vevo|topic|feat|ft|featuring|band|music)\b", re.I)

# Named mixes and edits: "(Devonshire Mix)", "[Butch Vig Edit]", or Deezer's
# bracketless "Tum Hi Ho Bollywood Dance Mix". The heavy keyword list only knows
# the common ones ("club mix", "radio edit"). "Original Mix" and "Album Mix"
# are the release itself, so they pass.
_NAMED_MIX_RE = re.compile(r"\b(mix|edit|dub)\s*([)\]]|$)", re.I)
_CANONICAL_MIX_RE = re.compile(r"\b(original|album|main)\s+(mix|edit)\b", re.I)

# Two songs joined into one track: "One More Time / Aerodynamic".
_JOINED_TITLES_RE = re.compile(r"\S\s+/\s+\S")

# Where a title says who the song is by: a leading "Artist - " segment (or
# "Various - Artist - "), or "... by Artist".
_TITLE_SEPARATOR_RE = re.compile(r"\s+[-\u2013|:]\s+")


def score_track_against_filename(
    expected_artist: str,
    expected_title: str,
    filename: str,
    *,
    expected_album: str | None = None,
    candidate_duration_s: float | None = None,
    expected_duration_s: float | None = None,
    query: str | None = None,
) -> tuple[float, list[str]]:
    """Score a slskd-style path against expected artist/title/album.

    Returns (confidence 0.0-1.0, breakdown for logs).

    The filename should be the full slskd path (with backslashes or forward
    slashes); each path segment is scored independently for artist/album.
    """
    breakdown: list[str] = []

    if not filename:
        return 0.0, ["empty_filename"]

    raw_segments = split_path_segments(filename)
    segments_norm = [normalise_string(s) for s in raw_segments]
    segments_norm = [s for s in segments_norm if s]

    # Junk artist gate: reject "Various Artists" / "VA" / "Unknown" folders.
    # We check segments other than the basename itself, since a track called
    # "Unknown" is fine but a folder called "Various Artists" is not.
    for raw in raw_segments[:-1]:
        if is_junk_artist(raw):
            breakdown.append(f"junk_folder={raw!r}")
            return 0.0, breakdown

    # Title comes from the basename; track-number prefix, extension, and a
    # leading "Artist - " naming the expected artist stripped.
    artist_norm = clean_artist(expected_artist or "")
    basename = _strip_artist_prefix(_strip_track_number(_basename_no_ext(filename)), artist_norm)
    basename, _ = split_lyrics_rating(basename)
    candidate_title_norm = normalise_string(basename)
    candidate_title_clean = clean_title(basename)
    expected_title_clean = clean_title(expected_title or "")

    # ----- Artist score -----
    artist_score = 0.0
    if artist_norm:
        artist_score = _segment_match(artist_norm, segments_norm)
        # Penalise pure-similarity matches that didn't hit a word boundary,
        # since "muse" ≈ "museum" by ratio but is plainly wrong.
        if 0 < artist_score < 1.0:
            artist_score *= 0.7
    breakdown.append(f"artist={artist_score:.2f}")

    # ----- Title fast path: core string exact match -----
    expected_title_core = core_string(expected_title or "")
    candidate_title_core = core_string(basename)
    if (expected_title_core and candidate_title_core
            and expected_title_core == candidate_title_core
            and artist_score >= 0.75):
        confidence = CORE_TITLE_FAST_PATH + (artist_score * (1.0 - CORE_TITLE_FAST_PATH))
        breakdown.append(f"core_title_match→{confidence:.3f}")
        return confidence, breakdown

    # ----- Title score: SequenceMatcher with version-aware penalty -----
    title_score = similarity(expected_title_clean, candidate_title_clean)
    breakdown.append(f"title={title_score:.2f}")

    # ----- Duration score -----
    duration_score = duration_similarity(expected_duration_s, candidate_duration_s)
    breakdown.append(f"duration={duration_score:.2f}")

    # ----- Album score (optional) -----
    album_score = 0.0
    if expected_album:
        album_norm = normalise_string(expected_album)
        if album_norm:
            album_score = _segment_match(album_norm, segments_norm)
            breakdown.append(f"album={album_score:.2f}")

    confidence = (
        title_score * _W_TITLE
        + artist_score * _W_ARTIST
        + duration_score * _W_DURATION
        + album_score * _W_ALBUM
    )

    # Title hard gate. A great artist match should not prop up a candidate
    # for a different song; below the gate we scale confidence proportionally
    # to the title evidence so wrong-track results sink past every right-track
    # one regardless of how shiny the album folder looks.
    if title_score < TITLE_GATE_THRESHOLD:
        confidence *= (title_score / TITLE_GATE_THRESHOLD) if TITLE_GATE_THRESHOLD else 0.0
        breakdown.append(f"title_gate×{title_score / TITLE_GATE_THRESHOLD:.2f}")

    # Wrong-version demotion: if the user did NOT ask for a variant but the
    # candidate filename clearly is one, knock it down. Demotes rather than
    # rejects so we still return a result if everything else is even worse.
    if not query_requests_variant(query or expected_title or ""):
        candidate_lower = candidate_title_norm
        if any(kw in candidate_lower for kw in _HEAVY_VERSION_KEYWORDS):
            confidence *= WRONG_VERSION_PENALTY
            breakdown.append(f"wrong_version×{WRONG_VERSION_PENALTY}")

    breakdown.append(f"final={confidence:.3f}")
    return confidence, breakdown


def _title_credits_artist(candidate_title: str, expected_artist_norm: str) -> bool:
    """Does the title say the song is by this artist, rather than just name them?"""
    if not expected_artist_norm:
        return False
    segments = _TITLE_SEPARATOR_RE.split(candidate_title)
    for segment in segments[:-1]:
        if expected_artist_norm in clean_artist(segment):
            return True
    by = re.search(r"\bby\s+(.+)$", candidate_title, re.I)
    return bool(by and clean_artist(by.group(1)).startswith(expected_artist_norm))


# What separates one credited act from the next.
_CREDIT_SEPARATOR_RE = re.compile(
    r"\s*[,;&+/\u00d7|()\[\]]\s*|\s+-\s+|\s+(?:and|x|vs\.?|with|pres\.?|presents|feat\.?|ft\.?|featuring)\s+", re.I)
# Words a channel adds to a name without becoming somebody else.
_BRANDING_WORDS = frozenset({
    "the", "official", "vevo", "topic", "music", "band", "channel", "tv", "records", "hd", "hq",
})
# Words an uploader adds to a title without naming another song.
_UPLOAD_WORDS = _BRANDING_WORDS | frozenset({
    "audio", "video", "lyric", "lyrics", "visualizer", "visualiser", "4k", "1080p", "720p", "full",
    "song", "version", "original", "album", "remaster", "remastered", "with", "by", "on", "screen",
    "explicit", "clean", "clip", "mp3", "mv", "m", "v", "new", "single",
})
_TITLE_BREAK_RE = re.compile(r"\s*[()\[\]{}|/:;~\"\u201c\u201d\u300c\u300d\u3010\u3011\u2018]\s*|\s*[-\u2013\u2014]+\s+|,\s+")
# A title in single quotes, as opposed to an apostrophe.
_QUOTED_RE = re.compile(r"(?<!\w)['\u2018]([^'\u2018\u2019]+)['\u2019](?!\w)")
_HASHTAG_RE = re.compile(r"\s#\w+")


def _artist_within(one: str, other: str) -> bool:
    """Is the shorter name a whole act in the longer credit?

    "BUNT." is in "BUNT. & JBS" and "BUNT. Official", but not in "Krass Bunt",
    who is somebody else with a longer name.
    """
    one_norm, other_norm = clean_artist(one), clean_artist(other)
    shorter, longer, longer_raw = (
        (one_norm, other_norm, other) if len(one_norm) <= len(other_norm) else (other_norm, one_norm, one))
    if not shorter:
        return False
    names = [n for n in map(normalise_string, _CREDIT_SEPARATOR_RE.split(longer_raw)) if n]
    wanted = [w for w in shorter.split() if w != "and"]
    wanted = [w for w in wanted if w not in _BRANDING_WORDS] or wanted
    for start in range(len(names)):
        every: list[str] = []
        telling: list[str] = []  # the same without "official" and friends
        for name in names[start:]:
            every += name.split()
            telling = [w for w in every if w not in _BRANDING_WORDS]
            if wanted in (every, telling):
                return True
            if len(telling) > len(wanted):
                break
    # "coldplayofficial" is the same channel with the space left out.
    before, found, after = longer.replace(" ", "").partition(shorter.replace(" ", ""))
    return bool(found) and before + after in _BRANDING_WORDS


def _title_within(expected_title: str, candidate_title: str, *artists: str) -> bool:
    """Is the expected title a phrase of its own in the longer candidate title?

    "Hello" is in "Adele - Hello (Official Video)" and "Adele Hello lyrics", but
    "Liebe" is only a word of "Ich Liebe Dich".
    """
    expected = clean_title(expected_title)
    if _has_cjk(expected):
        return True  # no spaces, so no telling where a word ends
    wanted = core_string(expected_title)
    candidate_title = _QUOTED_RE.sub(r"|\1|", _HASHTAG_RE.sub("", candidate_title))
    parts = [clean_title(part) for part in _TITLE_BREAK_RE.split(candidate_title) if part]
    cores = [core_string(part) for part in parts]
    for start in range(len(cores)):
        joined = ""
        for core in cores[start:]:
            joined += core
            if joined == wanted:
                return True
            if not wanted.startswith(joined):
                break
    known = _UPLOAD_WORDS.union(*(clean_artist(artist or "").split() for artist in artists))
    for part in parts:
        before, found, after = f" {part} ".partition(f" {expected} ")
        if found and all(word in known or word.isdigit() for word in (before + " " + after).split()):
            return True
    return False


def compute_match_confidence(
    expected_artist: str | None,
    expected_title: str | None,
    candidate_title: str,
    candidate_artist: str | None = None,
    *,
    candidate_duration_s: float | None = None,
    expected_duration_s: float | None = None,
    query: str | None = None,
    catalogue: bool = False,
) -> tuple[float, list[str]]:
    """Match confidence for flat-title sources (YouTube, Monochrome, etc).

    catalogue says the title is a store's official one (Tidal, Amazon, Deezer,
    JioSaavn), where "Weird Fishes / Arpeggi" is the song's real name rather
    than an uploader gluing two songs together, so a slash costs nothing.

    Unlike score_track_against_filename this does not split paths; the
    candidate_title is treated as a single string and candidate_artist as
    the channel/uploader. SequenceMatcher does the fuzzy heavy lifting and
    similarity() applies the version-aware penalty so a remix candidate
    cannot win against a plain-title query.

    Returns (confidence 0.0-1.0, breakdown for logs).
    """
    breakdown: list[str] = []

    if not (expected_title or expected_artist):
        # Nothing to match against; punt with a neutral confidence.
        return 0.5, ["no_query_info"]

    if candidate_artist and is_junk_artist(candidate_artist):
        breakdown.append("junk_artist")
        return 0.0, breakdown

    expected_title, _ = split_lyrics_rating(expected_title or "")
    candidate_title, _ = split_lyrics_rating(candidate_title or "")
    expected_title_clean = clean_title(expected_title)
    candidate_title_clean = clean_title(candidate_title)
    expected_artist_norm = clean_artist(expected_artist or "")

    # Every form of the candidate worth comparing against the expected title.
    # "Artist - Title" uploads whose artist half carries a feat credit
    # ("Beyoncé featuring Jack White - Don't Hurt Yourself") put the real title
    # after the separator, and comparing the whole credit against the title
    # scored that upload 0.24. The part after the first separator is the title.
    title_variants = [candidate_title_clean]
    if " - " in (candidate_title or ""):
        tail = clean_title((candidate_title or "").split(" - ", 1)[1])
        if tail and tail not in title_variants:
            title_variants.append(tail)

    # YouTube titles routinely look like "Artist - Title (Official Video)";
    # strip the leading artist clause when present so the title comparison
    # actually compares titles.
    if expected_artist_norm and candidate_title_clean:
        prefix = f"{expected_artist_norm} "
        if candidate_title_clean.startswith(prefix):
            stripped = candidate_title_clean[len(prefix):].strip()
            if stripped and stripped not in title_variants:
                title_variants.insert(0, stripped)

    # Core title fast path: alphanumeric exact match.
    expected_core = core_string(expected_title or "")
    variant_cores = [core_string(variant) for variant in title_variants]

    contains_title = len(expected_core) >= 4 and any(expected_core in core for core in variant_cores)
    if expected_core and expected_core in variant_cores:
        title_score = 1.0
    elif (
        contains_title
        and _title_within(expected_title, candidate_title, expected_artist, candidate_artist)
    ):
        # Expected title is a phrase of its own in a longer candidate title
        # (typical "Artist - Title (Official Audio)" shape).
        title_score = 0.92
    else:
        title_score = max(
            similarity(expected_title_clean, variant) for variant in title_variants
        )
    breakdown.append(f"title={title_score:.2f}")

    # Artist scoring; "X - Topic" style auto-channels get the suffix stripped
    # before comparison since the suffix is YouTube branding, not part of
    # the artist name.
    if expected_artist_norm:
        candidate_artist_norm = clean_artist(candidate_artist or "")
        # Strip YouTube-specific channel suffixes ("Topic", "VEVO") that
        # are branding rather than part of the artist name.
        if candidate_artist_norm.endswith(" topic"):
            candidate_artist_norm = candidate_artist_norm[:-len(" topic")].strip()
        if candidate_artist_norm.endswith("vevo"):
            candidate_artist_norm = candidate_artist_norm[:-4].strip()

        # Squashed comparisons handle "BritneySpearsVEVO" vs "Britney Spears"
        # where normalisation removes the space-camelCase boundary.
        expected_squashed = expected_artist_norm.replace(" ", "")
        candidate_squashed = candidate_artist_norm.replace(" ", "")

        qualified = _ARTIST_QUALIFIER_RE.match((candidate_artist or "").strip())

        if not candidate_artist_norm:
            artist_score = 0.0
        elif candidate_artist_norm == expected_artist_norm:
            artist_score = 1.0
        elif expected_squashed and expected_squashed == candidate_squashed:
            artist_score = 1.0
        elif (qualified
                and clean_artist(qualified.group(1)) == expected_artist_norm
                and not _ARTIST_BRANDING_RE.search(qualified.group(2))):
            # Same name, different act. Treated as no match at all, because
            # "nearly the right band" is still the wrong band.
            artist_score = 0.0
            breakdown.append("artist_namesake")
        elif _artist_within(expected_artist or "", candidate_artist or ""):
            artist_score = 0.95
        else:
            sim = similarity(expected_artist_norm, candidate_artist_norm)
            # Artist credited in the candidate title also counts; YouTube
            # uploaders often park the artist in the title rather than the
            # channel ("Various - Artist - Title"). Credited, not merely
            # mentioned: "Sample a Song (Parody of Daft Punk One More Time)"
            # names Daft Punk without being by them.
            if _title_credits_artist(candidate_title or "", expected_artist_norm):
                artist_score = max(sim, 0.95)
            elif " - " in (candidate_title or ""):
                # "Artist - Title" posted by somebody else: compare the
                # artist half of the title too, so a typo there ("Kraftwork")
                # still gets credit the uploader's name never could.
                title_artist = clean_artist(candidate_title.split(" - ", 1)[0])
                artist_score = max(sim, similarity(expected_artist_norm, title_artist))
            else:
                artist_score = sim
        breakdown.append(f"artist={artist_score:.2f}")
    else:
        artist_score = 0.5

    duration_score = duration_similarity(expected_duration_s, candidate_duration_s)

    confidence = (
        title_score * 0.55
        + artist_score * 0.30
        + duration_score * 0.15
    )

    # Title hard gate: a strong artist or duration match should not save a
    # candidate that is clearly a different song. Wrong title is the loudest
    # possible "this is not the song you wanted" signal.
    if title_score < TITLE_GATE_THRESHOLD:
        confidence *= (title_score / TITLE_GATE_THRESHOLD) if TITLE_GATE_THRESHOLD else 0.0
        breakdown.append(f"title_gate×{title_score / TITLE_GATE_THRESHOLD:.2f}")

    # Artist hard gate, the same idea: the right title by the wrong artist is a
    # cover or a namesake, and a lossless cover is still not the song. Only
    # when we know who the candidate is; an unknown artist is not a wrong one.
    candidate_artist_known = bool(expected_artist_norm and clean_artist(candidate_artist or ""))
    if candidate_artist_known and artist_score < ARTIST_GATE_THRESHOLD:
        confidence *= artist_score / ARTIST_GATE_THRESHOLD
        breakdown.append(f"artist_gate×{artist_score / ARTIST_GATE_THRESHOLD:.2f}")

    # Wrong-version demotion: only when query is plain and similarity()
    # didn't already catch the version suffix structurally.
    plain_query = not query_requests_variant(query or expected_title or "")
    if plain_query and (title_score >= 0.6 or contains_title):
        # similarity() already scored remix/live cases low; this branch
        # catches cases where the version word sits in a position
        # similarity() did not detect (e.g. infix, or the candidate title
        # starts with the artist).
        heavy = any(kw in candidate_title_clean for kw in _HEAVY_VERSION_KEYWORDS)
        named_mix = bool(_NAMED_MIX_RE.search(candidate_title or "")
                         and not _CANONICAL_MIX_RE.search(candidate_title or ""))
        joined = not catalogue and bool(_JOINED_TITLES_RE.search(candidate_title or ""))
        if heavy or named_mix or joined:
            if (not any(kw in expected_title_clean for kw in _HEAVY_VERSION_KEYWORDS)
                    and not _NAMED_MIX_RE.search(expected_title or "")
                    and not _JOINED_TITLES_RE.search(expected_title or "")):
                confidence *= WRONG_VERSION_PENALTY
                breakdown.append(f"wrong_version×{WRONG_VERSION_PENALTY}")

    breakdown.append(f"final={confidence:.3f}")
    return confidence, breakdown


def parse_query(query: str) -> tuple[str, str]:
    """Best-effort split of "Artist - Title" queries.

    Returns (artist, title); falls back to ("", query) when no separator.
    """
    if not query:
        return "", ""
    for sep in (" - ", " – ", " | "):
        if sep in query:
            artist, title = query.split(sep, 1)
            return artist.strip(), title.strip()
    return "", query.strip()
