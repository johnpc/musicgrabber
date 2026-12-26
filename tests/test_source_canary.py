"""The canary: every enabled source must still find a track and deliver it.

A source can pass every unit test and be dead in the water, because the thing
that broke is somebody else's website. zvu4no moved its download links in
November 2026 and searched happily to no results for days. So before an image
is pushed, each enabled source does the whole job for real: a search that must
return something, then a download through the app that must land a file from
that source and nobody else. The file is binned afterwards.

Runs with the slow tests (`tests/run_tests.sh --slow`), or on its own:
`tests/run_tests.sh --slow -k canary`. A disabled source is skipped, not failed.
"""

import time

import pytest

from live_media import tidy_up

pytestmark = pytest.mark.slow

# Creative Commons, on every source that has anything, and not something a
# library is likely to own already (which would end the job at the duplicate
# check without downloading a byte).
QUERY = "Kevin MacLeod Monkeys Spinning Monkeys"
ARTIST_WORD, TITLE_WORD = "macleod", "monkeys"

TRACK_SOURCES = [
    "youtube", "soundcloud", "zvu4no",
    "jiosaavn", "monochrome", "zarz", "amazon", "soulseek",
]
# Album-only sources have no single track to fetch, so they answer a search.
ALBUM_SOURCES = ["prowlarr", "torrents"]

# A peer can be offline and a CDN link can be stale, so one bad result is not a
# dead source. Three in a row is.
ATTEMPTS = 3
SEARCH_TRIES = 4
SEARCH_PAUSE_SECONDS = 30
_TERMINAL = ("completed", "failed", "completed_with_errors")
# Past this, a download is cancelled and tidied away (tidy_up) rather than left
# to land in the library after the test has stopped watching.
DOWNLOAD_SECONDS = 300


def _listed(api, base_url):
    return {s["id"]: s for s in api.get(f"{base_url}/api/sources", timeout=20).json()["sources"]}


def _require_enabled(api, base_url, source):
    entry = _listed(api, base_url).get(source)
    assert entry, f"{source} is not in the registry; update the canary's lists"
    if not entry["enabled"]:
        pytest.skip(f"{source} is not enabled on this instance")


def _search(api, base_url, source, query=QUERY):
    r = api.post(
        f"{base_url}/api/search",
        json={"query": query, "source": source, "limit": 10},
        timeout=120,
    )
    assert r.status_code == 200, f"{source} search failed: {r.status_code} {r.text[:300]}"
    data = r.json()
    return data.get("results") or [], data.get("search_token")


SHARE_LAG_SECONDS = 20


def _search_patiently(api, base_url, source, query=QUERY):
    """A search, asked again if it comes back empty.

    A web source can answer "no results" to everything for a minute or so and
    then find the track again. Three 30-second pauses give it a minute and a
    half to come round; one that has not by then is broken, and fails here.
    """
    for attempt in range(SEARCH_TRIES):
        results, token = _search(api, base_url, source, query)
        if results:
            break
        if attempt < SEARCH_TRIES - 1:
            time.sleep(SEARCH_PAUSE_SECONDS)
    return results, token


def _is_the_track(result):
    text = " ".join(str(result.get(k) or "") for k in ("title", "artist", "channel")).lower()
    return ARTIST_WORD in text and TITLE_WORD in text and not result.get("is_playlist")


def _minutes_seconds(duration):
    try:
        parts = [int(p) for p in str(duration).split(":")]
    except ValueError:
        return None
    return sum(part * 60 ** i for i, part in enumerate(reversed(parts))) or None


def _download(api, base_url, result, token):
    payload = {
        "video_id": result["video_id"],
        "title": result["title"],
        "artist": result.get("artist") or result.get("channel"),
        "source": result["source"],
        "search_token": token,
    }
    for key in ("source_url", "slskd_username", "slskd_filename", "slskd_size"):
        if result.get(key):
            payload[key] = result[key]
    seconds = _minutes_seconds(result.get("duration"))
    if seconds:
        payload["selected_duration_secs"] = seconds
    r = api.post(f"{base_url}/api/download", json=payload, timeout=30)
    assert r.status_code == 200, f"{result['source']} download was refused: {r.status_code} {r.text[:300]}"
    data = r.json()
    return data.get("job_id") or data.get("id")


def _wait(api, base_url, job_id, timeout=DOWNLOAD_SECONDS):
    deadline = time.time() + timeout
    job = {}
    while time.time() < deadline:
        job = api.get(f"{base_url}/api/jobs/{job_id}", timeout=10).json()
        if job.get("status") in _TERMINAL:
            break
        time.sleep(3)
    return job


def test_the_canary_knows_every_source(api, base_url):
    """A new source joins one of the lists, or this says so."""
    listed = _listed(api, base_url)
    tracks = {sid for sid, s in listed.items() if not s["albums_only"] and not s["pinned_only"]}
    albums = {sid for sid, s in listed.items() if s["albums_only"]}
    assert tracks == set(TRACK_SOURCES), "TRACK_SOURCES is out of step with the registry"
    assert albums == set(ALBUM_SOURCES), "ALBUM_SOURCES is out of step with the registry"


@pytest.fixture(scope="module", autouse=True)
def _no_navidrome_dupes(api, base_url):
    """Every source fetches the same song, and Navidrome remembers the last one's for a while."""
    from test_downloads import _temp_settings
    with _temp_settings(api, base_url):
        yield


@pytest.mark.parametrize("source", TRACK_SOURCES)
def test_source_finds_and_delivers_a_track(api, base_url, source):
    _require_enabled(api, base_url, source)

    results, token = _search_patiently(api, base_url, source)
    assert results, f"{source} returned no results for {QUERY!r}"
    assert all(r["source"] == source for r in results), f"{source} search returned another source's results"
    candidates = [r for r in results if _is_the_track(r)][:ATTEMPTS]
    assert candidates, f"{source} found {len(results)} results for {QUERY!r}, none of them the track"

    failures = []
    for result in candidates:
        job_id = _download(api, base_url, result, token)
        job = _wait(api, base_url, job_id)
        if (job.get("error") or "").startswith("Already exists"):
            # A network share goes on showing the last source's binned file for some
            # seconds. Nothing was fetched, and there is nothing here to tidy.
            time.sleep(SHARE_LAG_SECONDS)
            job_id = _download(api, base_url, result, token)
            job = _wait(api, base_url, job_id)
        try:
            delivered = (
                job.get("status") == "completed"
                and not job.get("error")
                and job.get("source") == source
            )
            if delivered:
                return
            failures.append(
                f"{result.get('channel')} - {result.get('title')}: "
                f"status={job.get('status')} source={job.get('source')} error={job.get('error')}"
            )
        finally:
            tidy_up(api, base_url, job_id, timeout=0)

    pytest.fail(f"{source} delivered nothing in {len(candidates)} attempts:\n  " + "\n  ".join(failures))


@pytest.mark.parametrize("source", ALBUM_SOURCES)
def test_album_source_answers_a_search(api, base_url, source):
    _require_enabled(api, base_url, source)

    results, _token = _search_patiently(api, base_url, source, "Kraftwerk Computer World")
    assert results, f"{source} returned no results"
