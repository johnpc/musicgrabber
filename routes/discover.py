"""
MusicGrabber - Discovery routes

Similar-artist exploration, the Find New Artists rows, and the weekly
"Made for you" track list.
"""

from fastapi import APIRouter, HTTPException, Request, Response

from core.models import ExploreRequest
from library import discovery, made_for_you


router = APIRouter()


@router.post("/api/explore/similar")
def explore_similar(request: ExploreRequest, http_request: Request):
    """Artists resembling the one asked for, for the Explore bar.

    The sourcing, ranking and identity resolution all live in `discovery`; this
    is deliberately just the door. It used to be sixty lines of MusicBrainz and
    ListenBrainz plumbing inline, which answered three of eight real seeds.
    """
    artist = request.artist.strip()
    if not artist:
        raise HTTPException(status_code=400, detail="Artist name required")

    found = discovery.similar_artists(
        artist,
        limit=max(1, min(request.limit, 25)),
        user_id=http_request.state.user_id,
    )
    return {"artists": found, "artist": artist}


@router.get("/api/discover/rows")
def discover_rows(http_request: Request, limit: int = 5, per_row: int = 10):
    """Rows of "artists like X" for the Find New Artists page.

    Seed-picking, sourcing and ranking all live in `discovery`; this just
    clamps the query params and hands back what it is given.
    """
    user_id = http_request.state.user_id
    limit = max(1, min(limit, 10))
    per_row = max(1, min(per_row, 20))

    rows, signal = discovery.discovery_rows(user_id=user_id, limit=limit, per_row=per_row)
    return {"rows": rows, "signal": signal}


@router.get("/api/discover/weekly")
def discover_weekly(http_request: Request, response: Response):
    """This week's "Made for you" tracks, built on the account's first visit of the week.

    `tracks` may be empty, which is a normal answer: `signal` (only present on the
    visit that did the building) says whether there was nothing to go on.
    """
    response.headers["Cache-Control"] = "private, no-store"
    return made_for_you.weekly(http_request.state.user_id)


@router.post("/api/discover/weekly/rebuild")
def discover_weekly_rebuild(http_request: Request):
    """Throw this week's list away and draw another."""
    return made_for_you.rebuild(http_request.state.user_id)


@router.post("/api/discover/weekly/{track_id}/dismiss")
def discover_weekly_dismiss(track_id: int, http_request: Request):
    """"Not for me": take the track off the list and never offer it (or its artist) again."""
    if not made_for_you.dismiss(http_request.state.user_id, track_id):
        raise HTTPException(status_code=404, detail="Not on your list")
    return {"dismissed": True}


@router.get("/api/discover/taster")
def discover_taster(http_request: Request, artist: str, apple_id: int | None = None):
    """One preview track to introduce an artist by, for hovering over a discovery card."""
    taster = discovery.artist_taster(
        artist,
        apple_id=str(apple_id) if apple_id else None,
        user_id=http_request.state.user_id,
    )
    if taster is None:
        raise HTTPException(status_code=404, detail="No preview available for that artist")
    return taster
