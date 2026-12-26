"""Songs like this one: pick and order owned tracks that sound like a seed.

Two halves, both called from Codex's mix code (library/similar_mixes.py and
library/similar_mix_acquisition.py), with return shapes that are fixed:

- owned_mix(): local only, no network, fast. Scores every owned track against
  the seed, applies the mix rules, and orders the picks as a journey.
- new_candidates(): the background job's half. Apple Music's similar
  artists and top songs, and optional ListenBrainz related artists, with previews measured within a budget and
  scored by the same scorer.

How a track is scored against the seed. Each signal gives a strength from 0
(nothing alike) to 1 (as alike as it gets) and a confidence:

- sound: cosine of the Discogs-EffNet fingerprints (track_sound.embedding, the
  full 1,280 values, centred on the library's mean so "it is music" stops
  counting as a likeness). The design's 128-value PCA copy is skipped for now:
  pure Python handles the pilot's few hundred vectors in milliseconds, but a
  whole library costs about half a second a press on a desktop, more on a Pi.
- mood: the mood heads, a curated set of MTG-Jamendo themes, and the two dials
  (calm to intense, sad to happy).
- genre: shared genre tags and top Discogs styles, each weighted by how rare it
  is in this library (IDF), so a shared "trip hop" is worth far more than a
  shared "rock".
- energy: loudness and onset rate.
- tempo: folded into one octave, so 70 and 140 BPM are the same pulse, and
  weighted by how sure the tempo estimate was.

Missing signals drop out and the weights renormalise. Confidence is the share
of the full weight a track could be judged on, so a track known only by its
genre tag is ranked on that tag, with low confidence, and a confident sound
match beats a lucky tag match. Listening history never adds to the score: it
only breaks near-ties (prefer what was not played lately), and the
"underplayed" preset favours what has hardly been played, within the same floor
and artist rules.

The design lives in ~/.agent-room/AM-ABUF-design.md (Part B, sections 5 to 7).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from core.constants import LISTENBRAINZ_API_URL, MUSIC_DIR
from core.settings import get_private_account_settings, get_setting
from library import library_index

# At most this many tracks by one artist in a mix, the seed included.
MAX_PER_ARTIST = 2

# ── Starting weights ──────────────────────────────────────────────────────
# From the design (Part B, section 5). They are a first guess, to be tuned on
# Karl's labelled seeds with library/songs_like_eval.py; do not trust them
# until then.
W_SOUND = 0.40      # fingerprint closeness
W_MOOD = 0.20       # mood heads, themes, and the two dials
W_GENRE = 0.15      # shared genres and styles, weighted by rarity
W_ENERGY = 0.10     # loudness and onset rate
W_TEMPO = 0.10      # octave-folded tempo, scaled by its confidence
W_POSITION = 0.05   # how high Apple's suggestions put it (new tracks only)
_WEIGHTS = {"sound": W_SOUND, "mood": W_MOOD, "genre": W_GENRE,
            "energy": W_ENERGY, "tempo": W_TEMPO, "position": W_POSITION}
_OWNED_TOTAL = W_SOUND + W_MOOD + W_GENRE + W_ENERGY + W_TEMPO
_NEW_TOTAL = _OWNED_TOTAL + W_POSITION

# How the journey judges a step from one track to the next (Part B, section 6).
JOURNEY_SOUND = 0.50
JOURNEY_TEMPO = 0.20
JOURNEY_ENERGY = 0.15
JOURNEY_DIALS = 0.15

# Scales: the difference at which a signal counts as "nothing alike".
SOUND_FULL_MATCH = 0.60     # centred cosine at or above this is a perfect 1
MOOD_SPAN = 0.50            # mean head difference
DIAL_SPAN = 0.50            # mean dial difference
LOUDNESS_SPAN = 10.0        # dB
ONSET_SPAN = 3.0            # onsets a second
TEMPO_TOLERANCE = math.log2(1.12)   # 12% apart, after octave folding, is no match
TAG_TEMPO_CONF = 0.5        # a BPM tag is somebody's typing, not a measurement

# A track's rank blends its score with this prior by its confidence, so a
# well-evidenced middling match and a barely-evidenced perfect one meet fairly.
RANK_PRIOR = 0.45
# Below this confidence a candidate has nothing to be judged on.
MIN_EVIDENCE = 0.10
# The seed-closeness floor (Codex's rule): a candidate whose score falls
# below it never gets in, however well it would flow. A track known only by
# its tags is held to the lower bar, which slides up to the full one with evidence.
SEED_FLOOR = 0.45
SEED_FLOOR_TAGS = 0.25

# Listening history: a capped tie-break. A play within RECENT_DAYS costs at
# most HISTORY_TIEBREAK of rank, so it can only reorder near-equal matches.
HISTORY_TIEBREAK = 0.02
RECENT_DAYS = 30
# The underplayed preset: few or no plays in 90 days lift a track this much.
UNDERPLAYED_WEIGHT = 0.10

# "Why this?" chips: only for a signal that is both strong and sure of itself.
REASON_MIN_STRENGTH = 0.75
REASON_MIN_CONF = 0.6   # above TAG_TEMPO_CONF: a typed-in BPM tag never earns a chip
RARE_TERM_IDF = math.log(4) + 1.0   # a genre on at most about a quarter of the library (IDF is smoothed +1)
MAX_REASONS = 3

MIN_SECONDS = 90.0
# Takes of a song that only get in when the seed is one too.
_GATED_TAKES = ("live", "remix", "instrumental")
_LIVE_ALBUM_RE = re.compile(
    r"\b(?:live (?:at|in|from|on)|in concert|unplugged)\b|[\(\[]live[\)\]]", re.IGNORECASE)

# Head scores that describe mood. The engine reports each as P(positive label).
_MOOD_HEADS = ("mood_happy", "mood_sad", "mood_aggressive", "mood_relaxed", "mood_party",
               "mood_acoustic", "mood_electronic", "danceability", "voice_instrumental")
# The MTG-Jamendo themes worth keeping (use cases like "advertising" are not moods).
_THEMES = ("dark", "melancholic", "dream", "groovy", "energetic", "epic", "uplifting",
           "romantic", "calm", "sad", "happy", "emotional", "relaxing", "heavy", "deep",
           "soft", "powerful", "upbeat")
_THEME_WORDS = {"dream": "dreamy", "relaxing": "relaxed"}
# Styles from the engine's top five, kept when at least this sure (the top one always).
STYLE_MIN_SCORE = 0.15
# Discogs' top-level genres: they count towards a match, but "shares folk,
# world, & country" is not a reason anyone would recognise.
_DISCOGS_GENRES = frozenset({
    "blues", "brass & military", "children's", "classical", "electronic", "folk, world, & country",
    "funk / soul", "hip hop", "jazz", "latin", "non music", "pop", "reggae", "rock", "stage & screen",
})

_EMBEDDING_BYTES = 1280 * 2


def _music_root(user_id: str | None) -> str:
    return str(Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id)))


def _stable_order(seed_rel_path: str, rel: str) -> str:
    return hashlib.blake2s(f"{seed_rel_path}\0{rel}".encode(), digest_size=8).hexdigest()


def _clamp(value: float) -> float:
    return 0.0 if value < 0.0 else 1.0 if value > 1.0 else value


def _track(row: dict, reasons: list[str], confidence: float) -> dict:
    """An indexed row in the player's track shape, plus why it was picked."""
    track = {
        "path": row["relative_path"],
        "artist": row.get("artist") or "",
        "title": row.get("title") or "",
        "album": row.get("album") or "",
        "duration": float(row.get("duration") or 0.0),
        "codec": row.get("codec") or "",
        "bitrate_kbps": row.get("bitrate_kbps"),
        "rev": library_index.track_rev(row.get("size_bytes"), row.get("mtime_ns")),
    }
    track["reasons"] = reasons
    track["confidence"] = round(confidence, 2)
    return track


# =============================================================================
# Who is who
# =============================================================================

def _artist_key(artist: str | None, given: str | None = None) -> str:
    """The identity the artist cap counts by: the index's, as Codex's top-ups use."""
    if given:
        return given
    key = library_index._tag_keys(artist, "x")[0]
    return key or (artist or "").casefold()


def _song(title: str | None) -> tuple[str, tuple[str, ...]]:
    from library.made_for_you import _song_key
    return _song_key(title or "")


def _takes(title: str | None, album: str | None) -> set[str]:
    takes = set(_song(title)[1])
    if album and _LIVE_ALBUM_RE.search(album):
        takes.add("live")
    return takes


def _gated(takes: set[str], seed_takes: set[str]) -> bool:
    """A live, remix, or instrumental take the seed gives no licence for."""
    return any(take in takes and take not in seed_takes for take in _GATED_TAKES)


# =============================================================================
# What each track sounds like
# =============================================================================

def _fold_tempo(bpm) -> float | None:
    try:
        bpm = float(bpm)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(bpm) or bpm <= 0:
        return None
    while bpm < 70.0:
        bpm *= 2
    while bpm >= 140.0:
        bpm /= 2
    return bpm


def _norm_term(term: str) -> str:
    return " ".join(term.replace("-", " ").replace("_", " ").lower().split())


@lru_cache(maxsize=65536)
def _tag_terms(genre: str | None) -> frozenset[str]:
    return frozenset(_norm_term(t) for t in library_index.genre_terms(genre) if _norm_term(t))


def _style_terms(styles) -> set[str]:
    """Discogs "Electronic---Trip Hop" as {"trip hop", "electronic"}, for the sure ones."""
    terms: set[str] = set()
    for i, entry in enumerate(styles or []):
        try:
            name, score = entry[0], float(entry[1])
        except (TypeError, ValueError, IndexError):
            continue
        if i and score < STYLE_MIN_SCORE:
            continue
        for part in str(name).split("---"):
            if _norm_term(part):
                terms.add(_norm_term(part))
    return terms


def sound_features(row: dict) -> dict:
    """A track_sound or preview_sound row as the scorer's features.

    `row` carries status, tempo, tempo_conf, loudness, onset_rate, intensity,
    mood, heads_json, and embedding (float16 bytes). Anything missing or odd is
    simply left out, and the signal it fed drops out of the score.
    """
    feat: dict = {"status": row.get("status")}
    tempo = _fold_tempo(row.get("tempo"))
    if tempo:
        feat["tempo"] = tempo
        feat["tempo_conf"] = _clamp(float(row.get("tempo_conf") or 0.0))
    for key in ("loudness", "onset_rate"):
        if isinstance(row.get(key), (int, float)):
            feat[key] = float(row[key])
    if row.get("status") != "ok":
        return feat
    for key in ("intensity", "mood"):
        if isinstance(row.get(key), (int, float)):
            feat[key] = float(row[key])
    try:
        heads = json.loads(row.get("heads_json") or "{}")
    except ValueError:
        heads = {}
    if isinstance(heads, dict):
        moods = {k: float(heads[k]) for k in _MOOD_HEADS if isinstance(heads.get(k), (int, float))}
        if moods:
            feat["moods"] = moods
        theme = heads.get("moodtheme") if isinstance(heads.get("moodtheme"), dict) else {}
        kept = {k: float(theme[k]) for k in _THEMES if isinstance(theme.get(k), (int, float)) and theme[k] > 0}
        total = sum(kept.values())
        if total > 0:
            feat["themes"] = {k: v / total for k, v in kept.items()}
        styles = _style_terms(heads.get("styles"))
        if styles:
            feat["styles"] = styles
    blob = row.get("embedding")
    if isinstance(blob, (bytes, bytearray, memoryview)) and len(blob) == _EMBEDDING_BYTES:
        vector = memoryview(bytes(blob)).cast("e")
        vv = math.sumprod(vector, vector)
        if vv > 0:
            feat["emb"] = vector
            feat["vv"] = vv
    return feat


# ── The analysis, cached ────────────────────────────────────────────────

_sound_lock = threading.Lock()
_sound_cache: dict[str, dict] = {}
# Refit the library mean (a full reload) once the analysed count has grown by this much.
_MEAN_REFIT_GROWTH = 1.25
_MEAN_SAMPLE = 500


def _engine_version() -> str:
    from library.sound_analysis import SOUND_ENGINE_VERSION
    return SOUND_ENGINE_VERSION


_SOUND_ROW_KEYS = ("relative_path", "size_bytes", "mtime_ns", "status", "tempo", "tempo_conf",
                   "loudness", "onset_rate", "intensity", "mood", "heads_json", "embedding", "analysed_at")


def _read_sound(conn, root: str, version: str, since: str | None) -> list[dict]:
    query = ("SELECT relative_path, size_bytes, mtime_ns, status, tempo, tempo_conf, loudness, "
             "onset_rate, intensity, mood, heads_json, embedding, analysed_at FROM track_sound "
             "WHERE root_path = ? AND analyser_version = ? AND status IN ('ok', 'basic')")
    params: tuple = (root, version)
    if since is not None:
        query += " AND analysed_at >= ?"
        params += (since,)
    return [dict(zip(_SOUND_ROW_KEYS, row)) for row in conn.execute(query, params).fetchall()]


def _centre(cache: dict) -> None:
    """Fit the library mean from a sample, then each track's terms against it."""
    vectors = [entry[2]["emb"] for entry in cache["tracks"].values() if "emb" in entry[2]]
    if not vectors:
        cache["mean"], cache["mm"], cache["mean_n"] = None, 0.0, 0
        return
    step = max(1, len(vectors) // _MEAN_SAMPLE)
    sample = vectors[::step]
    mean = [sum(column) / len(sample) for column in zip(*sample)]
    cache["mean"], cache["mm"], cache["mean_n"] = mean, math.sumprod(mean, mean), len(vectors)
    for entry in cache["tracks"].values():
        _centre_one(cache, entry[2])


def _centre_one(cache: dict, feat: dict) -> None:
    mean = cache.get("mean")
    if "emb" not in feat or mean is None:
        return
    vm = math.sumprod(feat["emb"], mean)
    feat["vm"] = vm
    feat["cn"] = math.sqrt(max(feat["vv"] - 2 * vm + cache["mm"], 1e-12))


def _sound_library(root: str) -> dict:
    """{"tracks": {rel: (size, mtime, features)}, "mean": [...] or None}, cached.

    The revision is the row count, the newest analysed_at, and the sum of the
    file stamps (a restamped retag changes that and nothing else). New
    analyses are added incrementally against the current mean; anything else
    reloads the lot. Empty when the table is missing or the index is busy.
    """
    empty = {"tracks": {}, "mean": None, "mm": 0.0}
    try:
        version = _engine_version()
        with library_index.index_conn(read_only=True, wait_ms=library_index.PLAYER_WAIT_MS) as conn:
            revision = tuple(conn.execute(
                "SELECT COUNT(*), MAX(analysed_at), TOTAL(mtime_ns) FROM track_sound "
                "WHERE root_path = ? AND analyser_version = ?", (root, version),
            ).fetchone())
            with _sound_lock:
                cached = _sound_cache.get(root)
                if cached and cached["revision"] == revision and cached["version"] == version:
                    return cached
                incremental = bool(
                    cached and cached["version"] == version and revision[0] > cached["revision"][0]
                    and revision[0] <= max(cached["fitted_rows"], 1) * _MEAN_REFIT_GROWTH
                    and cached["revision"][1] is not None
                )
                rows = _read_sound(conn, root, version, cached["revision"][1] if incremental else None)
                if incremental:
                    cache = cached
                else:
                    cache = {"tracks": {}, "mean": None, "mm": 0.0, "mean_n": 0, "version": version}
                for row in rows:
                    cache["tracks"][row["relative_path"]] = (row["size_bytes"], row["mtime_ns"], sound_features(row))
                if incremental:
                    for row in rows:
                        _centre_one(cache, cache["tracks"][row["relative_path"]][2])
                else:
                    _centre(cache)
                    cache["fitted_rows"] = revision[0]
                cache["revision"] = revision
                _sound_cache[root] = cache
                return cache
    except sqlite3.Error:
        return empty  # no analysis yet (the table appears with the first pass), or a busy index
    except Exception as exc:
        print(f"Songs like this one: no sound analysis to rank on ({type(exc).__name__}: {exc})")
        return empty


# =============================================================================
# Comparing two tracks
# =============================================================================

def _cosine(a: dict, b: dict, mean_mm: float) -> float | None:
    """Centred cosine of two fingerprints, or None when either is missing."""
    if "cn" not in a or "cn" not in b:
        return None
    dot = math.sumprod(a["emb"], b["emb"]) - a["vm"] - b["vm"] + mean_mm
    return dot / (a["cn"] * b["cn"])


def _mood_sim(a: dict, b: dict) -> float | None:
    parts = []
    if "moods" in a and "moods" in b:
        shared = a["moods"].keys() & b["moods"].keys()
        if shared:
            mad = sum(abs(a["moods"][k] - b["moods"][k]) for k in shared) / len(shared)
            parts.append(_clamp(1 - mad / MOOD_SPAN))
    if "themes" in a and "themes" in b:
        parts.append(sum(min(v, b["themes"].get(k, 0.0)) for k, v in a["themes"].items()))
    dials = _dial_distance(a, b)
    if dials is not None:
        parts.append(_clamp(1 - dials / DIAL_SPAN))
    return sum(parts) / len(parts) if parts else None


def _dial_distance(a: dict, b: dict) -> float | None:
    diffs = [abs(a[k] - b[k]) for k in ("intensity", "mood") if k in a and k in b]
    return sum(diffs) / len(diffs) if diffs else None


def _energy_sim(a: dict, b: dict) -> float | None:
    parts = []
    if "loudness" in a and "loudness" in b:
        parts.append(abs(a["loudness"] - b["loudness"]) / LOUDNESS_SPAN)
    if "onset_rate" in a and "onset_rate" in b:
        parts.append(abs(a["onset_rate"] - b["onset_rate"]) / ONSET_SPAN)
    return _clamp(1 - sum(parts) / len(parts)) if parts else None


def _tempo_gap(a: dict, b: dict) -> tuple[float, float] | None:
    """Octave-folded distance (in octaves, 0 to 0.5) and how sure we are of it."""
    if "tempo" not in a or "tempo" not in b:
        return None
    gap = abs(math.log2(a["tempo"] / b["tempo"])) % 1.0
    return min(gap, 1.0 - gap), min(a.get("tempo_conf", 0.0), b.get("tempo_conf", 0.0))


def _genre_sim(a: set, b: set, idf: dict) -> float | None:
    """Shared rarity over the geometric mean of each side's total rarity.

    Weighted by IDF itself rather than its square, so a seed tagged with ten
    MusicBrainz genres is not held to sharing its most obscure one ("illbient")
    before a plain "trip hop; downtempo" track counts as close.
    """
    if not a or not b:
        return None
    na = sum(idf.get(t, 0.0) for t in a)
    nb = sum(idf.get(t, 0.0) for t in b)
    if na <= 0 or nb <= 0:
        return 0.0
    return sum(idf.get(t, 0.0) for t in a & b) / math.sqrt(na * nb)


def _compare(seed: dict, cand: dict, ctx: dict) -> dict[str, tuple[float, float]]:
    """Every signal the two tracks share, as {name: (strength, confidence)}."""
    parts: dict[str, tuple[float, float]] = {}
    cos = _cosine(seed, cand, ctx["mm"])
    if cos is not None:
        parts["sound"] = (_clamp(cos / SOUND_FULL_MATCH), 1.0)
    mood = _mood_sim(seed, cand)
    if mood is not None:
        parts["mood"] = (mood, 1.0)
    genre = _genre_sim(seed.get("terms") or set(), cand.get("terms") or set(), ctx["idf"])
    if genre is not None:
        parts["genre"] = (genre, 1.0)
    energy = _energy_sim(seed, cand)
    if energy is not None:
        parts["energy"] = (energy, 1.0)
    tempo = _tempo_gap(seed, cand)
    if tempo is not None and tempo[1] > 0:
        parts["tempo"] = (_clamp(1 - tempo[0] / TEMPO_TOLERANCE), tempo[1])
    return parts


def _blend(parts: dict[str, tuple[float, float]], total: float) -> tuple[float, float, float]:
    """(score, confidence, rank) from the shared signals, weights renormalised."""
    weight = sum(_WEIGHTS[name] * conf for name, (_, conf) in parts.items())
    if weight <= 0:
        return 0.0, 0.0, RANK_PRIOR * 0.5
    score = sum(_WEIGHTS[name] * conf * s for name, (s, conf) in parts.items()) / weight
    confidence = min(1.0, weight / total)
    return score, confidence, confidence * score + (1 - confidence) * RANK_PRIOR


def _step(a: dict, b: dict, ctx: dict) -> float | None:
    """How big a jump it is from track a to track b, 0 to 1, or None if unknowable."""
    parts = []
    cos = _cosine(a, b, ctx["mm"])
    if cos is not None:
        parts.append((JOURNEY_SOUND, 1 - _clamp(cos / SOUND_FULL_MATCH)))
    tempo = _tempo_gap(a, b)
    if tempo is not None and tempo[1] > 0:
        parts.append((JOURNEY_TEMPO * tempo[1], _clamp(tempo[0] / TEMPO_TOLERANCE)))
    energy = _energy_sim(a, b)
    if energy is not None:
        parts.append((JOURNEY_ENERGY, 1 - energy))
    dials = _dial_distance(a, b)
    if dials is not None:
        parts.append((JOURNEY_DIALS, _clamp(dials / DIAL_SPAN)))
    weight = sum(w for w, _ in parts)
    return sum(w * d for w, d in parts) / weight if weight > 0 else None


# ── Why this? ────────────────────────────────────────────────────────────

def _mood_words(seed: dict, cand: dict) -> list[str]:
    words = []
    if "themes" in seed and "themes" in cand:
        seed_top = sorted(seed["themes"], key=seed["themes"].get, reverse=True)[:4]
        cand_top = sorted(cand["themes"], key=cand["themes"].get, reverse=True)[:3]
        words += [_THEME_WORDS.get(k, k) for k in cand_top if k in seed_top][:2]
    for head, word in (("mood_acoustic", "acoustic"), ("mood_electronic", "electronic")):
        if len(words) < 2 and seed.get("moods", {}).get(head, 0) >= 0.6 and cand.get("moods", {}).get(head, 0) >= 0.6:
            words.append(word)
    return words[:2]


def _reasons(seed: dict, cand: dict, parts: dict, ctx: dict) -> list[str]:
    """One to three plain-English chips from the strongest sure signals, or none."""
    ranked = sorted(parts.items(), key=lambda item: _WEIGHTS[item[0]] * item[1][0] * item[1][1], reverse=True)
    chips: list[str] = []
    for name, (strength, conf) in ranked:
        if strength < REASON_MIN_STRENGTH or conf < REASON_MIN_CONF:
            continue
        chip = None
        if name == "sound":
            chip = "sounds close"
        elif name == "mood":
            words = _mood_words(seed, cand)
            chip = ", ".join(words) if words else None
        elif name == "genre":
            shared = (seed.get("terms") or set()) & (cand.get("terms") or set()) - _DISCOGS_GENRES
            rare = max(shared, key=lambda t: ctx["idf"].get(t, 0.0), default=None)
            if rare and ctx["idf"].get(rare, 0.0) >= RARE_TERM_IDF:
                chip = f"shares {rare}"
        elif name == "tempo":
            chip = f"about {round(cand['tempo'])} BPM"
        elif name == "energy":
            chip = "similar energy"
        if chip:
            chips.append(chip)
    return chips[:MAX_REASONS]


# =============================================================================
# The library, ready to rank
# =============================================================================

def _context(root: str, rows: list[dict]) -> dict:
    """Features for every indexed track, plus the library-wide numbers the scorer needs."""
    sound = _sound_library(root)
    tracks = sound["tracks"]
    feats: dict[str, dict] = {}
    df: dict[str, int] = {}
    with_terms = 0
    for row in rows:
        rel = row["relative_path"]
        stored = tracks.get(rel)
        # The analysis counts only while the file is the one that was analysed.
        if stored and stored[0] == row.get("size_bytes") and stored[1] == row.get("mtime_ns"):
            feat = dict(stored[2])
        else:
            feat = {}
            tempo = _fold_tempo(row.get("bpm_tag"))
            if tempo:
                feat["tempo"], feat["tempo_conf"] = tempo, TAG_TEMPO_CONF
        terms = set(_tag_terms(row.get("genre"))) | feat.get("styles", set())
        if terms:
            feat["terms"] = terms
            with_terms += 1
            for term in terms:
                df[term] = df.get(term, 0) + 1
        feats[rel] = feat
    # Smoothed (+1), so a genre on every tagged track still counts for a little:
    # a library that is all trip hop has trip hop in common, not nothing.
    idf = {term: math.log((with_terms + 1) / (count + 1)) + 1.0 for term, count in df.items()}
    return {"feats": feats, "idf": idf, "mm": sound.get("mm", 0.0)}


def _signals(feat: dict) -> str:
    if feat.get("status") == "ok":
        return "full"
    if feat.get("status") == "basic":
        return "basic"
    return "tags"


def _listen_stats(user_id: str | None) -> dict:
    try:
        from library import play_history
        return play_history.listen_stats(user_id)
    except Exception:
        return {}


def _dismissed(user_id: str | None) -> tuple[set, set]:
    try:
        from library import made_for_you
        return made_for_you.dismissed(user_id)
    except Exception:
        return set(), set()


def _dismissal_keys(artist: str, title: str) -> tuple[str, str]:
    from library.made_for_you import dismissal_keys
    return dismissal_keys(artist, title)


def _days_since(stamp: str | None, now: datetime) -> float | None:
    if not stamp:
        return None
    try:
        when = datetime.strptime(stamp[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return max(0.0, (now - when).total_seconds() / 86400)


def _history_listen_key(row: dict):
    from library.play_history import listen_key
    return listen_key(row["relative_path"], row.get("artist"), row.get("title"))


def _floor(confidence: float) -> float:
    """The seed-closeness floor for a track judged on this much of the evidence.

    Full evidence must clear SEED_FLOOR. A track known only by its tags is held
    to the lower SEED_FLOOR_TAGS, because a shared rare genre is good evidence
    of likeness and a middling score from one signal is weak evidence of
    unlikeness.
    """
    return SEED_FLOOR_TAGS + (SEED_FLOOR - SEED_FLOOR_TAGS) * confidence


def _eligible(c: dict, ctx: dict) -> bool:
    """The rules that need a track's title and album read (no near-copy of the
    seed, no live or remix take it gives no licence for, no dismissed track).
    Checked only for tracks that might be picked: reading twenty thousand
    titles is most of the cost of a press."""
    if "eligible" in c:
        return c["eligible"]
    rules = ctx["rules"]
    row = c["row"]
    c["song"] = _song(row.get("title"))[0]
    ok = not (c["artist"] == rules["seed_artist"] and c["song"] and c["song"] == rules["seed_song"])
    ok = ok and not _gated(_takes(row.get("title"), row.get("album")), rules["seed_takes"])
    if ok and rules["blocked_tracks"]:
        ok = _dismissal_keys(row.get("artist") or "", row.get("title") or "") not in rules["blocked_tracks"]
    c["eligible"] = ok
    return ok


def _rank_owned(user_id: str | None, seed_rel_path: str, preset: str = "similar", *, floor: bool = True):
    """Score every owned track against the seed, best first.

    Returns None when the seed is not indexed, otherwise (seed row, seed
    features, ctx, ranked candidates, evidenced). Each candidate is a dict with
    row, feat, parts, score, confidence, rank, passes (clears the floor), and
    order (the rank after the history tie-break or the underplayed lift).
    `evidenced` is False when the seed has nothing to compare by, in which case
    the order is one more by the same artist, then a stable shuffle.

    The rules that read titles are left to _eligible(candidate, ctx), so the
    caller pays for them only on the tracks it actually considers. floor=False
    keeps the candidates that fail the floor too (the eval CLI labels some).
    """
    root = _music_root(user_id)
    rows = library_index.indexed_files(root)
    if not rows:
        return None
    by_path = {row["relative_path"]: row for row in rows if row.get("relative_path")}
    seed = by_path.get(seed_rel_path)
    if seed is None:
        return None
    ctx = _context(root, list(by_path.values()))
    seed_feat = ctx["feats"][seed_rel_path]
    seed_artist = _artist_key(seed.get("artist"), seed.get("artist_key"))
    blocked_artists, blocked_tracks = _dismissed(user_id)
    ctx["rules"] = {
        "seed_artist": seed_artist, "seed_song": _song(seed.get("title"))[0],
        "seed_takes": _takes(seed.get("title"), seed.get("album")), "blocked_tracks": blocked_tracks,
    }

    candidates = []
    for rel, row in by_path.items():
        if rel == seed_rel_path or not row.get("title") or (row.get("size_bytes") or 0) <= 0:
            continue
        if 0 < float(row.get("duration") or 0.0) < MIN_SECONDS:
            continue
        artist = _artist_key(row.get("artist"), row.get("artist_key"))
        if artist in blocked_artists:
            continue
        feat = ctx["feats"][rel]
        parts = _compare(seed_feat, feat, ctx)
        score, confidence, rank = _blend(parts, _OWNED_TOTAL)
        candidates.append({"row": row, "feat": feat, "parts": parts, "score": score,
                           "confidence": confidence, "rank": rank, "artist": artist, "order": rank})

    evidenced = any(c["confidence"] >= MIN_EVIDENCE for c in candidates)
    if not evidenced:
        # Nothing to go on: one more by the same artist, then a stable shuffle.
        for c in candidates:
            c["passes"] = True
        candidates.sort(key=lambda c: (c["artist"] != seed_artist,
                                       _stable_order(seed_rel_path, c["row"]["relative_path"])))
        return seed, seed_feat, ctx, candidates, False

    for c in candidates:
        c["passes"] = c["confidence"] >= MIN_EVIDENCE and c["score"] >= _floor(c["confidence"])
    if floor:
        candidates = [c for c in candidates if c["passes"]]
    stats = _listen_stats(user_id)
    now = datetime.now(timezone.utc)
    for c in candidates:
        stat = stats.get(_history_listen_key(c["row"])) if stats else None
        if preset == "underplayed":
            plays, last = stat if stat else (0, None)
            days = _days_since(last, now)
            fresh = 1.0 if stat is None else (1.0 / (1 + plays)) * (0.5 + 0.5 * min(1.0, (days or 0.0) / 90))
            c["order"] += UNDERPLAYED_WEIGHT * fresh
            c["history"] = "none" if stat is None else ("quiet" if plays == 0 else None)
        elif stat:
            days = _days_since(stat[1], now)
            if days is not None and days < RECENT_DAYS:
                c["order"] -= HISTORY_TIEBREAK * (1 - days / RECENT_DAYS)
    candidates.sort(key=lambda c: (-c["order"], _stable_order(seed_rel_path, c["row"]["relative_path"])))
    return seed, seed_feat, ctx, candidates, True


# =============================================================================
# Picking and ordering
# =============================================================================

class _Rules:
    """The mix's artist cap, near-duplicate, and one-cover rules, as picks are made.

    A near-duplicate is the same song (Made for you's song key, takes ignored)
    by the same artist. The seed's song by somebody else is a cover: one is
    allowed, and labelled. Two other picks that merely share a title are let
    be, because without the audio to prove it, "Angel" by two different bands
    is far more often two different songs than one song twice.
    """

    def __init__(self, seed_artist: str, seed_song: str):
        self.counts = {seed_artist: 1}
        self.songs = {(seed_artist, seed_song)} if seed_song else set()
        self.seed_song = seed_song
        self.cover_used = False

    def admit(self, artist: str, song: str) -> str | None:
        """None if it breaks a rule, "" if fine, or a chip if it is the mix's cover."""
        if artist and self.counts.get(artist, 0) >= MAX_PER_ARTIST:
            return None
        if song and (artist, song) in self.songs:
            return None
        label = ""
        if song and song == self.seed_song:
            if self.cover_used:
                return None
            label = "cover of the seed"
            self.cover_used = True
        if artist:
            self.counts[artist] = self.counts.get(artist, 0) + 1
        if song:
            self.songs.add((artist, song))
        return label


def _journey(seed: dict, seed_feat: dict, picks: list[dict], ctx: dict) -> tuple[list[dict], list[dict]]:
    """Seed, the three closest, then each next track the smallest step from the last.

    Never the same artist twice running. A pick that cannot be placed without
    breaking that is handed back for the reserve.
    """
    remaining = list(picks)
    order: list[dict] = []
    last_artist = _artist_key(seed.get("artist"), seed.get("artist_key"))
    last_feat = seed_feat
    while remaining:
        choices = [c for c in remaining if not c["artist"] or c["artist"] != last_artist]
        if not choices:
            break
        if len(order) < 3:
            chosen = choices[0]  # already in rank order
        else:
            def cost(c):
                step = _step(last_feat, c["feat"], ctx)
                return (1 - c["rank"]) if step is None else step
            chosen = min(choices, key=cost)
        remaining.remove(chosen)
        order.append(chosen)
        last_artist, last_feat = chosen["artist"], chosen["feat"]
    return order, remaining


def owned_mix(
    user_id: str | None,
    seed_rel_path: str,
    *,
    preset: str = "similar",
    size: int = 25,
    new_slots: int = 8,
) -> dict | None:
    """The owned part of a mix, local only: never calls an external service.

    Returns None when the seed is not in the index (or the index cannot answer),
    otherwise:

        {"owned":   [seed, ...picks in play order],   at most size - new_slots tracks
         "reserve": [ranked owned tracks for topping up a shortfall],
         "signals": "full" | "basic" | "tags"}

    Each track is the player's track shape (path, artist, title, album,
    duration, codec, bitrate_kbps, rev) plus "reasons" (short display strings)
    and "confidence" (0 to 1). The seed is always first. `preset` is "similar"
    or "underplayed".
    """
    ranked = _rank_owned(user_id, seed_rel_path, preset)
    if ranked is None:
        return None
    seed, seed_feat, ctx, candidates, evidenced = ranked
    seed_artist = _artist_key(seed.get("artist"), seed.get("artist_key"))
    rules = _Rules(seed_artist, _song(seed.get("title"))[0])

    want = max(0, size - new_slots - 1)
    picks: list[dict] = []
    reserve: list[dict] = []
    for c in candidates:
        if len(picks) >= want and len(reserve) >= size:
            break
        if not _eligible(c, ctx):
            continue
        label = rules.admit(c["artist"], c["song"])
        if label is None:
            continue
        c["cover"] = label
        (picks if len(picks) < want else reserve).append(c)

    ordered, unplaced = _journey(seed, seed_feat, picks, ctx)
    reserve = unplaced + reserve

    def shaped(c):
        reasons = [c["cover"]] if c.get("cover") else []
        if c.get("history") == "none":
            reasons.append("no plays recorded in MusicGrabber")
        elif c.get("history") == "quiet":
            reasons.append("not played in 90 days")
        if evidenced:
            reasons += _reasons(seed_feat, c["feat"], c["parts"], ctx)
        return _track(c["row"], reasons[:MAX_REASONS], c["confidence"] if evidenced else 0.0)

    return {
        "owned": [_track(seed, ["your pick"], 1.0), *(shaped(c) for c in ordered)],
        "reserve": [shaped(c) for c in reserve[:size]],
        "signals": _signals(seed_feat),
    }


# =============================================================================
# New tracks (the background job)
# =============================================================================

# How long the Apple lookups may take, on top of the preview budget.
NEW_FETCH_BUDGET_S = 15.0
SEED_SIMILAR = 8            # similar artists asked about for the seed's artist
NEIGHBOUR_SIMILAR = 4       # and for each of the closest owned picks' artists
SONGS_PER_ARTIST = 10       # deep enough that a second mix is not the first again
RELATED_ARTISTS = 5
NEIGHBOUR_ARTISTS = 3
LOOKUP_WORKERS = 3          # per name, so a mix never asks Apple for much at once
# Considered for ownership checks and previews, in the order found.
NEW_POOL = 60
RECENT_MIXES = 3
# Long enough to hear them all: Apple's 90-second clips take about 0.7 s each.
# Whatever goes unheard is picked on its artist alone, and the owned half of the
# mix is already playing, so nobody waits for this.
PREVIEW_BUDGET_S = 30.0


def _gather(calls: list, deadline: float, workers: int = 4) -> list:
    """Run calls in parallel and return their results in order; a call that
    fails or has not finished by the deadline gives None. Never waits past it."""
    if not calls:
        return []
    pool = ThreadPoolExecutor(max_workers=min(workers, len(calls)))
    try:
        futures = [pool.submit(call) for call in calls]
        wait(futures, timeout=max(0.0, deadline - time.monotonic()))
        results = []
        for future in futures:
            try:
                results.append(future.result(timeout=0) if future.done() else None)
            except Exception:
                results.append(None)
        return results
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _top_songs(artist: dict) -> list[dict]:
    """An artist's top songs. "Daft Punk & Julian Casablancas" is still Daft Punk
    to the artist rules, so a joint credit led by this artist becomes theirs."""
    from toolkit import apple_catalogue
    songs = apple_catalogue.top_songs(artist["id"], SONGS_PER_ARTIST)
    name = artist["name"]
    for song in songs:
        if song["artist"].casefold().startswith((f"{name} & ".casefold(), f"{name}, ".casefold())):
            song["artist"] = name
    return songs


def _suggestions(name: str, similar: int, deadline: float) -> list[dict]:
    """Songs by an artist and by artists like them: everyone's best known first."""
    from toolkit import apple_catalogue
    artist = apple_catalogue.find_artist(name)
    if not artist:
        return []
    artists = [artist, *apple_catalogue.similar_artists(artist["id"], similar)]
    found = _gather([lambda a=a: _top_songs(a) for a in artists], deadline, LOOKUP_WORKERS)
    return _round_robin([songs or [] for songs in found])


def _listenbrainz_suggestions(name: str, deadline: float) -> list[dict]:
    """The same, with ListenBrainz naming the artists."""
    from library import discovery
    from toolkit import apple_catalogue

    def tops(entry):
        artist = apple_catalogue.find_artist(entry["artist"])
        return _top_songs(artist) if artist else []

    related = discovery._listenbrainz_related(name)[:RELATED_ARTISTS]
    found = _gather([lambda e=e: tops(e) for e in related], deadline, LOOKUP_WORKERS)
    return _round_robin([songs or [] for songs in found])


def _listenbrainz_configured(user_id: str | None) -> bool:
    # A compatible private scrobble server does not opt into the public artist
    # service. The public lookup needs only the seed artist and no credentials.
    token, username, url = get_private_account_settings(
        user_id, "listenbrainz_token", "listenbrainz_user", "listenbrainz_url",
    )
    return bool((token or username) and (not url or url.rstrip("/") == LISTENBRAINZ_API_URL.rstrip("/")))


def _round_robin(lists: list[list[dict]]) -> list[dict]:
    merged = []
    for depth in range(max((len(x) for x in lists), default=0)):
        merged += [x[depth] for x in lists if depth < len(x)]
    return merged


def _recently_suggested(user_id: str | None, seed_rel_path: str) -> set[tuple[str, str]]:
    """Songs this seed's last few mixes already went looking for."""
    try:
        from core.db import db_conn
        with db_conn() as conn:
            rows = conn.execute(
                """SELECT candidates_json FROM similar_mixes WHERE user_id IS ? AND seed_path = ?
                   AND candidates_json IS NOT NULL ORDER BY created_at DESC LIMIT ?""",
                (user_id, seed_rel_path, RECENT_MIXES),
            ).fetchall()
        found = set()
        for (text,) in rows:
            for item in json.loads(text or "[]"):
                found.add(_dismissal_keys(item.get("artist") or "", item.get("title") or ""))
        return found
    except Exception:
        return set()


def _owned_check(root: str, artist: str, title: str) -> bool | None:
    from library.made_for_you import _owned
    return _owned(root, artist, title)


def _preview_id(track: dict) -> str:
    """Its key in preview_sound, where older rows are bare Deezer IDs."""
    return f"apple:{track['id']}"


def _preview_rows(ids: list[str]) -> dict[str, dict]:
    from library import sound_analysis
    return sound_analysis.preview_rows(ids)


def _analyse_previews(previews: list[tuple[str, str]], budget_s: float) -> int:
    from library import sound_analysis
    return sound_analysis.analyse_previews(previews, budget_s)


def new_candidates(
    user_id: str | None,
    seed_rel_path: str,
    owned_mix_result: dict,
    *,
    limit: int = 8,
    budget_s: float = PREVIEW_BUDGET_S,
) -> list[dict]:
    """New tracks worth fetching for this mix, best first. The background job
    calls the discovery providers within a time budget.

    Each item: {"artist", "title", "album", "duration", "isrc", "apple_id",
    "reasons", "confidence"}, already filtered against the library, Made for
    you dismissals, and the mix's artist rules. Never raises: a network failure
    or a timeout returns whatever had been found by then (possibly nothing).
    """
    found: list[dict] = []
    try:
        _find_new(user_id, seed_rel_path, owned_mix_result or {}, limit, budget_s, found)
    except Exception as exc:
        print(f"Songs like this one: new tracks stopped early ({type(exc).__name__}: {exc})")
    return found[:limit]


def _new_item(c: dict, reasons: list[str], confidence: float) -> dict:
    track = c["track"]
    return {
        "artist": c["artist_name"], "title": c["title"],
        "album": track.get("album") or "",
        "duration": track.get("duration"), "isrc": track.get("isrc") or None,
        "apple_id": track.get("id"), "reasons": reasons, "confidence": round(confidence, 2),
    }


def _find_new(user_id, seed_rel_path, mix, limit, budget_s, found: list) -> None:
    """new_candidates' work. Keeps `found` holding the best answer so far, so
    whatever stops it part way still leaves the caller something."""
    root = _music_root(user_id)
    rows = library_index.indexed_files(root) or []
    by_path = {row["relative_path"]: row for row in rows if row.get("relative_path")}
    seed = by_path.get(seed_rel_path)
    if seed is None or not (seed.get("artist") or "").strip():
        return
    fetch_deadline = time.monotonic() + NEW_FETCH_BUDGET_S

    # Who to ask Apple about: the seed artist and the artists of the closest
    # owned picks by somebody else.
    seed_artist = _artist_key(seed.get("artist"), seed.get("artist_key"))
    owned = mix.get("owned") or []
    neighbours: list[str] = []
    seen_artists = {seed_artist}
    for track in owned[1:]:
        key = _artist_key(track.get("artist"))
        if track.get("artist") and key not in seen_artists:
            seen_artists.add(key)
            neighbours.append(track["artist"])
        if len(neighbours) >= NEIGHBOUR_ARTISTS:
            break
    calls = [lambda: _suggestions(seed["artist"], SEED_SIMILAR, fetch_deadline)]
    calls += [lambda n=n: _suggestions(n, NEIGHBOUR_SIMILAR, fetch_deadline) for n in neighbours]
    if _listenbrainz_configured(user_id):
        calls.append(lambda: _listenbrainz_suggestions(seed["artist"], fetch_deadline))
    lists = [songs or [] for songs in _gather(calls, fetch_deadline, workers=len(calls))]
    merged = _round_robin(lists)

    # The rules, against the owned picks.
    counts: dict[str, int] = {}
    songs: set[tuple[str, str]] = set()
    for track in owned:
        artist, title = _dismissal_keys(track.get("artist") or "", track.get("title") or "")
        if artist:
            counts[artist] = counts.get(artist, 0) + 1
        bare = _song(track.get("title"))[0]
        if artist and bare:
            songs.add((artist, bare))
    seed_takes = _takes(seed.get("title"), seed.get("album"))
    blocked_artists, blocked_tracks = _dismissed(user_id)
    recent = _recently_suggested(user_id, seed_rel_path)
    ids_seen: set = set()
    pool: list[dict] = []
    for position, track in enumerate(merged):
        artist_name = (track.get("artist") or "").strip()
        title = (track.get("title") or "").strip()
        track_id = track.get("id")
        if not artist_name or not title or not track_id or track_id in ids_seen:
            continue
        ids_seen.add(track_id)
        if 0 < float(track.get("duration") or 0) < MIN_SECONDS:
            continue
        if _gated(_takes(title, track.get("album")), seed_takes):
            continue
        keys = _dismissal_keys(artist_name, title)
        bare = _song(title)[0]
        if not keys[0] or keys[0] in blocked_artists or keys in blocked_tracks or keys in recent:
            continue
        if counts.get(keys[0], 0) >= MAX_PER_ARTIST or (keys[0], bare) in songs:
            continue
        pool.append({"track": track, "artist_name": artist_name, "title": title, "artist": keys[0],
                     "song": bare, "position": position})
        if len(pool) >= NEW_POOL:
            break
    owned_free = []
    for c in pool:
        owned_now = _owned_check(root, c["artist_name"], c["title"])
        if owned_now:
            continue  # None (the index cannot say) is left for Bulk Import's own duplicate check
        owned_free.append(c)
    pool = owned_free
    found[:] = _pick_new(pool, counts, songs, limit, scored=False)

    # Previews: cached ones first, then as many fresh ones as the budget allows.
    ids = [_preview_id(c["track"]) for c in pool]
    analysed = _preview_rows(ids)
    todo = [(_preview_id(c["track"]), c["track"]["preview"]) for c in pool
            if _preview_id(c["track"]) not in analysed and c["track"].get("preview")]
    if todo and budget_s > 0:
        _analyse_previews(todo, budget_s)
        analysed = _preview_rows(ids)

    # Score with the same scorer, against the seed's own analysis.
    ctx = _context(root, list(by_path.values()))
    seed_feat = ctx["feats"][seed_rel_path]
    artist_terms: dict[str, set] = {}
    for row in by_path.values():
        terms = _tag_terms(row.get("genre"))
        if terms:
            key = _artist_key(row.get("artist"), row.get("artist_key"))
            artist_terms.setdefault(key, set()).update(terms)
    sound = _sound_library(root)
    total = max(1, len(merged))
    for c in pool:
        row = analysed.get(_preview_id(c["track"]))
        feat = sound_features(row) if row else {}
        if sound.get("mean") is not None and "emb" in feat:
            _centre_one(sound, feat)
        # A new song by an artist already on the shelf borrows that artist's genre tags.
        terms = set(feat.get("styles", set())) | artist_terms.get(c["artist"], set())
        if terms:
            feat["terms"] = terms
        parts = _compare(seed_feat, feat, ctx)
        parts["position"] = (1 - c["position"] / total, 1.0)
        score, confidence, rank = _blend(parts, _NEW_TOTAL)
        c.update(feat=feat, parts=parts, score=score, confidence=confidence, rank=rank,
                 analysed=bool(row))
    pool = [c for c in pool
            if not (c["analysed"] and c["confidence"] >= MIN_EVIDENCE and c["score"] < _floor(c["confidence"]))]
    pool.sort(key=lambda c: (-c["rank"], c["position"]))
    for c in pool:
        c["reasons"] = _reasons(seed_feat, c["feat"], {k: v for k, v in c["parts"].items() if k != "position"}, ctx)
    found[:] = _pick_new(pool, counts, songs, limit, scored=True)


def _pick_new(pool: list[dict], counts: dict, songs: set, limit: int, *, scored: bool) -> list[dict]:
    counts = dict(counts)
    songs = set(songs)
    picked = []
    for c in pool:
        if counts.get(c["artist"], 0) >= MAX_PER_ARTIST or (c["artist"], c["song"]) in songs:
            continue
        counts[c["artist"]] = counts.get(c["artist"], 0) + 1
        songs.add((c["artist"], c["song"]))
        picked.append(_new_item(c, c.get("reasons", []) if scored else [],
                                c.get("confidence", 0.0) if scored else 0.0))
        if len(picked) >= limit:
            break
    return picked
