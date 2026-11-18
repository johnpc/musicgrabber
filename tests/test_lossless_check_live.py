"""The lossless check for real: the engine in the image, on a real lossless download.

Slow, and it switches the check on for the length of one download, so the
background pass starts on the library too; it stops again within a batch once
the setting goes back off. The downloaded file is binned afterwards.
"""

import time

import pytest

from live_media import tidy_up

pytestmark = pytest.mark.slow

QUERY = "Kevin MacLeod Monkeys Spinning Monkeys"
_TERMINAL = ("completed", "failed", "completed_with_errors")


def _status(api, base_url):
    return api.get(f"{base_url}/api/audio-audit", timeout=20).json()["lossless_check"]


def _set_check(api, base_url, on):
    response = api.put(f"{base_url}/api/settings", json={"lossless_check_enabled": on}, timeout=20)
    assert response.status_code == 200, response.text


def test_the_audit_reports_the_check(api, base_url):
    check = _status(api, base_url)
    assert check["available"], "the image should carry the FLAC Verifier"
    assert {"enabled", "running", "flac_files", "checked", "counts"} <= set(check)


def test_a_lossless_download_is_checked_before_it_is_filed(api, base_url):
    if not _status(api, base_url)["available"]:
        pytest.skip("this build has no checker")
    original = api.get(f"{base_url}/api/settings", timeout=20).json()["settings"].get("lossless_check_enabled")
    # Zarz serves Tidal's FLAC, so there is a lossless file to check.
    results = api.post(f"{base_url}/api/search", json={"query": QUERY, "source": "zarz", "limit": 5},
                       timeout=120).json()
    pick = next((r for r in results.get("results") or [] if "monkeys" in r["title"].lower()), None)
    if pick is None:
        pytest.skip("Zarz found nothing to download")

    _set_check(api, base_url, True)
    job_id = None
    try:
        job_id = api.post(f"{base_url}/api/download", json={
            "video_id": pick["video_id"], "title": pick["title"],
            "artist": pick.get("artist") or pick.get("channel"), "source": "zarz",
            "source_url": pick.get("source_url"), "search_token": results.get("search_token"),
        }, timeout=30).json()["job_id"]
        deadline = time.time() + 240
        job = {}
        while time.time() < deadline:
            job = api.get(f"{base_url}/api/jobs/{job_id}", timeout=10).json()
            if job.get("status") in _TERMINAL:
                break
            time.sleep(3)
        assert job.get("status") == "completed", job.get("error")
        assert ", checked: " in (job.get("audio_quality") or ""), job.get("audio_quality")
    finally:
        _set_check(api, base_url, bool(original) and str(original).lower() not in ("false", "0"))
        if job_id:
            tidy_up(api, base_url, job_id)
