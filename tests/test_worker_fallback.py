"""Every worker hands a dead end to one shared "try an alternate" helper.

process_download used to carry three near-copies of "find an alternate and
continue" (integrity failure, wrong recording, source failure) and they drifted:
the integrity one never re-pointed the job card at the alternate. These tests
drive each branch through the real worker, with the network, the DB and the
finish stubbed, and check the one helper does the handing over every time.
"""

import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from package_view import downloads
from downloads import fallback, worker_direct, worker_ytdlp
from downloads.fallback import FallbackPolicy
from downloads.finish import FinishedTrack, TrackJob, WrongRecording

VIDEO_ID = "abcdefghijk"
JIOSAAVN_ALT = {"source": "jiosaavn", "video_id": "js_1", "source_url": "https://aac.saavncdn.com/x_320.mp4"}
SOULSEEK_ALT = {
    "source": "soulseek", "video_id": "slskd_abc", "source_url": "soulseek://peer/Music/x.flac",
    "slskd_username": "peer", "slskd_filename": r"Music\x.flac", "slskd_size": 31_000_000,
}


class Env:
    """What the stubbed workers saw."""

    def __init__(self):
        self.updates = []        # every _update_job(**fields), in order
        self.searches = []       # kwargs of each alternate search
        self.next_calls = []     # (args, kwargs) of each process_download an alternate was handed to
        self.slskd_calls = []
        self.alternate = None    # what the alternate search finds
        self.integrity_ok = True
        self.finish_error = None
        self.download_returncode = 0
        self.offline_fallback = True
        self.validated_with = []  # the keyword arguments of each integrity check


@pytest.fixture
def env(monkeypatch, tmp_path):
    e = Env()
    real_process_download = downloads.process_download
    e.process_download = real_process_download

    monkeypatch.setattr(downloads, "_job_was_cancelled", lambda job_id: False)
    monkeypatch.setattr(downloads, "_update_job", lambda job_id, **f: e.updates.append(f))
    monkeypatch.setattr(downloads, "send_notification", lambda **k: None)
    monkeypatch.setattr(downloads, "_note_blacklist_entry", lambda **k: None)
    monkeypatch.setattr(downloads, "_complete_if_already_have", lambda *a, **k: False)
    monkeypatch.setattr(downloads, "_complete_if_existing_album_track", lambda *a, **k: False)
    monkeypatch.setattr(downloads, "_destination", lambda job, artist, title, stem_fallback: (tmp_path, "stem"))
    monkeypatch.setattr(downloads, "_make_staging_dir", lambda job_id, user_id=None: tmp_path)
    monkeypatch.setattr(downloads, "_clear_staging_dir", lambda staging: None)
    monkeypatch.setattr(downloads, "_maybe_mark_source_unhealthy", lambda *a, **k: None)
    monkeypatch.setattr(downloads, "probe_audio_quality", lambda *a, **k: ("MP3", 128))
    monkeypatch.setattr(downloads, "get_setting_bool",
                        lambda key, default=False, user_id=None: e.offline_fallback if key == "source_offline_fallback" else default)

    def validate(path, **kwargs):
        e.validated_with.append(kwargs)
        return (True, "", 200.0) if e.integrity_ok else (False, "truncated stream", 0.0)
    monkeypatch.setattr(downloads, "_validate_audio_integrity", validate)

    def finish(job, audio_file, **kwargs):
        if e.finish_error:
            raise e.finish_error
        return FinishedTrack(path=audio_file, artist="A", title="T", audio_quality="MP3", metadata_source="x")
    monkeypatch.setattr(downloads, "_finish_track", finish)
    monkeypatch.setattr(downloads, "_complete_single_job", lambda *a, **k: True)

    # Hand-offs: the alternate's worker is recorded rather than run.
    monkeypatch.setattr(downloads, "process_download",
                        lambda *a, **k: e.next_calls.append((a, k)))
    monkeypatch.setattr(downloads, "process_slskd_download",
                        lambda *a, **k: e.slskd_calls.append((a, k)))

    def find_alternate(query, attempted_ids, **kwargs):
        e.searches.append({"query": query, "attempted_ids": set(attempted_ids), **kwargs})
        return e.alternate
    monkeypatch.setattr(fallback, "_find_alternate_search_candidate", find_alternate)

    # The yt-dlp side of process_download: a YouTube id, one info lookup, one download.
    monkeypatch.setattr(worker_ytdlp, "youtube_cookies_apply", lambda source_url: False)
    monkeypatch.setattr(worker_ytdlp, "_load_track_job",
                        lambda job_id, **kw: TrackJob(job_id=job_id, **kw))
    info = {"title": "Band - Song", "channel": "Band", "uploader": "Band"}
    monkeypatch.setattr(worker_ytdlp, "run_ytdlp_with_retries",
                        lambda *a, **k: (subprocess.CompletedProcess([], 0, json.dumps(info), ""), False))
    monkeypatch.setattr(worker_ytdlp, "_build_ytdlp_download_cmd", lambda *a, **k: ["yt-dlp"])

    audio = tmp_path / "stem.mp3"
    audio.write_bytes(b"audio")

    def run_download(*a, **k):
        return subprocess.CompletedProcess([], e.download_returncode, "", "boom" if e.download_returncode else ""), False
    monkeypatch.setattr(worker_ytdlp, "_run_ytdlp_with_retries", run_download)
    monkeypatch.setattr(worker_ytdlp, "_recover_from_ytdlp_postprocess_failure", lambda *a, **k: None)
    monkeypatch.setattr(worker_ytdlp, "_retry_ytdlp_without_thumbnail", lambda *a, **k: (None, False))
    monkeypatch.setattr(worker_ytdlp, "_find_downloaded_audio_or_raise", lambda staging, stem: audio)
    monkeypatch.setattr(worker_ytdlp, "_remux_album_webm_for_tagging", lambda path, override_dir: path)
    return e


def _run(e, **kwargs):
    kwargs.setdefault("allow_cross_source_fallback", True)
    kwargs.setdefault("convert_audio", False)
    e.process_download("job-1", VIDEO_ID, **kwargs)


def _repointed(e, alt):
    return {"source": alt["source"], "video_id": alt["video_id"], "source_url": alt["source_url"]}.items() \
        <= next(u for u in e.updates if "source" in u).items()


# ---------------------------------------------------------------------------
# process_download: all three branches use the one helper
# ---------------------------------------------------------------------------

def test_an_integrity_failure_hands_over_and_repoints_the_card_for_a_non_soulseek_alternate(env):
    """The drift bug: this branch used to continue with the old source's badge and URL."""
    env.integrity_ok = False
    env.alternate = JIOSAAVN_ALT
    _run(env, integrity_attempt=downloads._AUDIO_RECHECK_MAX_ATTEMPTS)

    assert _repointed(env, JIOSAAVN_ALT)
    assert "integrity failure" in next(u for u in env.updates if "source" in u)["error"]
    (args, kwargs), = env.next_calls
    assert args == ("job-1", "js_1", False)
    assert kwargs["source_url"] == JIOSAAVN_ALT["source_url"]
    assert kwargs["attempted_ids"] == {VIDEO_ID}
    assert kwargs["integrity_attempt"] == 1
    assert kwargs["allow_cross_source_fallback"] is True
    assert not any(u.get("status") == "failed" for u in env.updates)


def test_a_wrong_recording_hands_over_and_repoints_the_card(env):
    env.finish_error = WrongRecording("Duration mismatch: 40s is not 200s")
    env.alternate = JIOSAAVN_ALT
    _run(env)

    assert _repointed(env, JIOSAAVN_ALT)
    assert next(u for u in env.updates if "source" in u)["error"].startswith("Duration mismatch")
    (args, _kwargs), = env.next_calls
    assert args[:2] == ("job-1", "js_1")


def test_a_source_failure_hands_over_excluding_the_failed_source(env):
    env.download_returncode = 1
    env.alternate = JIOSAAVN_ALT
    _run(env, fallback_exclude_sources={"monochrome"})

    assert _repointed(env, JIOSAAVN_ALT)
    assert next(u for u in env.updates if "source" in u)["error"] == \
        "youtube failed. Trying alternate source: jiosaavn js_1"
    assert env.searches[0]["exclude_sources"] == {"monochrome", "youtube"}
    (_args, kwargs), = env.next_calls
    assert kwargs["fallback_exclude_sources"] == {"monochrome", "youtube"}


def test_a_soulseek_alternate_after_an_integrity_failure_goes_to_the_slskd_worker(env):
    env.integrity_ok = False
    env.alternate = SOULSEEK_ALT
    _run(env, integrity_attempt=downloads._AUDIO_RECHECK_MAX_ATTEMPTS, user_id="u1")

    update = next(u for u in env.updates if "source" in u)
    assert update["source"] == "soulseek"
    assert update["slskd_username"] == "peer" and update["slskd_size"] == 31_000_000
    assert env.next_calls == []
    (args, kwargs), = env.slskd_calls
    assert args[:3] == ("job-1", "peer", r"Music\x.flac")
    assert kwargs["user_id"] == "u1"


@pytest.mark.parametrize("branch", ["integrity", "wrong_recording", "source_failure"])
def test_no_alternate_means_the_job_fails_with_its_own_message(env, branch):
    env.alternate = None
    kwargs = {}
    if branch == "integrity":
        env.integrity_ok = False
        kwargs["integrity_attempt"] = downloads._AUDIO_RECHECK_MAX_ATTEMPTS
        expected = "Downloaded audio failed integrity checks and no alternate candidate succeeded: truncated stream"
    elif branch == "wrong_recording":
        env.finish_error = WrongRecording("Duration mismatch")
        expected = "Duration mismatch"
    else:
        env.download_returncode = 1
        expected = "Download failed: boom"
    _run(env, **kwargs)

    # The dead end raises, and the source-failure net underneath gets one more go
    # (excluding the source that just failed), exactly as it always did.
    assert 1 <= len(env.searches) <= 2
    failed = [u for u in env.updates if u.get("status") == "failed"]
    assert failed and failed[-1]["error"] == expected
    assert env.next_calls == []


def test_an_invalid_youtube_id_fails_the_job_instead_of_tripping_the_handler(env):
    """The first check raised before artist was set, so the failure handler hit an
    unbound name and the job was never marked failed at all."""
    env.process_download("job-1", "not a video id", convert_audio=False)

    failed = [u for u in env.updates if u.get("status") == "failed"]
    assert failed and failed[-1]["error"] == "Invalid YouTube video ID"
    assert env.searches == []


def test_cross_source_fallback_off_never_searches(env):
    env.finish_error = WrongRecording("Duration mismatch")
    env.alternate = JIOSAAVN_ALT
    _run(env, allow_cross_source_fallback=False)

    assert env.searches == []
    assert env.next_calls == []


def test_the_source_failure_branch_still_honours_the_offline_fallback_setting(env):
    env.download_returncode = 1
    env.offline_fallback = False
    env.alternate = JIOSAAVN_ALT
    _run(env)

    assert env.searches == []


def test_integrity_and_wrong_recording_branches_keep_sources_written_off_earlier(env):
    """Intentional change: they used to forget the chain's excluded sources."""
    env.finish_error = WrongRecording("Duration mismatch")
    env.alternate = None
    _run(env, fallback_exclude_sources={"monochrome"}, fallback_allowed_sources={"youtube", "monochrome"})

    assert env.searches[0]["exclude_sources"] == {"monochrome"}
    assert env.searches[0]["allowed_sources"] == {"youtube", "monochrome"}


def test_an_alternate_with_no_id_is_not_followed(env):
    env.finish_error = WrongRecording("Duration mismatch")
    env.alternate = {"source": "jiosaavn", "video_id": "  ", "source_url": "https://x"}
    _run(env)

    assert env.next_calls == []
    assert not any("source" in u for u in env.updates)


def test_alternates_stop_once_the_attempts_are_spent(env):
    env.finish_error = WrongRecording("Duration mismatch")
    env.alternate = JIOSAAVN_ALT
    _run(env, attempted_ids={"one", "two"})

    assert env.searches == []


# ---------------------------------------------------------------------------
# The direct worker shares the same helper
# ---------------------------------------------------------------------------

def test_the_direct_worker_uses_the_shared_helper_and_repoints_the_card(env):
    assert worker_direct._try_alternate_candidate is fallback._try_alternate_candidate
    env.alternate = JIOSAAVN_ALT

    def dead_source(url, path):
        raise Exception("no stream")

    job = TrackJob(job_id="job-1", convert_audio=False, user_id="u1")
    worker_direct._process_direct_mp3_download(
        "job-1", "test://audio", "Band", "Song", convert_audio=False, source_label="monochrome",
        video_id="mono_1", download_fn=dead_source, job=job, user_id="u1",
        fallback_exclude_sources={"zvu4no"}, allow_cross_source_fallback=True,
    )

    assert env.searches[0]["exclude_sources"] == {"zvu4no", "monochrome"}
    assert env.searches[0]["attempted_ids"] == {"mono_1"}
    assert _repointed(env, JIOSAAVN_ALT)
    assert next(u for u in env.updates if "source" in u)["error"] == \
        "monochrome source unavailable: no stream Trying alternate source: jiosaavn js_1"
    (args, kwargs), = env.next_calls
    assert args == ("job-1", "js_1", False)
    assert kwargs["user_id"] == "u1"
    assert kwargs["fallback_exclude_sources"] == {"zvu4no", "monochrome"}


def test_a_source_that_can_say_why_in_plain_english_says_it_to_the_queue(env):
    env.alternate = JIOSAAVN_ALT

    class Limited(RuntimeError):
        plain = "Zarz is rate-limiting MusicGrabber right now. Try again in about 5 minutes."

    def limited(url, path):
        raise Limited("Zarz rate limit; waiting 300 seconds before trying again")

    worker_direct._process_direct_mp3_download(
        "job-1", "test://audio", "Band", "Song", convert_audio=False, source_label="zarz",
        video_id="zarz_1", download_fn=limited, job=TrackJob(job_id="job-1", convert_audio=False, user_id="u1"),
        user_id="u1", allow_cross_source_fallback=True,
    )
    error = next(u for u in env.updates if "source" in u)["error"]
    assert error.startswith(Limited.plain)
    assert "source unavailable" not in error


# ---------------------------------------------------------------------------
# Zarz and Amazon: a failed route tries the other one, even for a hand-picked result
# ---------------------------------------------------------------------------

AMAZON_ALT = {"source": "amazon", "video_id": "amazon_B00980UL1G",
              "source_url": "amazon://track/B00980UL1G?isrc=&duration=112"}


def _dead_route(source, **kwargs):
    def dead(url, path):
        raise RuntimeError("Zarz's Tidal download service is temporarily unavailable (/v2/dl/tid, HTTP 503)")
    worker_direct._process_direct_mp3_download(
        "job-1", f"{source}://x", "Jerry Lee Lewis", "Great Balls of Fire", convert_audio=False,
        source_label=source, video_id=f"{source}_1", download_fn=dead,
        job=TrackJob(job_id="job-1", convert_audio=False, user_id="u1"), user_id="u1", **kwargs,
    )


def test_a_hand_picked_zarz_result_that_503s_tries_the_same_song_on_amazon(env):
    env.alternate = AMAZON_ALT
    _dead_route("zarz")  # allow_cross_source_fallback stays False: somebody clicked it

    search, = env.searches
    assert search["allowed_sources"] == {"amazon"}
    assert search["exclude_sources"] == {"zarz"}
    assert search["expected_artist"] == "Jerry Lee Lewis"
    assert _repointed(env, AMAZON_ALT)
    assert next(u for u in env.updates if "source" in u)["error"].endswith("Trying the same song via Zarz (Amazon).")
    (args, kwargs), = env.next_calls
    assert args == ("job-1", "amazon_B00980UL1G", False)
    # Zarz is spent, so Amazon failing in turn cannot hop straight back.
    assert kwargs["fallback_exclude_sources"] == {"zarz"}
    assert kwargs["allow_cross_source_fallback"] is False
    assert not any(u.get("status") == "failed" for u in env.updates)


def test_the_routes_never_bounce_a_song_back(env):
    env.alternate = {"source": "zarz", "video_id": "zarz_2", "source_url": "zarz://tidal/2"}
    _dead_route("amazon", fallback_exclude_sources={"zarz"})

    assert env.searches == []
    assert env.next_calls == []
    assert [u for u in env.updates if u.get("status") == "failed"]


def test_no_twin_found_means_the_job_fails_as_before(env):
    env.alternate = None
    _dead_route("zarz")

    assert len(env.searches) == 1
    failed = [u for u in env.updates if u.get("status") == "failed"]
    assert failed and "temporarily unavailable" in failed[-1]["error"]


def test_the_other_route_honours_the_fallback_setting_and_an_allow_list(env):
    env.alternate = AMAZON_ALT
    env.offline_fallback = False
    _dead_route("zarz")
    assert env.searches == []

    env.offline_fallback = True
    _dead_route("zarz", fallback_allowed_sources={"monochrome", "jiosaavn"})
    assert env.searches == []  # the import's contract says no Zarz, so neither road


def test_allowing_zarz_allows_its_amazon_road(env):
    env.alternate = AMAZON_ALT
    env.offline_fallback = True
    _dead_route("zarz", fallback_allowed_sources={"zarz", "jiosaavn"})
    assert env.searches  # one gateway, one chip: Zarz includes Amazon


def test_a_source_without_another_route_goes_straight_to_the_wider_fallback(env):
    env.alternate = None
    _dead_route("monochrome", allow_cross_source_fallback=True)

    search, = env.searches
    assert search.get("allowed_sources") is None


# ---------------------------------------------------------------------------
# The integrity check hears the album track's MusicBrainz title (#11)
# ---------------------------------------------------------------------------

SILENT_ON_PURPOSE = "Pig / [silence] / [unknown]"


def test_the_ytdlp_worker_hands_the_integrity_check_the_musicbrainz_title(env, monkeypatch):
    monkeypatch.setattr(worker_ytdlp, "_load_track_job",
                        lambda job_id, **kw: TrackJob(job_id=job_id, mb_title=SILENT_ON_PURPOSE, **kw))
    _run(env)
    assert env.validated_with == [{"mb_title": SILENT_ON_PURPOSE}]


def test_the_direct_worker_hands_the_integrity_check_the_musicbrainz_title(env):
    def download(url, path):
        path.write_bytes(b"audio")

    job = TrackJob(job_id="job-1", convert_audio=False, mb_title=SILENT_ON_PURPOSE)
    worker_direct._process_direct_mp3_download(
        "job-1", "test://audio", "Coal Chamber", "Pig", convert_audio=False,
        source_label="monochrome", video_id="mono_1", download_fn=download, job=job,
    )
    assert env.validated_with == [{"mb_title": SILENT_ON_PURPOSE}]


def test_a_single_has_no_musicbrainz_title_to_hand_over(env):
    _run(env)
    assert env.validated_with == [{"mb_title": None}]


# ---------------------------------------------------------------------------
# The policy
# ---------------------------------------------------------------------------

def test_the_policy_normalises_what_callers_hand_it():
    shared = {"a"}
    policy = FallbackPolicy(attempted_ids=None, exclude_sources=None, allowed_sources="YouTube, Monochrome")
    assert policy.attempted_ids == set() and policy.exclude_sources == set()
    assert policy.allowed_sources == {"youtube", "monochrome"}
    assert FallbackPolicy(allowed_sources="all").allowed_sources is None
    assert FallbackPolicy(attempted_ids=shared).attempted_ids is not shared


def test_the_policy_knows_when_the_attempts_are_spent():
    assert not FallbackPolicy(attempted_ids={"a"}).can_try_alternate()
    assert FallbackPolicy(attempted_ids={"a"}, allow_cross_source=True).can_try_alternate()
    assert not FallbackPolicy(attempted_ids={"a", "b", "c"}, allow_cross_source=True).can_try_alternate()


def test_the_policy_speaks_process_downloads_keyword_names():
    policy = FallbackPolicy(attempted_ids={"a"}, exclude_sources={"x"}, allowed_sources={"y"},
                            allow_cross_source=True, integrity_attempt=2)
    assert policy.worker_kwargs() == {
        "attempted_ids": {"a"}, "integrity_attempt": 2, "fallback_exclude_sources": {"x"},
        "fallback_allowed_sources": {"y"}, "allow_cross_source_fallback": True,
    }


def test_route_switch_uses_the_downloaders_preference(env, monkeypatch):
    monkeypatch.setattr(fallback, "get_setting", lambda key, default, user_id: "clean" if user_id == "u1" else "explicit")
    _dead_route("zarz", allow_cross_source_fallback=True)
    twin, wider = env.searches
    assert twin["lyrics_preference"] == wider["lyrics_preference"] == "clean"
    assert wider["exclude_sources"] == {"zarz", "amazon"}


def test_route_rejects_wrong_length_before_downloading(monkeypatch):
    from search import engine
    song = dict(AMAZON_ALT, title="Song", channel="Band", quality="FLAC")
    candidates = [dict(song, video_id=key, duration=duration, explicit=rating)
                  for key, duration, rating in [("wrong", "4:00", False), ("explicit", "3:00", True),
                                                ("clean", "3:05", False)]]
    monkeypatch.setattr(engine, "search_all", lambda *a, **kw: (candidates, None))
    result = fallback._find_alternate_search_candidate(
        "Band - Song", set(), expected_artist="Band", expected_title="Song",
        allowed_sources={"amazon"}, expected_seconds=180, lyrics_preference="clean")
    assert result["video_id"] == "clean"


def test_route_switch_uses_the_original_length(env, monkeypatch):
    from sources import zarz
    monkeypatch.setattr(zarz, "_track", lambda key: {"duration": 192})

    def unavailable(url, path):
        raise RuntimeError("provider offline")

    worker_direct._process_direct_mp3_download(
        "job-1", "zarz://tidal/123", "Band", "Song", convert_audio=False, source_label="zarz",
        video_id="zarz_123", download_fn=unavailable,
        job=TrackJob(job_id="job-1", convert_audio=False, user_id="u1"), user_id="u1",
    )
    assert env.searches[0]["expected_seconds"] == 192
