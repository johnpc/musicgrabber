"""
MusicGrabber - Discovery routes

Similar-artist exploration and the Find New Artists rows.
"""

from fastapi import APIRouter, HTTPException, Request

from core.models import ExploreRequest
from library import discovery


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


@router.get("/api/discover/taster")
def discover_taster(http_request: Request, artist: str, deezer_id: int | None = None):
    """One preview track to introduce an artist by, for hovering over a discovery card."""
    taster = discovery.artist_taster(
        artist,
        deezer_id=deezer_id,
        user_id=http_request.state.user_id,
    )
    if taster is None:
        raise HTTPException(status_code=404, detail="No preview available for that artist")
    return taster
