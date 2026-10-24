"""
MusicGrabber - SABnzbd client

Prowlarr hands a grab to SABnzbd and then forgets about it: it has no queue,
no status and no job ID to give back. So MusicGrabber asks SABnzbd itself,
the way Lidarr does: find the job by name, watch it, read where the files went.

Read-only apart from the reading: nothing here deletes a job, a history entry
or a file. What happens to the files is the importer's business.
"""

from dataclasses import dataclass

import httpx

from core.constants import TIMEOUT_SABNZBD_API
from core.settings import get_setting
from toolkit.matching import core_string


@dataclass(frozen=True)
class SabJob:
    nzo_id: str
    name: str
    # queued, downloading, held (paused by SABnzbd until a human looks: a
    # password, a duplicate, an unwanted file), processing (verify, repair,
    # unpack, move), completed, failed
    state: str
    percentage: int = 0
    # SABnzbd's own word for where it is, for the user: "Downloading", "Extracting".
    # For a held job, its labels: "ENCRYPTED", "DUPLICATE".
    detail: str = ""
    # The whole queue is paused, so nothing moves until someone resumes it.
    queue_paused: bool = False
    # Where the finished files are, as SABnzbd sees it. Completed jobs only.
    storage: str = ""
    # False when SABnzbd only downloaded (and perhaps repaired) it, never
    # unpacked it: its category's post-processing is set below +Unpack.
    unpacked: bool = True
    fail_message: str = ""


def sabnzbd_configured() -> bool:
    return bool(get_setting("sabnzbd_url") and get_setting("sabnzbd_api_key"))


def _api(mode: str, url: str | None = None, api_key: str | None = None, **params) -> dict:
    """One API call. Raises with SABnzbd's own complaint when it has one."""
    base = (url or get_setting("sabnzbd_url") or "").strip().rstrip("/")
    key = api_key or get_setting("sabnzbd_api_key") or ""
    if not (base and key):
        raise RuntimeError("SABnzbd is not configured")
    resp = httpx.get(
        f"{base}/api",
        params={"mode": mode, "output": "json", "apikey": key, **params},
        timeout=TIMEOUT_SABNZBD_API,
    )
    resp.raise_for_status()
    try:
        data = resp.json()
    except ValueError:
        # A wrong key gets plain text ("API Key Incorrect"), not JSON.
        raise RuntimeError(resp.text.strip()[:200] or "SABnzbd sent something that was not JSON")
    if isinstance(data, dict) and data.get("status") is False and data.get("error"):
        raise RuntimeError(str(data["error"]))
    return data


def _from_queue(slot: dict, queue_paused: bool = False) -> SabJob:
    status = slot.get("status") or ""
    try:
        percentage = int(float(slot.get("percentage") or 0))
    except (TypeError, ValueError):
        percentage = 0
    labels = [str(label) for label in slot.get("labels") or [] if label]
    if status == "Paused" and labels:
        # SABnzbd paused it itself and labelled why (a password, a duplicate, a
        # file it was told not to want). It will sit there until a human looks.
        # The labels are translated, so any label counts, whatever it says.
        state, detail = "held", ", ".join(labels)
    else:
        state = "downloading" if status in ("Downloading", "Fetching", "Grabbing") else "queued"
        detail = status
    return SabJob(
        nzo_id=slot.get("nzo_id") or "",
        name=slot.get("filename") or "",
        state=state,
        percentage=percentage,
        detail=detail,
        queue_paused=queue_paused,
    )


def _from_history(slot: dict) -> SabJob:
    status = slot.get("status") or ""
    state = {"Completed": "completed", "Failed": "failed"}.get(status, "processing")
    return SabJob(
        nzo_id=slot.get("nzo_id") or "",
        name=slot.get("name") or "",
        state=state,
        percentage=100,
        detail=status,
        storage=(slot.get("storage") or "") if state == "completed" else "",
        # "" is download only and "R" adds repair; "U" and "D" unpack.
        unpacked=slot.get("pp") not in ("", "R"),
        # Never the stage log: SABnzbd writes the indexer's API key into it.
        fail_message=(slot.get("fail_message") or "") if state == "failed" else "",
    )


def _queue(**params) -> tuple[list[dict], bool]:
    queue = _api("queue", **params).get("queue", {})
    return queue.get("slots") or [], bool(queue.get("paused"))


def list_jobs() -> list[SabJob]:
    """Everything in the queue, then recent history, newest first in each."""
    queue, paused = _queue()
    history = _api("history", limit=100).get("history", {}).get("slots") or []
    return [_from_queue(s, paused) for s in queue] + [_from_history(s) for s in history]


def same_name(job_name: str, release_title: str) -> bool:
    """Is this the job for that release? SABnzbd may tidy the name a little."""
    return bool(job_name) and core_string(job_name) == core_string(release_title)


def jobs_named(release_title: str) -> list[SabJob]:
    return [job for job in list_jobs() if same_name(job.name, release_title)]


def job(nzo_id: str) -> SabJob | None:
    """One job wherever it is now: still queued, being unpacked, or finished."""
    queue, paused = _queue(nzo_ids=nzo_id)
    for slot in queue:
        if slot.get("nzo_id") == nzo_id:
            return _from_queue(slot, paused)
    history = _api("history", nzo_ids=nzo_id).get("history", {}).get("slots") or []
    for slot in history:
        if slot.get("nzo_id") == nzo_id:
            return _from_history(slot)
    return None


def failed_links() -> set[str]:
    """The indexer pages of every post SABnzbd has failed, from its history.

    The page link (url_info, which never carries an API key) is the same one
    Prowlarr gives a release as its infoUrl, so it names one exact post: a
    repost under the same name has a link of its own and is not tarred with it.
    """
    slots = _api("history", failed_only=1, limit=1000).get("history", {}).get("slots") or []
    return {slot["url_info"] for slot in slots if slot.get("url_info")}


# A category's Processing, as get_config spells it: "" follows the Default
# category ("*"), 0 is download only, 1 adds repair, 2 unpacks and 3 deletes
# the archives afterwards.
_UNPACKING = {"2", "3"}


def category_unpacks(category: str, url: str | None = None, api_key: str | None = None) -> bool | None:
    """Whether SABnzbd unpacks what is sent to this category; None if it won't say.

    A category SABnzbd has never heard of gets the Default category's settings,
    as does an empty one.
    """
    categories = _api("get_config", url=url, api_key=api_key, section="categories").get("config", {}).get("categories") or []
    processing = {c.get("name"): str(c.get("pp") if c.get("pp") is not None else "") for c in categories}
    pp = processing.get(category or "*", "") or processing.get("*", "")
    return pp in _UNPACKING if pp else None


def check_connection(url: str, api_key: str) -> tuple[bool, str]:
    """For the Settings test button: reachable, and the key is right."""
    try:
        version = _api("version", url=url, api_key=api_key).get("version", "")
        # version answers without a key, so ask for something that needs one.
        queue = _api("queue", url=url, api_key=api_key, limit=1).get("queue", {})
    except httpx.HTTPError as exc:
        return False, f"Could not reach SABnzbd: {exc}"
    except RuntimeError as exc:
        return False, f"SABnzbd said no: {exc}"
    paused = " Its queue is paused, so nothing will download until you resume it." if queue.get("paused") else ""
    return True, f"Connected to SABnzbd {version}.{paused}"
