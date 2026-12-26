"""
MusicGrabber - Fallback

What happens when a download goes wrong: finding an alternate candidate, handing
it to the right worker, and parking a source that is failing.
"""

from dataclasses import dataclass, field, replace

from core.constants import SEARCH_SLOT_WAIT_AUTOMATED
from core.settings import get_setting
from toolkit.scoring import parse_duration_string, within_length
from downloads.artist_gate import automatic_reject_keywords
from downloads.finish import TrackJob
from downloads.jobs import _normalise_source_allowlist, _update_job
from ingest.acquisition import rank_automatic_candidates
import sources


_AUDIO_RESEARCH_MAX_ALTERNATES = 2


@dataclass
class FallbackPolicy:
    """What a worker may do when its source lets it down, carried as one thing.

    `attempted_ids` is every candidate already tried for this job, so an alternate
    is never one we have been through. `exclude_sources` are platforms written off
    as offline, `allowed_sources` is a strict import or watched-playlist contract
    (None means anything goes), and `allow_cross_source` is the setting that lets
    a failed job hop to another source at all. `integrity_attempt` counts the
    same-source retries of a corrupt download.

    The route, track and album values (user, folders, playlist) live on TrackJob;
    this holds only what the fallback chain adds.
    """

    attempted_ids: set[str] = field(default_factory=set)
    exclude_sources: set[str] = field(default_factory=set)
    allowed_sources: set[str] | None = None
    allow_cross_source: bool = False
    integrity_attempt: int = 1

    def __post_init__(self):
        # Workers hand in whatever their callers gave them: None, a list, "all".
        self.attempted_ids = set(self.attempted_ids or ())
        self.exclude_sources = set(self.exclude_sources or ())
        self.allowed_sources = _normalise_source_allowlist(self.allowed_sources)

    def can_try_alternate(self) -> bool:
        """Is another source permitted, and have we any attempts left to spend?"""
        return (self.allow_cross_source
                and len(self.attempted_ids) < _AUDIO_RESEARCH_MAX_ALTERNATES + 1)

    def worker_kwargs(self) -> dict:
        """These values under the names process_download takes them by."""
        return {
            "attempted_ids": self.attempted_ids,
            "integrity_attempt": self.integrity_attempt,
            "fallback_exclude_sources": self.exclude_sources,
            "fallback_allowed_sources": self.allowed_sources,
            "allow_cross_source_fallback": self.allow_cross_source,
        }


def _find_alternate_search_candidate(
    query: str,
    attempted_ids: set[str],
    exclude_sources: set[str] | None = None,
    expected_artist: str | None = None,
    expected_title: str | None = None,
    allowed_sources: set[str] | None = None,
    priority_source: str | None = None,
    lyrics_preference: str | None = None,
    expected_seconds: float = 0,
    reject_keywords: list[str] | None = None,
) -> dict | None:
    """Search across sources and return the best untried candidate.

    `exclude_sources` skips entire sources, used when a source is offline so we
    don't keep picking more results from the same dead platform (e.g. three
    Monochrome hits in a row when an upstream playback route is down).

    `allowed_sources` is a strict import or watched-playlist contract. Fallback
    may narrow it as providers fail, but must never widen it.

    Identity is gated before quality ranking, so a lossless wrong recording never
    beats a confident lossy match. The preferred source only breaks ties within a
    quality tier.
    """
    if not query.strip():
        return None
    exclude_sources = {source.lower() for source in (exclude_sources or set())}
    allowed_sources = _normalise_source_allowlist(allowed_sources)
    search_sources = None
    if allowed_sources is not None:
        search_sources = sorted(allowed_sources - exclude_sources)
        if not search_sources:
            return None
    try:
        from search.engine import search_all, log_ranked_results
        if search_sources is None:
            search_sources = sorted(set(sources.SOURCES) - exclude_sources)
            if not search_sources:
                return None
        # Background work with a download riding on it: queue for a busy source
        # rather than returning empty-handed and failing the job over a collision.
        results = search_all(
            query,
            limit=12,
            sources=search_sources,
            include_slow=True,
            slot_wait=SEARCH_SLOT_WAIT_AUTOMATED,
            return_all_source_results=True,
        )[0]
        log_ranked_results("Alternate candidate search", query, results)
        ranked, _rejected = rank_automatic_candidates(
            results,
            expected_artist or "",
            expected_title or "",
            priority_source=priority_source,
            lyrics_preference=lyrics_preference,
            reject_keywords=reject_keywords,
        )
        for cand in ranked:
            cand_id = (cand.get("video_id") or "").strip()
            cand_source = (cand.get("source") or "youtube").strip().lower()
            if not cand_id or cand_id in attempted_ids:
                continue
            if cand_source in exclude_sources:
                continue
            # Keep this defensive check even though search_all() also enforces the
            # list: alternate sources are the last place an allow-list may escape.
            if allowed_sources is not None and cand_source not in allowed_sources:
                continue
            seconds = parse_duration_string(cand.get("duration"))
            if expected_seconds and seconds and not within_length(seconds, expected_seconds, 5, 0.02):
                continue
            return cand
    except Exception as e:
        print(f"Alternate candidate search failed: {e}")
    return None



def _maybe_mark_source_unhealthy(source_id: str, dl_exc: Exception) -> None:
    """Park a source only if the source itself looks down, not just this track.

    One obscure track missing from Monochrome's catalogue raises the exact same
    "no stream available" exception as the whole tracks API being unreachable.
    Taking that at face value used to park all of Monochrome for everyone for a
    full cooldown over one unlucky search result. So re-run the source's own
    health check, the same probe servicecheck schedules, and only park it if
    that agrees something is genuinely wrong. Every direct source gets the same
    treatment, not just the one that taught us the lesson.
    """
    registered = sources.get(source_id)
    if registered is None:
        return
    try:
        healthy, reason = registered.health()
    except Exception as probe_exc:
        print(f"{source_id} health probe failed: {probe_exc}")
        healthy, reason = True, ""  # couldn't tell; don't punish the source for our probe failing
    if healthy:
        print(f"{registered.label}: track unavailable but the source re-checked healthy, not parking it ({dl_exc})")
        return
    try:
        from search.servicecheck import mark_unhealthy
        mark_unhealthy(source_id, reason or str(dl_exc))
    except Exception as health_exc:
        print(f"servicecheck mark_unhealthy failed: {health_exc}")


def _continue_with_alternate(job: TrackJob, alternate: dict, policy: FallbackPolicy, *,
                             artist: str, title: str, error: str):
    """Hand a job on to an alternate candidate, down whichever pipeline it travels.

    The alternate search includes Soulseek, and these fallbacks used to pass
    every winner to process_download, which (rightly) refuses a soulseek://
    handle, so a Soulseek alternate failed the very job it was meant to rescue.
    A peer's file goes to the slskd worker with the peer, path and size its
    search result carried; everything else carries on as before.

    The card is re-pointed at the alternate first, whichever pipeline it takes.
    Skip that and the finished download wears the badge and URL of the take we
    just threw in the bin, which makes for a card that confidently contradicts
    the file sitting next to it.
    """
    # Imported here because the workers import this module: a worker's failure
    # comes back through here to whichever worker the alternate needs.
    from downloads.worker_slskd import process_slskd_download
    from downloads.worker_ytdlp import process_download

    job_id = job.job_id
    username = alternate.get("slskd_username")
    filename = alternate.get("slskd_filename")
    is_peer_file = sources.pipeline_of(alternate.get("source")) == "slskd" and username and filename
    size = (alternate.get("slskd_size") or alternate.get("size")) if is_peer_file else None
    peer = {"slskd_username": username, "slskd_filename": filename, "slskd_size": size} if is_peer_file else {}
    _update_job(
        job_id,
        source=alternate.get("source", "youtube"),
        video_id=alternate.get("video_id"),
        source_url=alternate.get("source_url"),
        error=error,
        **peer,
    )
    if is_peer_file:
        return process_slskd_download(
            job_id, username, filename, artist or "", title or "", job.convert_audio,
            user_id=job.user_id,
            override_dir=job.override_dir,
            playlist_name=job.playlist_name,
            use_playlists_dir=job.use_playlists_dir,
            custom_subdir=job.custom_subdir,
            slskd_size=size,
            skip_dupe_check=job.skip_dupe_check,
        )
    return process_download(
        job_id,
        alternate.get("video_id"),
        job.convert_audio,
        source_url=alternate.get("source_url"),
        playlist_name=job.playlist_name,
        use_playlists_dir=job.use_playlists_dir,
        user_id=job.user_id,
        override_dir=job.override_dir,
        skip_dupe_check=job.skip_dupe_check,
        custom_subdir=job.custom_subdir,
        **policy.worker_kwargs(),
    )


def _lyrics_preference(job):
    return "none" if job.override_dir else get_setting("lyrics_preference", "none", user_id=job.user_id)


def _try_alternate_candidate(job: TrackJob, policy: FallbackPolicy, *, artist: str, title: str,
                             source_label: str, reason: str,
                             exclude_source: str | None = None) -> bool:
    """Search for an untried candidate and continue the same job with it.

    Every worker's "this attempt is a dead end" lands here: a corrupt file, the
    wrong recording, a source that is down. True means an alternate took the job
    over (and has run it to its end); False means there was none, and the caller
    fails the job with its own message.

    `reason` is shown on the card while the alternate works. `exclude_source`
    drops a whole platform from the running, used when that source is offline
    rather than just serving one bad track. Sources the policy already wrote off
    stay written off, so the chain cannot hop back onto a dead platform via its
    #2 or #3 results.
    """
    if not policy.can_try_alternate():
        return False

    excluded = set(policy.exclude_sources)
    if exclude_source:
        excluded.add(exclude_source)

    query = f"{artist} - {title}".strip(" -")
    alternate = _find_alternate_search_candidate(
        query, policy.attempted_ids,
        exclude_sources=excluded or None,
        expected_artist=artist, expected_title=title,
        allowed_sources=policy.allowed_sources,
        lyrics_preference=_lyrics_preference(job),
        reject_keywords=automatic_reject_keywords(job.user_id) if job.requested else None,
    )
    if not alternate:
        return False

    alt_id = (alternate.get("video_id") or "").strip()
    if not alt_id:
        return False

    alt_source = alternate.get("source", "youtube")
    print(f"{source_label} fallback: {reason}; trying alternate source {alt_source} {alt_id}")
    _continue_with_alternate(
        job, alternate,
        replace(policy, exclude_sources=excluded, integrity_attempt=1),
        artist=artist, title=title,
        error=f"{reason} Trying alternate source: {alt_source} {alt_id}",
    )
    return True


def _try_other_route(job: TrackJob, policy: FallbackPolicy, *, source_id: str, handle: str,
                     artist: str, title: str, reason: str) -> bool:
    """Same song, same quality, the source's other road: its alternate_route.

    Zarz's Tidal leg answering 503 says nothing about its Amazon leg, and the two
    serve the same FLAC, so a click on one need not fail while the other is
    fine. This runs even for a result somebody picked by hand, which the wider
    fallback above never touches, because it is not a different choice of
    track, only a different way to fetch it. The failed source is written off
    for the rest of the job, so the two cannot bounce a song back and forth.
    """
    registered = sources.get(source_id)
    twin = registered.alternate_route if registered else ""
    if not twin or twin in policy.exclude_sources:
        return False
    if policy.allowed_sources is not None and twin not in policy.allowed_sources:
        return False
    expected_seconds = 0
    if registered.duration_of:
        try:
            expected_seconds = registered.duration_of(handle)
        except Exception:
            # A failed catalogue lookup must not prevent the other route working.
            pass
    excluded = policy.exclude_sources | {source_id}
    alternate = _find_alternate_search_candidate(
        f"{artist} - {title}".strip(" -"), policy.attempted_ids,
        exclude_sources=excluded,
        expected_artist=artist, expected_title=title,
        allowed_sources={twin},
        lyrics_preference=_lyrics_preference(job),
        expected_seconds=expected_seconds,
    )
    if not alternate or not (alternate.get("video_id") or "").strip():
        # A wider search must not bring back a recording just rejected for length.
        policy.exclude_sources.add(twin)
        return False
    print(f"{source_id} fallback: {reason}; trying the same song via {twin} {alternate['video_id']}")
    _continue_with_alternate(
        job, alternate, replace(policy, exclude_sources=excluded, integrity_attempt=1),
        artist=artist, title=title,
        error=f"{reason} Trying the same song via {sources.get(twin).label}.",
    )
    return True
