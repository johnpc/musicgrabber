"""Songs like this one: the shape owned_mix() promises the Native player, and
the ranking behind it.

The first few pin the contract (seed first, artist rules, reserve, signals)
on a library with nothing to go on. The rest build a small synthetic library
with fake fingerprints in a throwaway index database and check the ranking's
rules: closeness, caps, near-duplicates, the floor, the journey, history as a
tie-break only, dismissals, reasons, and the new-track half with Deezer
stubbed out.
"""

import json
import math
import random
import sqlite3
import struct
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from library import library_index, songs_like, songs_like_eval, sound_analysis


def _row(rel, artist, title="Song", **extra):
    return {
        "relative_path": rel, "artist": artist, "title": title, "album": "A",
        "artist_key": artist.casefold(), "duration": 200.0, "codec": "flac",
        "bitrate_kbps": 900, "size_bytes": 1000, "mtime_ns": 1, **extra,
    }


def _quiet_history(monkeypatch, stats=None, dismissed=(set(), set())):
    monkeypatch.setattr(songs_like, "_listen_stats", lambda user_id: stats or {})
    monkeypatch.setattr(songs_like, "_dismissed", lambda user_id: dismissed)


@pytest.fixture
def library(monkeypatch, tmp_path):
    rows = [_row("seed.flac", "Nine Inch Nails", "Hurt")]
    rows += [_row(f"nin{i}.flac", "Nine Inch Nails", f"N{i}") for i in range(5)]
    for a in range(30):
        rows += [_row(f"a{a}-{i}.flac", f"Artist {a}", f"T{i}") for i in range(4)]
    monkeypatch.setattr(songs_like.library_index, "indexed_files", lambda root: rows)
    monkeypatch.setattr(songs_like, "_music_root", lambda user_id: "/music")
    monkeypatch.setattr(library_index, "LIBRARY_INDEX_DB_PATH", tmp_path / "empty-index.db")
    songs_like._sound_cache.clear()
    _quiet_history(monkeypatch)
    return rows


def test_seed_first_and_sizes(library):
    mix = songs_like.owned_mix(None, "seed.flac")
    assert mix["owned"][0]["path"] == "seed.flac"
    assert len(mix["owned"]) == 25 - 8
    assert mix["reserve"]
    assert mix["signals"] in {"full", "basic", "tags"}
    for track in mix["owned"] + mix["reserve"]:
        assert {"path", "artist", "title", "rev", "reasons", "confidence"} <= set(track)


def test_artist_rules(library):
    mix = songs_like.owned_mix(None, "seed.flac")
    everything = mix["owned"] + mix["reserve"]
    counts = {}
    for track in everything:
        counts[track["artist"]] = counts.get(track["artist"], 0) + 1
    assert max(counts.values()) <= songs_like.MAX_PER_ARTIST
    artists = [t["artist"] for t in mix["owned"]]
    assert all(a != b for a, b in zip(artists, artists[1:]))


def test_stable_for_the_same_seed(library):
    assert songs_like.owned_mix(None, "seed.flac") == songs_like.owned_mix(None, "seed.flac")


def test_unknown_seed_or_no_index(library, monkeypatch):
    assert songs_like.owned_mix(None, "missing.flac") is None
    monkeypatch.setattr(songs_like.library_index, "indexed_files", lambda root: None)
    assert songs_like.owned_mix(None, "seed.flac") is None


def test_nothing_to_go_on_gives_no_reasons(library):
    mix = songs_like.owned_mix(None, "seed.flac")
    assert mix["signals"] == "tags"
    assert all(t["reasons"] == [] and t["confidence"] == 0 for t in mix["owned"][1:])


# =============================================================================
# A synthetic library with fake fingerprints
# =============================================================================

def _direction(seed):
    rng = random.Random(seed)
    return [rng.gauss(0, 1) for _ in range(1280)]


def _vector(centre, noise_seed, spread=0.35, toward=None, mix=0.0):
    """A fingerprint near `centre` (optionally part way toward another), all
    sharing a large common offset, as real embeddings do."""
    rng = random.Random(noise_seed)
    out = []
    for i, c in enumerate(centre):
        if toward is not None:
            c = (1 - mix) * c + mix * toward[i]
        out.append(2.0 + c + rng.gauss(0, spread))
    return struct.pack("<1280e", *out)


HEADS_DARK = {"mood_happy": 0.1, "mood_sad": 0.8, "mood_aggressive": 0.2, "mood_relaxed": 0.6,
              "mood_acoustic": 0.8, "mood_electronic": 0.2,
              "moodtheme": {"melancholic": 0.4, "dark": 0.3, "sad": 0.2, "happy": 0.01},
              "styles": [["Electronic---Trip Hop", 0.6], ["Rock---Industrial", 0.1]]}
HEADS_BRIGHT = {"mood_happy": 0.9, "mood_sad": 0.1, "mood_aggressive": 0.6, "mood_relaxed": 0.1,
                "mood_acoustic": 0.1, "mood_electronic": 0.9,
                "moodtheme": {"happy": 0.5, "upbeat": 0.4, "energetic": 0.3, "dark": 0.01},
                "styles": [["Electronic---Eurodance", 0.7], ["Electronic---House", 0.3]]}


class Lib:
    """Index rows plus track_sound rows in a throwaway index database."""

    def __init__(self, monkeypatch, tmp_path):
        self.rows = []
        self.db = tmp_path / "index.db"
        monkeypatch.setattr(library_index, "LIBRARY_INDEX_DB_PATH", self.db)
        monkeypatch.setattr(songs_like.library_index, "indexed_files", lambda root: list(self.rows))
        monkeypatch.setattr(songs_like, "_music_root", lambda user_id: "/music")
        songs_like._sound_cache.clear()
        with sqlite3.connect(self.db) as conn:
            for statement in sound_analysis._TABLES:
                conn.execute(statement)
        self.count = 0

    def add(self, rel, artist, title, *, emb=None, status="ok", heads=None, tempo=100.0, tempo_conf=0.9,
            loudness=-10.0, onset=2.0, intensity=0.3, mood=0.2, **row):
        self.rows.append(_row(rel, artist, title, **row))
        if status is None:
            return
        self.count += 1
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO track_sound (root_path, relative_path, size_bytes, mtime_ns, duration,
                   analyser_version, analysed_at, status, tempo, tempo_conf, loudness, onset_rate,
                   intensity, mood, heads_json, embedding) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("/music", rel, row.get("size_bytes", 1000), row.get("mtime_ns", 1), 200.0,
                 sound_analysis.SOUND_ENGINE_VERSION, f"2026-11-27T10:{self.count // 60:02d}:{self.count % 60:02d}+00:00",
                 status, tempo, tempo_conf, loudness, onset,
                 intensity if status == "ok" else None, mood if status == "ok" else None,
                 json.dumps(heads or HEADS_DARK) if status == "ok" else None,
                 emb if status == "ok" else None),
            )


DARK = _direction(1)
BRIGHT = _direction(2)


@pytest.fixture
def lib(monkeypatch, tmp_path):
    _quiet_history(monkeypatch)
    lib = Lib(monkeypatch, tmp_path)
    lib.add("seed.flac", "Massive Attack", "Teardrop", emb=_vector(DARK, 0), genre="Trip Hop")
    for i in range(12):
        lib.add(f"dark{i}.flac", f"Dark Artist {i}", f"Shadow {i}", emb=_vector(DARK, 100 + i),
                genre="Trip Hop; Electronic", tempo=98.0 + i)
    for i in range(12):
        lib.add(f"bright{i}.flac", f"Bright Artist {i}", f"Sunshine {i}", emb=_vector(BRIGHT, 200 + i),
                heads=HEADS_BRIGHT, genre="Eurodance", tempo=128.0, loudness=-5.0, onset=4.5,
                intensity=0.9, mood=0.9)
    yield lib
    songs_like._sound_cache.clear()


def paths(mix, key="owned"):
    return [t["path"] for t in mix[key]]


def test_close_sounding_tracks_lead_and_far_ones_never_get_in(lib):
    mix = songs_like.owned_mix(None, "seed.flac")
    assert mix["signals"] == "full"
    assert paths(mix)[0] == "seed.flac"
    picked = paths(mix)[1:] + paths(mix, "reserve")
    assert picked and all(p.startswith("dark") for p in picked)
    assert all(t["confidence"] > 0.8 for t in mix["owned"][1:])


def test_seed_artist_capped_and_never_adjacent(lib):
    for i in range(5):
        lib.add(f"ma{i}.flac", "Massive Attack", f"Angel {i}", emb=_vector(DARK, 300 + i), genre="Trip Hop")
    for i in range(4):
        lib.add(f"twin{i}.flac", "Dark Artist 0", f"Twin {i}", emb=_vector(DARK, 400 + i), genre="Trip Hop")
    mix = songs_like.owned_mix(None, "seed.flac")
    everything = mix["owned"] + mix["reserve"]
    counts = {}
    for t in everything:
        counts[t["artist"]] = counts.get(t["artist"], 0) + 1
    assert counts["Massive Attack"] == 2 and counts["Dark Artist 0"] == 2
    artists = [t["artist"] for t in mix["owned"]]
    assert all(a != b for a, b in zip(artists, artists[1:]))


def test_near_duplicates_dropped_and_one_cover_allowed(lib):
    lib.add("dupe-a.flac", "Dark Artist 1", "Shadow 1 (2011 Remaster)", emb=_vector(DARK, 101), genre="Trip Hop")
    lib.add("seed-copy.flac", "Massive Attack", "Teardrop (Live)", emb=_vector(DARK, 0), genre="Trip Hop")
    lib.add("seed-album.flac", "Massive Attack", "Teardrop", emb=_vector(DARK, 0), genre="Trip Hop",
            size_bytes=2000)
    lib.add("cover1.flac", "Elizabeth Fraser", "Teardrop", emb=_vector(DARK, 500), genre="Trip Hop",
            size_bytes=3000)
    lib.add("cover2.flac", "Newton Faulkner", "Teardrop", emb=_vector(DARK, 501), genre="Trip Hop",
            size_bytes=3000)
    mix = songs_like.owned_mix(None, "seed.flac")
    everything = mix["owned"] + mix["reserve"]
    got = [t["path"] for t in everything]
    assert "seed-copy.flac" not in got and "seed-album.flac" not in got
    assert not {"dark1.flac", "dupe-a.flac"} <= set(got)
    covers = [t for t in everything if t["path"].startswith("cover")]
    assert len(covers) == 1 and "cover of the seed" in covers[0]["reasons"]


def test_versions_and_short_tracks_gated_by_the_seed(lib):
    lib.add("live.flac", "Live Band", "Glow (Live)", emb=_vector(DARK, 600), genre="Trip Hop")
    lib.add("remix.flac", "Remix Band", "Glow (Someone Remix)", emb=_vector(DARK, 601), genre="Trip Hop")
    lib.add("concert.flac", "Concert Band", "Glow", emb=_vector(DARK, 602), genre="Trip Hop",
            album="Live at Brixton")
    lib.add("short.flac", "Short Band", "Blip", emb=_vector(DARK, 603), genre="Trip Hop", duration=60.0)
    got = set(paths(songs_like.owned_mix(None, "seed.flac", size=60)))
    got |= set(paths(songs_like.owned_mix(None, "seed.flac", size=60), "reserve"))
    assert not got & {"live.flac", "remix.flac", "concert.flac", "short.flac"}
    lib.add("seed-live.flac", "Massive Attack", "Safe From Harm (Live)", emb=_vector(DARK, 1), genre="Trip Hop")
    mix = songs_like.owned_mix(None, "seed-live.flac", size=60)
    got = set(paths(mix)) | set(paths(mix, "reserve"))
    assert {"live.flac", "concert.flac"} <= got and "remix.flac" not in got


def test_floor_keeps_out_poor_matches_even_when_short(lib):
    mix = songs_like.owned_mix(None, "seed.flac", size=60, new_slots=0)
    picked = paths(mix)[1:] + paths(mix, "reserve")
    assert len(picked) == 12  # only the dark ones; the mix is honest about being short
    assert not any(p.startswith("bright") for p in picked)


def test_journey_steps_are_smoother_than_random(monkeypatch, tmp_path):
    _quiet_history(monkeypatch)
    lib = Lib(monkeypatch, tmp_path)
    # A line of tracks drifting from DARK toward a nearby direction, tempo rising
    # with it, shuffled into the library so rank order is not the answer.
    near = [0.6 * d + 0.4 * b for d, b in zip(DARK, BRIGHT)]
    lib.add("seed.flac", "Seed", "Start", emb=_vector(DARK, 0, spread=0.1), genre="Trip Hop")
    order = list(range(14))
    random.Random(5).shuffle(order)
    for i in order:
        lib.add(f"t{i:02d}.flac", f"Artist {i}", f"Step {i}", genre="Trip Hop",
                emb=_vector(DARK, 50 + i, spread=0.1, toward=near, mix=i / 14), tempo=90.0 + i / 2)
    # The rest of the library, so "the library's mean" means something.
    for i in range(20):
        lib.add(f"other{i}.flac", f"Other {i}", f"Elsewhere {i}", genre="Polka",
                emb=_vector(_direction(1000 + i), 1000 + i), heads=HEADS_BRIGHT, tempo=130.0)
    mix = songs_like.owned_mix(None, "seed.flac", size=15, new_slots=0)
    ctx = songs_like._context("/music", lib.rows)
    feats = ctx["feats"]

    def mean_step(seq):
        steps = [songs_like._step(feats[a], feats[b], ctx) for a, b in zip(seq, seq[1:])]
        return sum(steps) / len(steps)

    journey = paths(mix)
    assert journey[0] == "seed.flac" and len(journey) == 15
    rng = random.Random(9)
    randoms = []
    for _ in range(50):
        tail = journey[1:]
        rng.shuffle(tail)
        randoms.append(mean_step(["seed.flac", *tail]))
    assert mean_step(journey) < min(randoms)


def _equal_pair(lib):
    # Two tracks that sound the same distance from the seed, and one clearly worse.
    lib.add("twin-a.flac", "Twin A", "Mirror", emb=_vector(DARK, 700), genre="Trip Hop")
    lib.add("twin-b.flac", "Twin B", "Mirror Too", emb=_vector(DARK, 700), genre="Trip Hop")
    lib.add("worse.flac", "Worse", "Further", emb=_vector(DARK, 701, toward=BRIGHT, mix=0.3), genre="Trip Hop")


def test_history_only_breaks_near_ties(lib, monkeypatch):
    _equal_pair(lib)
    ranked = songs_like._rank_owned(None, "seed.flac")[3]
    order = [c["row"]["relative_path"] for c in ranked]
    assert order.index("twin-a.flac") < order.index("worse.flac")
    first_twin = min(("twin-a.flac", "twin-b.flac"), key=order.index)
    other_twin = ({"twin-a.flac", "twin-b.flac"} - {first_twin}).pop()
    titles = {"twin-a.flac": ("twin a", "mirror"), "twin-b.flac": ("twin b", "mirror too")}
    yesterday = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 86400))
    long_ago = "2020-01-01 00:00:00"
    _quiet_history(monkeypatch, stats={titles[first_twin]: (3, yesterday), titles[other_twin]: (0, long_ago),
                                       ("worse", "further"): (0, long_ago)})
    keys = {**titles, "worse.flac": ("worse", "further")}
    monkeypatch.setattr(songs_like, "_history_listen_key",
                        lambda row: keys.get(row["relative_path"], row["relative_path"]))
    ranked = songs_like._rank_owned(None, "seed.flac")[3]
    order = [c["row"]["relative_path"] for c in ranked]
    assert order.index(other_twin) < order.index(first_twin)   # the tie broke the other way
    # A recent play never drops a clearly better match below a worse one.
    assert order.index(first_twin) < order.index("worse.flac")
    by_path = {c["row"]["relative_path"]: c for c in ranked}
    assert by_path[first_twin]["rank"] - by_path[first_twin]["order"] <= songs_like.HISTORY_TIEBREAK


def test_seed_stays_first_however_often_it_was_played(lib, monkeypatch):
    now = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    _quiet_history(monkeypatch, stats={("massive attack", "teardrop"): (99, now)})
    assert paths(songs_like.owned_mix(None, "seed.flac"))[0] == "seed.flac"


def test_underplayed_preset_lifts_unplayed_within_the_floor(lib, monkeypatch):
    now = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    keys = {f"dark{i}.flac": (f"dark artist {i}", f"shadow {i}") for i in range(12)}
    monkeypatch.setattr(songs_like, "_history_listen_key",
                        lambda row: keys.get(row["relative_path"], row["relative_path"]))
    # Everything dark has been played a lot except dark11.
    stats = {keys[f"dark{i}.flac"]: (20, now) for i in range(11)}
    _quiet_history(monkeypatch, stats=stats)
    similar = songs_like._rank_owned(None, "seed.flac")[3]
    under = songs_like._rank_owned(None, "seed.flac", "underplayed")[3]
    position = lambda ranked: [c["row"]["relative_path"] for c in ranked].index("dark11.flac")
    assert position(under) == 0 and position(under) <= position(similar)
    mix = songs_like.owned_mix(None, "seed.flac", preset="underplayed", size=60)
    assert not any(p.startswith("bright") for p in paths(mix) + paths(mix, "reserve"))
    dark11 = next(t for t in mix["owned"] if t["path"] == "dark11.flac")
    assert "no plays recorded in MusicGrabber" in dark11["reasons"]


def test_dismissed_artists_and_tracks_stay_out(lib, monkeypatch):
    _quiet_history(monkeypatch, dismissed=({"dark artist 0"}, {("dark artist 1", "shadow 1")}))
    mix = songs_like.owned_mix(None, "seed.flac", size=60)
    got = set(paths(mix)) | set(paths(mix, "reserve"))
    assert "dark0.flac" not in got and "dark1.flac" not in got and "dark2.flac" in got


def test_missing_signals_drop_out_and_weights_renormalise():
    score, conf, rank = songs_like._blend({"genre": (0.8, 1.0)}, songs_like._OWNED_TOTAL)
    assert score == pytest.approx(0.8)
    assert conf == pytest.approx(songs_like.W_GENRE / songs_like._OWNED_TOTAL)
    full = {name: (0.8, 1.0) for name in ("sound", "mood", "genre", "energy", "tempo")}
    score, conf_full, rank_full = songs_like._blend(full, songs_like._OWNED_TOTAL)
    assert score == pytest.approx(0.8) and conf_full == pytest.approx(1.0)
    assert rank_full > rank  # same strength, more evidence, higher rank
    # A tempo it is unsure of counts for less.
    score, _, _ = songs_like._blend({"sound": (1.0, 1.0), "tempo": (0.0, 0.2)}, songs_like._OWNED_TOTAL)
    assert score == pytest.approx(0.4 / (0.4 + 0.1 * 0.2))
    assert songs_like._blend({}, songs_like._OWNED_TOTAL)[1] == 0.0


def test_unanalysed_tracks_rank_on_tags(lib):
    lib.add("tag-match.flac", "Tagged", "Tagged Song", status=None, genre="Trip Hop")
    lib.add("tag-miss.flac", "Mistagged", "Polka Song", status=None, genre="Polka")
    lib.add("no-info.flac", "Nobody", "Mystery", status=None)
    ranked = songs_like._rank_owned(None, "seed.flac")[3]
    by_path = {c["row"]["relative_path"]: c for c in ranked}
    assert "tag-match.flac" in by_path and by_path["tag-match.flac"]["confidence"] < 0.3
    assert "tag-miss.flac" not in by_path and "no-info.flac" not in by_path
    # An unanalysed seed ranks on tags too, and says so.
    mix = songs_like.owned_mix(None, "tag-match.flac", size=60)
    assert mix["signals"] == "tags"
    assert "tag-miss.flac" not in paths(mix) + paths(mix, "reserve")
    assert any(p.startswith("dark") for p in paths(mix))


def test_signals_field(lib):
    lib.add("basic.flac", "Basic", "Basic Song", status="basic", genre="Trip Hop")
    lib.add("plain.flac", "Plain", "Plain Song", status=None, genre="Trip Hop")
    assert songs_like.owned_mix(None, "seed.flac")["signals"] == "full"
    assert songs_like.owned_mix(None, "basic.flac")["signals"] == "basic"
    assert songs_like.owned_mix(None, "plain.flac")["signals"] == "tags"


def test_stale_analysis_is_ignored(lib):
    lib.rows[0]["mtime_ns"] = 99  # the seed was replaced since it was analysed
    songs_like._sound_cache.clear()
    assert songs_like.owned_mix(None, "seed.flac")["signals"] == "tags"


def test_reasons_only_when_confident(lib):
    lib.add("unsure.flac", "Unsure", "Wobble", emb=_vector(DARK, 800), genre="Trip Hop", tempo=100.0,
            tempo_conf=0.1)
    mix = songs_like.owned_mix(None, "seed.flac", size=60)
    tracks = {t["path"]: t for t in mix["owned"] + mix["reserve"]}
    close = tracks["dark0.flac"]
    assert 1 <= len(close["reasons"]) <= 3
    assert "sounds close" in close["reasons"]
    assert not any("BPM" in r for r in tracks["unsure.flac"]["reasons"])
    seed_feat = {"emb": None, "tempo": 100.0, "tempo_conf": 0.9}
    weak = {"sound": (0.5, 1.0), "tempo": (0.9, 0.2)}
    assert songs_like._reasons(seed_feat, {"tempo": 101.0}, weak, {"idf": {}}) == []
    assert songs_like._reasons(seed_feat, {"tempo": 101.0}, {"tempo": (0.9, 0.9)}, {"idf": {}}) == ["about 101 BPM"]
    chips = songs_like._reasons({"terms": {"trip hop", "rock"}}, {"terms": {"trip hop", "rock"}},
                                {"genre": (0.9, 1.0)}, {"idf": {"trip hop": 3.0, "rock": 0.2}})
    assert chips == ["shares trip hop"]


def test_cache_follows_new_analyses(lib):
    first = songs_like.owned_mix(None, "seed.flac", size=60)
    lib.add("late.flac", "Late", "Late Arrival", emb=_vector(DARK, 900), genre="Trip Hop")
    second = songs_like.owned_mix(None, "seed.flac", size=60)
    assert "late.flac" not in paths(first) + paths(first, "reserve")
    assert "late.flac" in paths(second) + paths(second, "reserve")


# =============================================================================
# New tracks, with Apple's catalogue stubbed
# =============================================================================

def _apple(track_id, artist, title, duration=210, preview=True):
    return {"id": str(track_id), "title": title, "duration": duration, "artist": artist,
            "album": f"{title} LP", "isrc": f"ISRC{track_id}",
            "preview": f"https://audio-ssl.itunes.apple.com/{track_id}.m4a" if preview else None}


@pytest.fixture
def apple(lib, monkeypatch):
    calls = {"names": [], "listenbrainz": [], "previews": []}
    suggested = {
        "Massive Attack": [_apple(i, f"Radio Artist {i}", f"Radio Song {i}") for i in range(1, 15)],
        "Dark Artist 0": [_apple(100, "Neighbour One", "Near")],
    }

    def suggestions(name, similar, deadline):
        calls["names"].append(name)
        return suggested.get(name, [])

    def listenbrainz(name, deadline):
        calls["listenbrainz"].append(name)
        return [_apple(501, "ListenBrainz Act", "ListenBrainz Pick")]

    monkeypatch.setattr(songs_like, "_suggestions", suggestions)
    monkeypatch.setattr(songs_like, "_listenbrainz_suggestions", listenbrainz)
    monkeypatch.setattr(songs_like, "get_private_account_settings", lambda user_id, *keys: ("", "", ""))
    monkeypatch.setattr(songs_like, "_owned_check", lambda root, artist, title: title == "Radio Song 2")
    monkeypatch.setattr(songs_like, "_recently_suggested", lambda user_id, seed: set())
    monkeypatch.setattr(songs_like, "_preview_rows", lambda ids: {})
    monkeypatch.setattr(songs_like, "_analyse_previews",
                        lambda previews, budget: calls["previews"].append((list(previews), budget)) or 0)
    return {"calls": calls, "suggested": suggested}


def _owned_result(*artists):
    return {"owned": [{"path": f"{a}.flac", "artist": a, "title": f"{a} song"} for a in artists]}


def test_connected_public_listenbrainz_adds_its_own(apple, monkeypatch):
    connection = ("token", "", "https://api.listenbrainz.org/")
    monkeypatch.setattr(songs_like, "get_private_account_settings", lambda user_id, *keys: connection)
    items = songs_like.new_candidates(None, "seed.flac", _owned_result("Massive Attack"), budget_s=0)
    assert "ListenBrainz Pick" in [item["title"] for item in items]
    assert apple["calls"]["listenbrainz"] == ["Massive Attack"]


@pytest.mark.parametrize("connection", [("", "", ""), ("token", "", "https://maloja.example.org")])
def test_listenbrainz_stays_out_unless_publicly_connected(apple, monkeypatch, connection):
    monkeypatch.setattr(songs_like, "get_private_account_settings", lambda user_id, *keys: connection)
    apple["suggested"]["Massive Attack"] = []
    assert songs_like.new_candidates(None, "seed.flac", _owned_result("Massive Attack"), budget_s=0) == []
    assert not apple["calls"]["listenbrainz"]


def test_suggestions_go_round_the_artists_and_keep_joint_credits_under_the_lead(monkeypatch):
    from toolkit import apple_catalogue
    monkeypatch.setattr(apple_catalogue, "find_artist", lambda name: {"id": "1", "name": "Daft Punk"})
    monkeypatch.setattr(apple_catalogue, "similar_artists",
                        lambda artist_id, limit: [{"id": "2", "name": "Justice"}, {"id": "3", "name": "Broken"}])
    songs = {"1": [_apple(1, "Daft Punk", "One More Time"), _apple(2, "Daft Punk & Julian Casablancas", "Instant Crush"),
                   _apple(3, "The Weeknd", "Starboy (feat. Daft Punk)")],
             "2": [_apple(4, "Justice", "D.A.N.C.E.")]}
    monkeypatch.setattr(apple_catalogue, "top_songs", lambda artist_id, limit: songs[artist_id])
    found = songs_like._suggestions("Daft Punk", 8, time.monotonic() + 5)
    assert [(s["artist"], s["title"]) for s in found] == [
        ("Daft Punk", "One More Time"), ("Justice", "D.A.N.C.E."),
        ("Daft Punk", "Instant Crush"), ("The Weeknd", "Starboy (feat. Daft Punk)")]
    monkeypatch.setattr(apple_catalogue, "find_artist", lambda name: None)
    assert songs_like._suggestions("Nobody", 8, time.monotonic() + 5) == []


def test_new_candidates_from_radio_filtered(apple, monkeypatch):
    _quiet_history(monkeypatch, dismissed=({"radio artist 3"}, {("radio artist 4", "radio song 4")}))
    owned = _owned_result("Massive Attack", "Dark Artist 0", "Radio Artist 5", "Radio Artist 5")
    items = songs_like.new_candidates(None, "seed.flac", owned, limit=8, budget_s=4)
    titles = [i["title"] for i in items]
    assert 0 < len(items) <= 8
    assert "Radio Song 2" not in titles               # owned
    assert "Radio Song 3" not in titles and "Radio Song 4" not in titles   # dismissed
    assert "Radio Song 5" not in titles               # artist already twice in the mix
    # The seed artist and the owned picks' other artists, asked in parallel.
    assert sorted(apple["calls"]["names"]) == ["Dark Artist 0", "Massive Attack", "Radio Artist 5"]
    for item in items:
        assert set(item) == {"artist", "title", "album", "duration", "isrc", "apple_id", "reasons", "confidence"}
        assert item["isrc"] == f"ISRC{item['apple_id']}"
    previews, budget = apple["calls"]["previews"][0]
    assert budget == 4 and previews[0][0].startswith("apple:") and previews[0][1].startswith("https://")


def test_network_failure_returns_what_it_has(apple, monkeypatch):
    def broken(name, similar, deadline):
        raise OSError("no route to Apple")

    monkeypatch.setattr(songs_like, "_suggestions", broken)
    assert songs_like.new_candidates(None, "seed.flac", _owned_result("Massive Attack")) == []

    monkeypatch.setattr(songs_like, "_suggestions", lambda name, *a: apple["suggested"].get(name, []))

    def preview_trouble(ids):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(songs_like, "_preview_rows", preview_trouble)
    items = songs_like.new_candidates(None, "seed.flac", _owned_result("Massive Attack"), limit=3)
    assert [i["title"] for i in items] == ["Radio Song 1", "Radio Song 3", "Radio Song 4"]


def test_analysed_previews_rank_by_sound(apple, monkeypatch):
    close = {"status": "ok", "tempo": 100.0, "tempo_conf": 0.9, "loudness": -10.0, "onset_rate": 2.0,
             "intensity": 0.3, "mood": 0.2, "heads_json": json.dumps(HEADS_DARK), "embedding": _vector(DARK, 42)}
    far = {**close, "heads_json": json.dumps(HEADS_BRIGHT), "embedding": _vector(BRIGHT, 43),
           "tempo": 128.0, "loudness": -5.0, "onset_rate": 4.5, "intensity": 0.9, "mood": 0.9}
    monkeypatch.setattr(songs_like, "_preview_rows", lambda ids: {"apple:9": close, "apple:1": far})
    items = songs_like.new_candidates(None, "seed.flac", _owned_result("Massive Attack"), limit=14)
    titles = [i["title"] for i in items]
    assert titles[0] == "Radio Song 9"
    assert "Radio Song 1" not in titles               # measured, and below the floor
    assert items[0]["confidence"] > 0.8 and "sounds close" in items[0]["reasons"]
    assert all(i["confidence"] < 0.3 for i in items[1:])


def test_analyse_previews_respects_its_budget(monkeypatch, tmp_path):
    monkeypatch.setattr(library_index, "LIBRARY_INDEX_DB_PATH", tmp_path / "index.db")
    library_index.reset_for_tests()
    monkeypatch.setattr(sound_analysis, "_table_ready_for", None)
    monkeypatch.setattr(sound_analysis, "enabled", lambda: True)
    monkeypatch.setattr(sound_analysis, "available", lambda: True)
    monkeypatch.setattr(sound_analysis, "models_ready", lambda: False)

    def download(url, dest, deadline):
        dest.write_bytes(b"mp3")
        return dest

    killed = []

    class SlowEngine:
        def __init__(self, basic, ready_timeout):
            assert ready_timeout <= 1.0

        def request(self, payload, timeout):
            if timeout < 0.3:
                time.sleep(timeout)
                raise sound_analysis.EngineError("no answer in time")
            time.sleep(0.3)
            return {"id": payload["id"], "status": "basic", "duration": 30.0,
                    "basics": {"tempo": 100.0, "tempo_conf": 0.5, "loudness": -9.0}}

        def kill(self):
            killed.append(True)

    monkeypatch.setattr(sound_analysis, "_download_preview", download)
    monkeypatch.setattr(sound_analysis, "_Engine", SlowEngine)
    began = time.monotonic()
    stored = sound_analysis.analyse_previews([(str(i), f"https://x.itunes.apple.com/{i}.m4a") for i in range(10)], 1.0)
    assert time.monotonic() - began < 1.5
    assert 1 <= stored <= 3 and killed
    rows = sound_analysis.preview_rows([str(i) for i in range(10)])
    assert len(rows) == stored and all(r["status"] == "basic" for r in rows.values())
    library_index.reset_for_tests()


def test_a_three_megabyte_preview_is_kept_and_a_huge_one_is_not(monkeypatch, tmp_path):
    """Apple's clips are often a little over 3 MB, and the old cap dropped them unheard."""
    from contextlib import nullcontext

    import httpx
    url, size = "https://audio-ssl.itunes.apple.com/x.m4a", [3_300_000]
    monkeypatch.setattr(sound_analysis.httpx, "stream",
                        lambda *a, **k: nullcontext(httpx.Response(200, content=b"x" * size[0])))
    kept = sound_analysis._download_preview(url, tmp_path / "a.m4a", time.monotonic() + 5)
    assert kept and kept.stat().st_size == size[0]
    size[0] = 20_000_000
    assert sound_analysis._download_preview(url, tmp_path / "b.m4a", time.monotonic() + 5) is None


def test_preview_urls_only_from_apple():
    assert sound_analysis._preview_url_ok("https://audio-ssl.itunes.apple.com/a/x.m4a")
    assert not sound_analysis._preview_url_ok("http://audio-ssl.itunes.apple.com/x.m4a")
    assert not sound_analysis._preview_url_ok("https://evil.example/x.mp3")
    assert not sound_analysis._preview_url_ok("file:///etc/passwd")


# =============================================================================
# The eval CLI
# =============================================================================

def test_eval_pool_and_score_round_trip(lib, tmp_path, capsys):
    folder = tmp_path / "eval"
    assert songs_like_eval.main(["--dir", str(folder), "pool", "seed.flac"]) == 0
    checklist = folder / "massive-attack-teardrop.md"
    key = json.loads((folder / "massive-attack-teardrop.key.json").read_text())
    text = checklist.read_text()
    assert songs_like_eval.main(["--dir", str(folder), "score"]) == 1
    assert "No labelled checklists" in capsys.readouterr().out
    (folder / "skipped.md").write_text(text)
    (folder / "skipped.key.json").write_text(json.dumps(key))
    assert "Massive Attack - Teardrop" in text.splitlines()[0]
    assert "dark0" not in text  # blind: no paths, no ranks
    by_path = {item["path"]: i for i, item in key["items"].items()}
    assert "dark0.flac" in by_path
    assert any(p.startswith("bright") for p in by_path)   # the wide pool reaches past the floor
    lines = []
    for line in text.splitlines():
        for path, label in (("dark", "good"), ("bright", "wrong")):
            ids = [i for p, i in by_path.items() if p.startswith(path)]
            if any(f":: {i} ::" in line for i in ids):
                line = line.replace("good / meh / wrong", label).replace("[ ]", "[x]")
        lines.append(line)
    checklist.write_text("\n".join(lines))
    labels = songs_like_eval.read_labels(checklist)
    assert labels[by_path["dark0.flac"]] == "good"
    assert {labels[i] for p, i in by_path.items() if p.startswith("bright")} == {"wrong"}
    capsys.readouterr()
    assert songs_like_eval.main(["--dir", str(folder), "score", "--holdout", "nothing-matches"]) == 0
    out = capsys.readouterr().out
    assert "tuning (1 seeds)" in out
    assert "good@5 5/5" in out and "wrong@25  0" in out and "recall 100%" in out
    assert songs_like_eval.main(["--dir", str(folder), "score", "--holdout", "teardrop"]) == 0
    assert "holdout (1 seeds)" in capsys.readouterr().out
    (folder / "skipped.md").write_text(checklist.read_text())
    assert songs_like_eval.main(["--dir", str(folder), "score", "--exclude", "SKIPPED", "--holdout", "teardrop"]) == 0
    assert "holdout (1 seeds)" in capsys.readouterr().out
    assert songs_like_eval.main(["--dir", str(folder), "score", "--exclude", "seed.flac"]) == 1
    assert "No labelled checklists" in capsys.readouterr().out


def test_a_library_that_is_all_one_genre_still_has_that_genre_in_common(monkeypatch, tmp_path):
    """Two tracks sharing the only genre there is: smoothed rarity, not zero."""
    _quiet_history(monkeypatch)
    lib = Lib(monkeypatch, tmp_path)
    lib.add("seed.flac", "Massive Attack", "Teardrop", status=None, genre="Trip Hop")
    lib.add("other.flac", "Portishead", "Roads", status=None, genre="Trip Hop")
    mix = songs_like.owned_mix(None, "seed.flac")
    assert paths(mix) == ["seed.flac", "other.flac"]
    assert mix["signals"] == "tags"
    songs_like._sound_cache.clear()
