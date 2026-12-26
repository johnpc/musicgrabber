"""Strict artist matching for automatic downloads.

Album, bulk and watched downloads know who the track is by. These tests pin the
normaliser, the evidence ordering of the verdict (fingerprint, then duration,
then provider metadata, then free text), the candidate-ranking keyword filter,
and the rule that tags come from the request rather than the uploader.

The concrete cases come from a real library: 160 of 1,150 album grabs were
filed under the wrong artist, each in one of the shapes exercised below.
"""

import json
import os
import queue
import shutil
import sqlite3
import subprocess
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from metadata import artist_match as am  # noqa: E402
from core import db  # noqa: E402
from downloads.artist_gate import RequestedTrack, requested_track  # noqa: E402
from ingest.acquisition import (  # noqa: E402
    attach_job_to_acquisition, begin_acquisition_cycle, ensure_acquisition_target, rank_automatic_candidates,
)
from package_view import downloads  # noqa: E402

# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("Lynyrd Skynyrd - Topic", "Lynyrd Skynyrd"),
    ("ShinedownVEVO", "Shinedown"),
    ("Genesis Official", "Genesis"),
    ("Nirvana (Official)", "Nirvana"),
    ("Charlie Daniels", "Charlie Daniels"),
    ("Live", "Live"),  # never strip a name down to nothing
])
def test_strip_channel_branding(raw, expected):
    assert am.strip_channel_branding(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("The Righteous Brothers", "righteous brothers"),
    ("Simon & Garfunkel", "simon garfunkel"),
    ("Simon and Garfunkel", "simon garfunkel"),
    ("Mötley Crüe", "motley crue"),
    ("Rihanna feat. Jay-Z", "rihanna"),
    ("Ben E. King", "ben e king"),
])
def test_normalise_artist(raw, expected):
    assert am.normalise_artist(raw) == expected


def test_split_artist_credits_handles_every_separator():
    assert am.split_artist_credits("A & B, C feat. D x E") == ["a", "b", "c", "d", "e"]
    assert am.split_artist_credits("Various Artists") == []


# ---------------------------------------------------------------------------
# Name scoring
# ---------------------------------------------------------------------------

T = am.STRICT_ARTIST_MATCH_THRESHOLD


@pytest.mark.parametrize("expected,candidate", [
    ("Lynyrd Skynyrd", "Lynyrd Skynyrd - Topic"),
    ("Lynyrd Skynyrd", "lynyrd skynyrd"),
    ("Britney Spears", "BritneySpearsVEVO"),
    ("The Charlie Daniels Band", "Charlie Daniels"),
    ("Daryl Hall & John Oates", "Hall and Oates"),
    ("Rihanna", "Rihanna feat. Jay-Z"),          # legitimate collaboration
    ("Rihanna feat. Jay-Z", "Rihanna"),
    ("Kraftwerk", "Kraftwork"),                   # a typo, not another band
    ("Nirvana", "Nirvana (Official)"),
])
def test_same_act_scores_as_a_match(expected, candidate):
    assert am.artist_match_score(expected, candidate) >= T


@pytest.mark.parametrize("expected,candidate", [
    ("Lynyrd Skynyrd", "Shinedown"),
    ("Lynyrd Skynyrd", "Charlie Daniels"),
    ("Softy", "Genesis"),
    ("The Righteous Brothers", "The Unrighteous Brothers"),  # parody, not a typo
    ("The Righteous Brothers", "lightningrodrecords"),
    ("Ben E. King", "TJ DW"),
    ("Ben E. King", "Stand By Me"),                 # the title is not an artist
    ("DaBaby", "Baby Sound Lab"),
    ("Sleepermane", "2. Nightingale"),
    ("Genesis", "Genesis Owusu"),                   # one word inside a longer name
    ("Nirvana", "Nirvana (UK)"),                    # namesake qualifier
    ("Lynyrd Skynyrd", "Various Artists"),
    ("Lynyrd Skynyrd", ""),
])
def test_different_act_does_not_score_as_a_match(expected, candidate):
    assert am.artist_match_score(expected, candidate) < T


@pytest.mark.parametrize("expected,title,agrees", [
    ("Lynyrd Skynyrd", "Lynyrd Skynyrd - Simple Man (Official Audio)", True),
    ("Lynyrd Skynyrd", "Simple Man - Lynyrd Skynyrd (Lyrics)", True),
    ("Lynyrd Skynyrd", "[Classic Rock] Lynyrd Skynyrd - Simple Man", True),
    ("Lynyrd Skynyrd", "Simple Man by Lynyrd Skynyrd", True),
    ("Lynyrd Skynyrd", "Shinedown - Simple Man (Official Video)", False),
    ("Ben E. King", '"Stand By Me"', False),
    ("Sleepermane", "2. Nightingale", False),
    ("Bonnie Raitt", "\"I Can't Make You Love Me\"", False),
    ("The Righteous Brothers", "The Unrighteous Brothers - Unchained Melody", False),
])
def test_title_artist_mention(expected, title, agrees):
    assert (am.title_artist_mention_score(expected, title) >= T) is agrees


def test_channel_trust_prefers_the_artists_own_channels():
    assert am.channel_trust("Lynyrd Skynyrd", "Lynyrd Skynyrd - Topic") == 2
    assert am.channel_trust("Lynyrd Skynyrd", "LynyrdSkynyrdVEVO") == 1
    assert am.channel_trust("Lynyrd Skynyrd", "Shinedown - Topic") == 0
    assert am.channel_trust("Lynyrd Skynyrd", "Some Fan Channel") == 0


# ---------------------------------------------------------------------------
# The verdict, in trust order
# ---------------------------------------------------------------------------

def test_fingerprint_naming_another_artist_rejects_even_with_matching_uploader():
    """The Genesis case: AcoustID said Genesis, the album was Softy's."""
    verdict = am.evaluate_artist_match(
        "Softy", recording_artist="Genesis", uploader="Softy - Topic",
        actual_duration_secs=287, expected_duration_secs=287,
    )
    assert verdict.decision == "reject"
    assert "Genesis" in verdict.reason


def test_fingerprint_naming_the_artist_accepts_without_anything_else():
    verdict = am.evaluate_artist_match(
        "Lynyrd Skynyrd", recording_artist="Lynyrd Skynyrd", uploader="random reupload",
    )
    assert verdict.accepted


def test_fingerprint_verdict_applies_even_when_strict_is_off():
    verdict = am.evaluate_artist_match("Softy", recording_artist="Genesis", strict=False)
    assert verdict.decision == "reject"


def test_duration_far_off_rejects_without_fingerprint():
    """Shinedown's Simple Man is 256 s; MusicBrainz expects Skynyrd's at 357 s."""
    verdict = am.evaluate_artist_match(
        "Lynyrd Skynyrd", uploader="Shinedown", video_title="Shinedown - Simple Man",
        actual_duration_secs=256, expected_duration_secs=357,
    )
    assert verdict.decision == "reject"
    assert "duration" in verdict.reason


def test_duration_off_by_more_than_eight_seconds_rejects():
    verdict = am.evaluate_artist_match(
        "Lynyrd Skynyrd", uploader="Lynyrd Skynyrd - Topic",
        actual_duration_secs=370, expected_duration_secs=357,
    )
    assert verdict.decision == "reject"


def test_duration_match_plus_uploader_agreement_accepts():
    """"Lynyrd Skynyrd - Topic" uploading Simple Man at the right length passes."""
    verdict = am.evaluate_artist_match(
        "Lynyrd Skynyrd", uploader="Lynyrd Skynyrd - Topic",
        video_title="Simple Man", actual_duration_secs=360, expected_duration_secs=357,
    )
    assert verdict.accepted


def test_duration_match_plus_title_prefix_agreement_accepts():
    verdict = am.evaluate_artist_match(
        "Lynyrd Skynyrd", uploader="Classic Rock Uploads",
        video_title="Lynyrd Skynyrd - Simple Man (Official Audio)",
        actual_duration_secs=355, expected_duration_secs=357,
    )
    assert verdict.accepted


def test_duration_match_without_any_name_agreement_holds():
    """"TJ DW" posting "Stand By Me" at the right length is not Ben E. King yet."""
    verdict = am.evaluate_artist_match(
        "Ben E. King", uploader="TJ DW", video_title="Stand By Me",
        actual_duration_secs=178, expected_duration_secs=178,
    )
    assert verdict.decision == "hold"


def test_provider_metadata_is_strong_evidence_when_present():
    topic = am.evaluate_artist_match(
        "Lynyrd Skynyrd", provider_artist="Lynyrd Skynyrd", uploader="Lynyrd Skynyrd - Topic",
    )
    assert topic.accepted
    other = am.evaluate_artist_match("Lynyrd Skynyrd", provider_artist="Shinedown")
    assert other.decision == "reject"


def test_uploader_agreement_alone_holds_in_strict_mode_and_accepts_otherwise():
    strict = am.evaluate_artist_match("Lynyrd Skynyrd", uploader="Lynyrd Skynyrd - Topic")
    assert strict.decision == "hold"
    relaxed = am.evaluate_artist_match("Lynyrd Skynyrd", uploader="Lynyrd Skynyrd - Topic", strict=False)
    assert relaxed.accepted


def test_a_feat_collaboration_passes_on_fingerprint_and_on_text():
    by_fingerprint = am.evaluate_artist_match("Rihanna", recording_artist="Rihanna & JAY-Z")
    assert by_fingerprint.accepted
    by_text = am.evaluate_artist_match(
        "Rihanna feat. Jay-Z", uploader="RihannaVEVO",
        video_title="Rihanna - Umbrella ft. JAY-Z", actual_duration_secs=276, expected_duration_secs=275,
    )
    assert by_text.accepted


@pytest.mark.parametrize("expected,evidence", [
    # requested artist, then what the junk upload offered
    ("Lynyrd Skynyrd", dict(uploader="Shinedown", video_title="Shinedown - Simple Man",
                            actual_duration_secs=256, expected_duration_secs=357)),
    ("Lynyrd Skynyrd", dict(uploader="Charlie Daniels", video_title="Charlie Daniels - Simple Man",
                            actual_duration_secs=250, expected_duration_secs=357)),
    ("Softy", dict(recording_artist="Genesis", uploader="Genesis")),
    ("The Righteous Brothers", dict(uploader="lightningrodrecords",
                                    video_title="The Unrighteous Brothers - Unchained Melody")),
    ("Ben E. King", dict(uploader="TJ DW", video_title='"Stand By Me"')),
    ("DaBaby", dict(uploader="Baby Sound Lab", video_title="POP DAT THANG")),
    ("Bonnie Raitt", dict(uploader="someone", video_title="\"I Can't Make You Love Me\"")),
    ("Sleepermane", dict(uploader="lofi uploads", video_title="2. Nightingale")),
])
def test_every_observed_wrong_artist_grab_is_kept_out_of_the_album(expected, evidence):
    assert not am.evaluate_artist_match(expected, **evidence).accepted


def test_no_expected_artist_means_nothing_to_verify():
    assert am.evaluate_artist_match("", uploader="anyone").accepted


# ---------------------------------------------------------------------------
# Version keywords: the strict-mode default and the ranking filter
# ---------------------------------------------------------------------------

def test_effective_keywords_default_only_in_strict_mode_and_only_when_unset():
    assert am.effective_reject_keywords("", strict=True) == list(am.DEFAULT_REJECT_VERSION_KEYWORDS)
    assert am.effective_reject_keywords("", strict=False) == []
    assert am.effective_reject_keywords("demo, acoustic", strict=True) == ["demo", "acoustic"]


@pytest.mark.parametrize("candidate,requested,keyword", [
    ("Simple Man (Shinedown Cover)", "Simple Man", "cover"),
    ("Simple Man - Live at Knebworth", "Simple Man", "live"),
    ("Simple Man [Nightcore]", "Simple Man", "nightcore"),
    ("Simple Man (Acoustic)", "Simple Man (Acoustic)", None),   # asked for it
    ("Live and Let Die", "Live and Let Die", None),             # bare word, not an annotation
    ("Simple Man (Official Audio)", "Simple Man", None),
])
def test_unwanted_version_keyword(candidate, requested, keyword):
    keywords = list(am.DEFAULT_REJECT_VERSION_KEYWORDS)
    assert am.unwanted_version_keyword(candidate, requested, keywords) == keyword


def _candidate(video_id, title, channel, **extra):
    return {"video_id": video_id, "title": title, "channel": channel, "source": "youtube",
            "duration": "5:57", "relevance_score": 50, **extra}


def test_ranking_drops_annotated_versions_and_prefers_the_topic_channel():
    candidates = [
        _candidate("cover", "Simple Man (Cover)", "Some Guitarist"),
        _candidate("fan", "Lynyrd Skynyrd - Simple Man", "Classic Rock Uploads", relevance_score=90),
        _candidate("topic", "Simple Man", "Lynyrd Skynyrd - Topic"),
    ]
    ranked, rejected = rank_automatic_candidates(
        candidates, "Lynyrd Skynyrd", "Simple Man",
        reject_keywords=list(am.DEFAULT_REJECT_VERSION_KEYWORDS),
    )
    assert [c["video_id"] for c in rejected] == ["cover"]
    assert "reject_keyword='cover'" in rejected[0]["_acquisition_match_breakdown"]
    assert [c["video_id"] for c in ranked] == ["topic", "fan"]


def test_ranking_without_keywords_keeps_the_old_behaviour():
    candidates = [_candidate("cover", "Simple Man (Cover)", "Lynyrd Skynyrd")]
    ranked, rejected = rank_automatic_candidates(candidates, "Lynyrd Skynyrd", "Simple Man")
    # compute_match_confidence already demotes it as a wrong version; it is not
    # the keyword filter's doing, so the breakdown carries no keyword note.
    for cand in ranked + rejected:
        assert not any(b.startswith("reject_keyword") for b in cand["_acquisition_match_breakdown"])


# ---------------------------------------------------------------------------
# End to end through the real yt-dlp worker, with yt-dlp, MusicBrainz and the
# network stubbed out.
# ---------------------------------------------------------------------------

VIDEO = "abcdefghijk"


@pytest.fixture
def music(monkeypatch, tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg unavailable")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "strict.db")
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=db._DB_POOL_SIZE))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()
    library = tmp_path / "music"
    library.mkdir()
    monkeypatch.setenv("MUSIC_DIR", str(library))
    from core import settings
    monkeypatch.setattr(settings, "TRASH_ROOT", tmp_path / "trash", raising=False)
    monkeypatch.setattr(downloads, "_wait_for_library", lambda *a, **k: True)
    for name in ("fetch_cover_art", "fetch_lyrics", "check_duplicate", "check_navidrome_duplicate",
                 "check_lidarr_duplicate", "trigger_navidrome_scan", "trigger_jellyfin_scan",
                 "trigger_plex_scan", "send_notification", "_apply_replaygain", "_apply_album_replaygain",
                 "_copy_to_auto_import", "_normalise_loudness"):
        monkeypatch.setattr(downloads, name, lambda *a, **k: None)
    monkeypatch.setattr(downloads, "get_album_art_context", lambda *a, **k: (None, None))
    monkeypatch.setattr(downloads, "_validate_audio_integrity", lambda *a, **k: (True, "", 178.0))

    tone = tmp_path / "source.flac"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=2", "-y", str(tone)],
                   check=True, capture_output=True)

    def fetch(cmd, *args, **kwargs):
        shutil.copyfile(tone, cmd[cmd.index("-o") + 1].replace("%(ext)s", "flac"))
        return subprocess.CompletedProcess(cmd, 0, "", ""), False

    monkeypatch.setattr(downloads, "_run_ytdlp_with_retries", fetch)
    return library


def _queue(artist, title, *, automatic=True, **columns):
    row = {"id": "job-1", "video_id": VIDEO, "title": title, "artist": artist, "status": "queued",
           "download_type": "single", "source": "youtube", "convert_audio": 0, **columns}
    with db.db_conn() as conn:
        conn.execute(f"INSERT INTO jobs ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
        conn.commit()
    target = ensure_acquisition_target(
        owner_type="bulk_import" if automatic else "manual", owner_key="job-1",
        mode="automatic" if automatic else "manual", artist=artist, title=title, user_id=None,
    )
    attach_job_to_acquisition("job-1", target, begin_acquisition_cycle(target))


def _run(monkeypatch, info, metadata=None, contrary=()):
    def lookup(artist, title, path=None, acoustid_contrary=None):
        acoustid_contrary.extend(contrary)
        return metadata

    monkeypatch.setattr(downloads, "lookup_metadata", lookup)
    monkeypatch.setattr(downloads, "run_ytdlp_with_retries", lambda cmd, *a, **k: (
        subprocess.CompletedProcess(cmd, 0, json.dumps(info), ""), False))
    downloads.process_download("job-1", VIDEO, convert_audio=False)
    with db.db_conn() as conn:
        conn.row_factory = sqlite3.Row
        return dict(conn.execute("SELECT * FROM jobs WHERE id = 'job-1'").fetchone())


JUNK_UPLOAD = {"title": '"Stand By Me"', "channel": "TJ DW"}


def test_verified_download_is_tagged_from_the_request_not_the_uploader(music, monkeypatch):
    from mutagen import File
    _queue("Ben E. King", "Stand By Me")

    job = _run(monkeypatch, {"title": "Ben E King - Stand By Me (HQ)", "channel": "TJ DW"}, metadata={
        "artist": "Ben E King", "title": "Stand by Me (mono)", "album": "Don't Play That Song!",
        "expected_duration_secs": 178.0, "metadata_source": "musicbrainz_text",
    })

    assert job["status"] == "completed", job["error"]
    tags = File(job["final_path"], easy=True)
    assert (tags["artist"], tags["title"]) == (["Ben E. King"], ["Stand By Me"])
    assert (job["artist"], job["title"]) == ("Ben E. King", "Stand By Me")


def test_unverified_download_is_binned_and_logged(music, monkeypatch):
    _queue("Ben E. King", "Stand By Me")

    job = _run(monkeypatch, JUNK_UPLOAD)

    assert job["status"] == "failed"
    assert job["error"].startswith("Artist unverified")
    assert not list(music.rglob("*.flac")), "nothing may land in the library"
    with db.db_conn() as conn:
        assert [tuple(r) for r in conn.execute("SELECT expected_artist, actual_artist FROM watched_match_mismatches")] == [
            ("Ben E. King", "TJ DW")]
        assert conn.execute("SELECT COUNT(*) FROM blacklist").fetchone()[0] == 0, "unproven is not proven wrong"


def test_fingerprint_naming_another_artist_is_rejected_and_blacklisted(music, monkeypatch):
    _queue("Softy", "Undertow")

    job = _run(monkeypatch, {"title": "Softy - Undertow", "channel": "Softy - Topic"}, contrary=[
        {"fp_score": 0.97, "title": "Undertow", "artists": ["Genesis"], "recording_id": "x"}])

    assert job["status"] == "failed"
    assert job["error"].startswith("Artist mismatch") and "Genesis" in job["error"]
    with db.db_conn() as conn:
        assert conn.execute("SELECT reason FROM blacklist WHERE video_id = ?", (VIDEO,)).fetchone()[0] == "wrong_artist"


def test_strict_off_keeps_an_unverified_file(music, monkeypatch):
    monkeypatch.setenv("STRICT_ARTIST_MATCH", "false")
    _queue("Ben E. King", "Stand By Me")

    assert _run(monkeypatch, JUNK_UPLOAD)["status"] == "completed"


@pytest.mark.parametrize("picked", [
    {"automatic": False}, {"user_chosen": 1}, {"search_token": "tok"},
])
def test_a_result_picked_by_hand_is_never_gated(music, monkeypatch, picked):
    _queue("Ben E. King", "Stand By Me", **picked)

    assert requested_track("job-1", {}) is None
    assert _run(monkeypatch, JUNK_UPLOAD)["status"] == "completed"


def test_the_importers_album_beats_a_looked_up_compilation(music, monkeypatch):
    """Queen's "Under Pressure" came back tagged with David Bowie's "Let's Dance"."""
    from mutagen import File
    _queue("Queen", "Under Pressure")
    stated = {"name": "Hot Space", "artist": "Queen", "year": "1982", "track_number": 11, "disc_number": 1,
              "artwork_url": "https://is1-ssl.mzstatic.com/image/hot-space.jpg"}
    with db.db_conn() as conn:
        conn.execute("INSERT INTO bulk_imports (id, status, total_tracks) VALUES ('imp', 'pending', 1)")
        conn.execute(
            """INSERT INTO bulk_import_tracks (import_id, line_num, artist, song, stated_album, acquisition_target_id)
               SELECT 'imp', 1, 'Queen', 'Under Pressure', ?, acquisition_target_id FROM jobs WHERE id = 'job-1'""",
            (json.dumps(stated),))
        conn.commit()
    covers, ids = [], []
    monkeypatch.setattr(downloads, "fetch_stated_cover", lambda url: covers.append(url))
    monkeypatch.setattr(downloads, "write_musicbrainz_tags", lambda path, tags, **k: ids.append(tags))

    job = _run(monkeypatch, {"title": "Queen - Under Pressure", "channel": "Queen Official"}, metadata={
        "artist": "Queen & David Bowie", "title": "Under Pressure", "album": "Let's Dance", "album_artist": "David Bowie",
        "year": "1983", "track_number": 9, "release_mbid": "11111111-1111-1111-1111-111111111111",
        "metadata_source": "acoustid_fingerprint",
    })

    assert job["status"] == "completed", job["error"]
    tags = File(job["final_path"], easy=True)
    assert [tags[k][0] for k in ("artist", "album", "albumartist", "date")] == ["Queen", "Hot Space", "Queen", "1982"]
    assert tags["tracknumber"][0].split("/")[0] == "11"
    assert covers == [stated["artwork_url"]]
    assert not any(tag.get("musicbrainz_albumid") for tag in ids), "the other release's ID must not be written"


@pytest.mark.parametrize("url", [
    "http://is1-ssl.mzstatic.com/a.jpg", "https://192.168.1.1/a.jpg", "https://evil.com/x.mzstatic.com/a.jpg",
    "https://mzstatic.com.evil.com/a.jpg", "https://a@evil.com/.mzstatic.com/",
])
def test_a_stated_cover_can_only_come_from_apple(url):
    from core.models import StatedAlbum
    assert StatedAlbum(name="Hot Space", artwork_url=url).artwork_url is None
    good = "https://is1-ssl.mzstatic.com/image/a/1000x1000bb.jpg"
    assert StatedAlbum(name="Hot Space", artwork_url=good).artwork_url == good


def test_an_album_track_is_held_to_its_own_performer(music):
    _queue("Various Artists", "Umbrella")

    assert requested_track("job-1", {"track_artist": "Rihanna", "track_title": "Umbrella"}) == RequestedTrack(
        "Rihanna", "Umbrella")


@pytest.mark.parametrize("line,cleaned", [
    ("*NSYNC - Bye Bye Bye", "*NSYNC - Bye Bye Bye"), ("* Blur - Song 2", "Blur - Song 2"),
    ("- Blur - Song 2", "Blur - Song 2"), ("•Blur - Song 2", "Blur - Song 2"),
])
def test_a_bullet_is_not_part_of_a_name(line, cleaned):
    from ingest.bulk_import import clean_bulk_import_line
    assert clean_bulk_import_line(line) == cleaned


@pytest.mark.parametrize("asked,heard", [
    ("Under Pressure", "Killer Queen"), ("Hurt", "Closer"), ("September", "Boogie Wonderland"),
    ("Mírame", "Tremendo Desastre"), ("Santeria", "What I Got"), ("Hello", "Someone Like You"),
])
def test_another_song_by_the_same_artist_is_rejected(asked, heard):
    verdict = am.evaluate_artist_match(
        "Queen", expected_title=asked, recording_artist="Queen", recording_title=heard,
        actual_duration_secs=200, expected_duration_secs=200)
    assert verdict.decision == "reject"
    assert heard in verdict.reason


@pytest.mark.parametrize("asked,heard", [
    ("Under Pressure (feat. David Bowie)", "Under Pressure"), ("Work from Home (feat. Ty Dolla $ign)", "Work From Home"),
    ("The Look of Love, Pt. 1", "The Look of Love (Part One)"), ("Mírame", "Mirame"), ("F**k Authority", "Fuck Authority"),
    ("She Blinded Me With Science (2009 Remaster)", "She Blinded Me With Science"), ("Am I Okay?", "Am I Okay"),
    ("MMMBop", "Mmm Bop"), ("Yoru ni Kakeru", "夜に駆ける"), ("Dreams - 2004 Remaster", "Dreams"), ("GMFU", None),
    ("Pt. 2", "Father Stretch My Hands, Pt. 2"), ("Theme from Shaft", "Shaft (Theme)"),
])
def test_a_variant_spelling_of_the_title_is_the_same_song(asked, heard):
    assert not am.titles_differ(asked, heard)


def test_right_artist_wrong_song_never_reaches_the_library(music, monkeypatch):
    _queue("Queen", "Under Pressure")

    job = _run(monkeypatch, {"title": "Queen - Under Pressure", "channel": "Queen Official"}, metadata={
        "artist": "Queen", "title": "Killer Queen", "album": "Sheer Heart Attack", "metadata_source": "acoustid_fingerprint"})

    assert job["status"] == "failed"
    assert "Killer Queen" in job["error"]
    assert not list(music.rglob("*.flac"))
