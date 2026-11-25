"""
MusicGrabber - MusicBrainz tags

Which MusicBrainz identifiers (and, with full tags on, which release details)
a downloaded track should carry. The writing is metadata.tags; this decides
what to write, and above all which release's album ID, because Navidrome and
friends group an album by that ID before anything else (GitLab #114). One
wrong album ID on one track is one album shown twice.
"""

import threading
from collections import OrderedDict
from pathlib import Path

from core.constants import AUDIO_EXTENSIONS, TIMEOUT_MUSICBRAINZ_ARTIST, VERSION
from core.settings import get_setting_bool
from metadata.musicbrainz import MusicBrainzUnavailable, _mb_get_with_retry
from metadata.tags import read_musicbrainz_album_id
from toolkit.matching import normalise_string

# Every track of an album asks about the same release, so remember a few.
_RELEASE_CACHE: "OrderedDict[str, dict]" = OrderedDict()
_RELEASE_CACHE_SIZE = 32
_RELEASE_CACHE_LOCK = threading.Lock()
# Enough neighbours to find one carrying an ID, without reading a box set.
_NEIGHBOUR_LIMIT = 50


def full_tags_enabled() -> bool:
    return get_setting_bool("musicbrainz_full_tags", False)


def fetch_release_for_tags(release_mbid: str) -> dict | None:
    """The release as MusicBrainz serves it, tracks, credits and labels included.

    One request per release per process; failures are not remembered, so a
    MusicBrainz wobble costs one track its IDs rather than the album.
    """
    release_mbid = (release_mbid or "").strip()
    if not release_mbid:
        return None
    with _RELEASE_CACHE_LOCK:
        if release_mbid in _RELEASE_CACHE:
            _RELEASE_CACHE.move_to_end(release_mbid)
            return _RELEASE_CACHE[release_mbid]
    headers = {"User-Agent": f"MusicGrabber/{VERSION} (https://gitlab.com/g33kphr33k/musicgrabber)"}
    try:
        response = _mb_get_with_retry(
            f"https://musicbrainz.org/ws/2/release/{release_mbid}",
            params={"inc": "recordings+isrcs+artist-credits+release-groups+labels+aliases", "fmt": "json"},
            headers=headers, timeout=TIMEOUT_MUSICBRAINZ_ARTIST,
        )
        if response.status_code != 200:
            print(f"MusicBrainz release {release_mbid} for tagging: HTTP {response.status_code}")
            return None
        data = response.json()
    except (MusicBrainzUnavailable, ValueError) as exc:
        print(f"MusicBrainz release {release_mbid} for tagging unavailable: {exc}")
        return None
    with _RELEASE_CACHE_LOCK:
        _RELEASE_CACHE[release_mbid] = data
        while len(_RELEASE_CACHE) > _RELEASE_CACHE_SIZE:
            _RELEASE_CACHE.popitem(last=False)
    return data


def _credit_ids(credits: list) -> list[str]:
    return [((c.get("artist") or {}).get("id") or "") for c in credits or [] if isinstance(c, dict)
            if (c.get("artist") or {}).get("id")]


def _credit_sort_name(credits: list) -> str:
    return "".join(
        ((c.get("artist") or {}).get("sort-name") or c.get("name") or "") + (c.get("joinphrase") or "")
        for c in credits or [] if isinstance(c, dict)
    ).strip()


def track_title_keys(track: dict) -> set[str]:
    """The names a release track answers to, normalised: its own title as the
    release prints it, and its recording's. They differ more than you would
    think: "Plastic Love" on an English-language pressing is プラスティック・ラブ
    as a recording, and "War Pigs" is the medley "War Pigs / Luke's Wall"
    (GitLab #114). A file named either way is that track."""
    names = {normalise_string(track.get("title") or ""),
             normalise_string((track.get("recording") or {}).get("title") or "")}
    names.discard("")
    return names


def _find_track(release: dict, recording_mbid: str | None, track_title: str | None,
                track_number: int | None, disc_number: int | None) -> tuple[dict | None, dict | None]:
    """(track, medium) for this track on the release, or (None, None).

    The recording ID is proof; a position is good enough when the job got its
    position from this very release; a title has to be the only one of its name.
    """
    media = release.get("media") or []
    entries = [(track, medium) for medium in media for track in medium.get("tracks") or []]
    if recording_mbid:
        for track, medium in entries:
            if (track.get("recording") or {}).get("id") == recording_mbid:
                return track, medium
    if track_number and (disc_number or len(media) == 1):
        for track, medium in entries:
            if medium.get("position", 1) == (disc_number or 1) and track.get("position") == track_number:
                return track, medium
    wanted = normalise_string(track_title or "")
    if wanted:
        named = [(t, m) for t, m in entries if wanted in track_title_keys(t)]
        if len(named) == 1:
            return named[0]
    return None, None


def release_tags(release: dict, *, recording_mbid: str | None = None, isrc: str | None = None,
                 track_title: str | None = None, track_number: int | None = None,
                 disc_number: int | None = None, full: bool = False,
                 found: tuple[dict, dict] | None = None) -> dict:
    """The tags this release gives a track: its album IDs always, and the track's
    own IDs when the track can be found on it. *found* is (track, medium) when
    the caller already knows which, such as a recording the release carries twice."""
    group = release.get("release-group") or {}
    tags = {
        "musicbrainz_albumid": release.get("id"),
        "musicbrainz_releasegroupid": group.get("id"),
        "musicbrainz_albumartistid": _credit_ids(release.get("artist-credit")),
        "musicbrainz_trackid": recording_mbid,
        "isrc": isrc,
    }
    track, medium = found or _find_track(release, recording_mbid, track_title, track_number, disc_number)
    if track:
        recording = track.get("recording") or {}
        credits = track.get("artist-credit") or recording.get("artist-credit") or release.get("artist-credit")
        isrcs = [code for code in recording.get("isrcs") or [] if code]
        tags.update({
            "musicbrainz_trackid": recording.get("id") or recording_mbid,
            "musicbrainz_releasetrackid": track.get("id"),
            "musicbrainz_artistid": _credit_ids(credits),
            "isrc": isrc if (isrc and (not isrcs or isrc in isrcs)) else (isrcs[0] if isrcs else None),
        })
    if full:
        labels = release.get("label-info") or []
        types = [group.get("primary-type")] + list(group.get("secondary-types") or [])
        tags.update({
            "label": list(dict.fromkeys((i.get("label") or {}).get("name") for i in labels if (i.get("label") or {}).get("name"))),
            "catalognumber": list(dict.fromkeys(i.get("catalog-number") for i in labels if i.get("catalog-number"))),
            "barcode": release.get("barcode"),
            "releasecountry": release.get("country"),
            "releasestatus": (release.get("status") or "").lower() or None,
            "releasetype": [t.lower() for t in types if t],
            "media": (medium or {}).get("format") if medium else None,
            "originaldate": group.get("first-release-date"),
            "albumartistsort": _credit_sort_name(release.get("artist-credit")),
        })
        if track:
            recording = track.get("recording") or {}
            tags["artistsort"] = _credit_sort_name(
                track.get("artist-credit") or recording.get("artist-credit") or release.get("artist-credit"))
    return {key: value for key, value in tags.items() if value}


def folder_album_id(folder: Path, exclude: Path | None = None) -> tuple[bool, str | None]:
    """(holds audio already, the album ID its tracks carry) for an album folder.

    What the tracks already there say wins over anything we might look up,
    because they are what the music server groups by. A folder of tracks with
    no album ID stays that way: a new track carrying one would be filed as an
    album of its own.
    """
    try:
        files = sorted(p for p in folder.iterdir()
                       if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS and p != exclude)
    except OSError:
        return False, None
    for path in files[:_NEIGHBOUR_LIMIT]:
        album_id = read_musicbrainz_album_id(path)
        if album_id:
            return True, album_id
    return bool(files), None


def tags_for_download(*, album_folder: Path | None, album_release_mbid: str | None,
                      recording_mbid: str | None, isrc: str | None, track_title: str | None,
                      track_number: int | None, disc_number: int | None,
                      replacing: Path | None = None) -> dict:
    """The MusicBrainz tags for a track about to be placed in the library.

    *album_folder* is the album folder it is going to, or None for Singles,
    playlists and the like. *album_release_mbid* is the release whose album the
    track is tagged with, or None when its album tag is not MusicBrainz's (a
    playlist name, a source's own album, nothing). In an album folder that
    already holds tracks, those tracks decide the album ID instead.
    """
    release_mbid = album_release_mbid
    if album_folder is not None:
        occupied, neighbour_id = folder_album_id(album_folder, exclude=replacing)
        if occupied:
            release_mbid = neighbour_id
    full = full_tags_enabled()
    release = fetch_release_for_tags(release_mbid) if release_mbid else None
    if release:
        return release_tags(
            release, recording_mbid=recording_mbid, isrc=isrc, track_title=track_title,
            track_number=track_number, disc_number=disc_number, full=full,
        )
    # A release we know but MusicBrainz will not describe right now still gets
    # its album ID: that is the one that holds the album together, and its
    # neighbours already carry it.
    return {key: value for key, value in
            {"musicbrainz_albumid": release_mbid, "musicbrainz_trackid": recording_mbid,
             "isrc": isrc}.items() if value}
