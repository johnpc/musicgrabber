"""
MusicGrabber - Fallback

What happens when a download goes wrong: finding an alternate candidate, handing
it to the right worker, and parking a source that is failing.
"""

from core.constants import SEARCH_SLOT_WAIT_AUTOMATED
from downloads.jobs import _normalise_source_allowlist, _update_job
from ingest.acquisition import rank_automatic_candidates
import sources


_AUDIO_RESEARCH_MAX_ALTERNATES = 2


def _find_alternate_search_candidate(
    query: str,
    attempted_ids: set[str],
    exclude_sources: set[str] | None = None,
    expected_artist: str | None = None,
    expected_title: str | None = None,
    allowed_sources: set[str] | None = None,
    priority_source: str | None = None,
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


def _continue_with_alternate(job_id: str, alternate: dict, convert_audio: bool, *,
                             artist: str, title: str, **process_kwargs):
    """Hand a job on to an alternate candidate, down whichever pipeline it travels.

    The alternate search includes Soulseek, and these fallbacks used to pass
    every winner to process_download, which (rightly) refuses a soulseek://
    handle, so a Soulseek alternate failed the very job it was meant to rescue.
    A peer's file goes to the slskd worker with the peer, path and size its
    search result carried; everything else carries on as before.
    """
    # Imported here because the workers import this module: a worker's failure
    # comes back through here to whichever worker the alternate needs.
    from downloads.worker_slskd import process_slskd_download
    from downloads.worker_ytdlp import process_download

    username = alternate.get("slskd_username")
    filename = alternate.get("slskd_filename")
    if sources.pipeline_of(alternate.get("source")) == "slskd" and username and filename:
        size = alternate.get("slskd_size") or alternate.get("size")
        _update_job(
            job_id,
            source=alternate.get("source"),
            video_id=alternate.get("video_id"),
            source_url=alternate.get("source_url"),
            slskd_username=username,
            slskd_filename=filename,
            slskd_size=size,
        )
        return process_slskd_download(
            job_id, username, filename, artist or "", title or "", convert_audio,
            user_id=process_kwargs.get("user_id"),
            override_dir=process_kwargs.get("override_dir"),
            playlist_name=process_kwargs.get("playlist_name"),
            use_playlists_dir=process_kwargs.get("use_playlists_dir", False),
            custom_subdir=process_kwargs.get("custom_subdir"),
            slskd_size=size,
            skip_dupe_check=process_kwargs.get("skip_dupe_check", False),
        )
    return process_download(
        job_id,
        alternate.get("video_id"),
        convert_audio,
        source_url=alternate.get("source_url"),
        **process_kwargs,
    )
