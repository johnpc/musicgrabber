"""Incomplete albums (Manage, Library): what counts as missing, and where it is put."""

import json
import shutil
import sqlite3
import subprocess
from contextlib import contextmanager

import pytest

from ingest import album_gaps as gaps


def _file(title, number=None, disc=None, *, recording=None, folder="Artists/Act/Album", **more):
    return {"relative_path": f"{folder}/{title}.flac", "title": title, "track_no": number, "disc_no": disc,
            "recording_mbid": recording, "release_mbid": "rel", "artist": "Act", "album": "Album",
            "album_artist": "Act", **more}


def _track(title, number, disc=1, discs=1, **more):
    return {"title": title, "position": str(number), "artist": "Act", "isrc": None, "recording_mbid": None,
            "disc_number": disc, "disc_total": discs, "track_total": 4, "seconds": 200, "video": False, **more}


def _release(*tracks):
    return {"year": "2001", "title": "Album", "tracks": list(tracks)}


FOUR = _release(*(_track(t, n) for n, t in enumerate(("One", "Two", "Three", "Four"), 1)))


def _missing(release, files):
    return [t["title"] for t in gaps._missing(gaps._wanted_tracks(release), files)]


@pytest.mark.parametrize("files, missing", [
    ([_file("One", 1), _file("Two", 2), _file("Four", 4)], ["Three"]),
    ([_file("One", 1), _file("Two", 2), _file("Three", 3)], ["Four"]),              # off the end
    ([_file("One"), _file("Two"), _file("Four")], ["Three"]),                       # no numbers
    ([_file("One", 1), _file("Two", 2), _file("Drei", 3), _file("Four", 4)], []),   # another language
    ([_file("One", 1), _file("Two", 2), _file("Drei"), _file("Four", 4)], []),      # and no number
    ([_file("One", 1), _file("One", 1), _file("Two", 2), _file("Three", 3)], ["Four"]),  # one of them twice
    ([_file("Drei", 3, recording="r3"), _file("Trois", 3, recording="r3"), _file("One", 1), _file("Two", 2)], ["Four"]),
    ([_file("One (2011 Remaster)", 1), _file("Two", 2), _file("Four", 4)], ["Three"]),
    ([_file("One", 1), _file("Two", 2), _file("Xyz", 9, recording="r3"), _file("Four", 4)], []),
])
def test_what_is_missing(files, missing):
    release = _release(*(dict(t, recording_mbid="r3" if t["title"] == "Three" else None) for t in FOUR["tracks"]))
    assert _missing(release, files) == missing


def test_a_title_the_album_repeats_is_not_fetched_twice():
    """The Cure's third disc is the album again without the singing, and its titles do not say so."""
    release = _release(_track("Alone", 1), _track("Warsong", 2), _track("Alone", 1, 2, 2), _track("Endsong", 3))
    assert _missing(release, [_file("Alone", 1), _file("Warsong", 2)]) == ["Endsong"]


def test_songs_joined_in_one_file_are_all_here():
    release = _release(_track("Hard Feelings", 1), _track("Loveless", 2), _track("Supercut", 3), _track("Pig / [silence]", 4),
                       _track("Liability", 5))
    files = [_file("Hard Feelings/Loveless", 1), _file("Supercut", 2), _file("Pig")]
    assert _missing(release, files) == ["Liability"]


def test_videos_and_data_tracks_are_not_missing_songs():
    release = _release(*FOUR["tracks"], _track("Promo", 1, 2, 2, video=True), _track("[data track]", 5))
    assert _missing(release, [_file(t, n) for n, t in enumerate(("One", "Two", "Three", "Four"), 1)]) == []


@pytest.fixture
def library(tmp_path, monkeypatch):
    """A library of one album folder, with its tracklist known and the importer faked."""
    state = {"files": {}, "known": {"rel": {**FOUR, "stale": False, "edition_checks": {"3": []}}},
             "queued": [], "elsewhere": []}
    monkeypatch.setattr(gaps, "_root", lambda user_id: str(tmp_path))
    monkeypatch.setattr(gaps, "_skipped_folders", lambda user_id, root: ["Singles/", "Playlists/"])
    monkeypatch.setattr(gaps.library_index, "album_files", lambda root: state["files"])
    monkeypatch.setattr(gaps.library_index, "find_by_tags", lambda root, artist, title: state["elsewhere"])
    monkeypatch.setattr(gaps, "_tracklists", lambda: state["known"])
    monkeypatch.setattr(gaps, "_filling", lambda: set())
    monkeypatch.setattr(gaps, "get_setting_bool", lambda key, default=False, **_: state.get(key, default))
    from ingest import bulk_import
    monkeypatch.setattr(bulk_import, "start_bulk_import_for_tracks", lambda **kw: state["queued"].append(kw))

    def add(folder, files):
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
        state["files"][(folder, "album")] = files
    state["add"] = add
    return state


def test_only_albums_at_least_half_here_are_listed(library):
    library["add"]("Artists/Act/Album", [_file("One", 1), _file("Two", 2), _file("Three", 3)])
    library["add"]("Singles/Act", [_file("One", 1), _file("Two", 2), _file("Three", 3)])
    library["add"]("Artists/Act/Two songs", [_file("One", 1), _file("Two", 2)])
    library["known"]["big"] = _release(*(_track(f"Song {n}", n) for n in range(1, 9))) | {"stale": False}
    library["add"]("Artists/Act/Barely", [_file(f"Song {n}", n, release_mbid="big") for n in (1, 2, 3)])

    found = gaps.list_gaps(None)
    assert [(a["folder"], a["have"], a["total"], a["missing"][0]["title"]) for a in found["albums"]] == [
        ("Artists/Act/Album", 3, 4, "Four")]
    assert found["checked"] == 2


def test_albums_nobody_has_checked_or_can_check_are_counted_not_guessed(library):
    three = [("One", 1), ("Two", 2), ("Three", 3)]
    library["known"]["none"] = {**_release(), "stale": False}
    library["add"]("Artists/Act/New", [_file(*t, release_mbid="new") for t in three])
    library["add"]("Artists/Act/No answer", [_file(*t, release_mbid="none") for t in three])
    library["add"]("Artists/Act/No ID", [_file(*t, release_mbid=None) for t in three])

    found = gaps.list_gaps(None)
    assert (found["albums"], found["unchecked"], found["unidentified"]) == ([], 1, 2)


def test_fill_puts_the_track_beside_the_others(library, tmp_path):
    library["add"]("Artists/Act/Album", [_file("One", 1), _file("Two", 2), _file("Three", 3)])

    assert gaps.fill_album("u1", "Artists/Act/Album", "Album") == {"queued": 1}
    (job,) = library["queued"]
    assert job["tracks"] == [("Act", "Four")]
    assert job["override_dir"] == str(tmp_path / "Artists/Act/Album")
    assert job["track_positions"][0]["track_number"] == 4
    assert (job["album_title"], job["album_artist"], job["album_release_mbid"]) == ("Album", "Act", "rel")


def test_a_set_filed_by_disc_is_filled_by_disc(library, tmp_path):
    library["known"]["rel"] = {"stale": False, "edition_checks": {"3": []}, **_release(
        *(_track(t, n, 1, 3) for n, t in enumerate(("One", "Two", "Three"), 1)),
        _track("Four", 1, 2, 3), _track("Five", 1, 3, 3))}
    library["add"]("Artists/Act/Album", [
        _file("One", 1, 1, folder="Artists/Act/Album/CD 01"), _file("Two", 2, 1, folder="Artists/Act/Album/CD 01"),
        _file("Four", 1, 2, folder="Artists/Act/Album/CD 02")])

    assert gaps.fill_album(None, "Artists/Act/Album", "Album") == {"queued": 2}
    assert {j["override_dir"]: j["tracks"][0][1] for j in library["queued"]} == {
        str(tmp_path / "Artists/Act/Album/CD 01"): "Three", str(tmp_path / "Artists/Act/Album/CD 03"): "Five"}


def test_a_complete_album_or_one_already_filling_is_refused(library, monkeypatch):
    library["add"]("Artists/Act/Album", [_file("One", 1), _file("Two", 2), _file("Three", 3)])
    from ingest import bulk_import

    def busy(**_):
        raise sqlite3.IntegrityError
    monkeypatch.setattr(bulk_import, "start_bulk_import_for_tracks", busy)
    with pytest.raises(gaps.AlbumGapError) as already:
        gaps.fill_album(None, "Artists/Act/Album", "Album")
    assert already.value.status == 409
    with pytest.raises(gaps.AlbumGapError) as unknown:
        gaps.fill_album(None, "../elsewhere", "Album")
    assert unknown.value.status == 404


def test_a_song_owned_elsewhere_counts_only_when_the_setting_says_so(library):
    library["add"]("Artists/Act/Album", [_file("One", 1), _file("Two", 2), _file("Three", 3)])
    library["elsewhere"] = ["Singles/Act/Four.flac"]
    assert len(gaps.list_gaps(None)["albums"]) == 1
    library["album_tracks_from_library"] = True
    assert gaps.list_gaps(None)["albums"] == []


def test_deluxe_tags_do_not_offer_extras_for_a_complete_standard_edition(library, monkeypatch):
    folder = "Artists/Act/Album"
    library["add"](folder, [_file("One", 1), _file("Two", 2), _file("Three", 3)])
    library["known"]["rel"].pop("edition_checks")

    assert gaps.list_gaps(None)["unchecked"] == 1
    with pytest.raises(gaps.AlbumGapError, match="confirm which edition") as unchecked:
        gaps.fill_album(None, folder, "Album")
    assert unchecked.value.status == 409

    conn = sqlite3.connect(":memory:")
    conn.execute("""CREATE TABLE album_tracklists (release_mbid TEXT PRIMARY KEY, year TEXT, title TEXT,
                 tracks TEXT, edition_checks TEXT, fetched_at TIMESTAMP)""")

    @contextmanager
    def connection():
        yield conn

    def fetch(release):
        tracks = FOUR["tracks"] if release == "rel" else FOUR["tracks"][:3]
        return {**_release(*tracks), "release_group_mbid": "group"}

    monkeypatch.setattr(gaps, "db_conn", connection)
    monkeypatch.setattr(gaps, "fetch_album_release", fetch)
    monkeypatch.setattr(gaps, "browse_album_editions",
                        lambda group: [("standard", fetch("standard")), ("rel", fetch("rel"))])
    monkeypatch.setitem(gaps._checks, "root", {"done": 0, "total": 0, "error": None})
    try:
        gaps._check(None, "root")
        edition_checks = conn.execute("SELECT edition_checks FROM album_tracklists").fetchone()
        assert edition_checks
        library["known"]["rel"]["edition_checks"] = json.loads(edition_checks[0])
    finally:
        conn.close()
    assert gaps._checks["root"]["done"] == 1

    result = gaps.list_gaps(None)
    assert result["unchecked"] == 0 and result["complete_other_edition"] == 1
    assert result["albums"] == []
    assert [track["title"] for track in result["edition_extras"][0]["missing"]] == ["Four"]
    with pytest.raises(gaps.AlbumGapError, match="complete edition"):
        gaps.fill_album(None, folder, "Album")
    assert library["queued"] == []
    assert gaps.fill_album(None, folder, "Album", include_extras=True) == {"queued": 1}
    assert library["queued"][0]["tracks"] == [("Act", "Four")]


def test_same_track_count_does_not_hide_a_real_gap(library):
    library["known"]["rel"]["edition_checks"]["3"] = [_release(*FOUR["tracks"][:3])]
    library["add"]("Artists/Act/Album", [_file("One", 1), _file("Two", 2), _file("Four", 4)])
    result = gaps.list_gaps(None)
    assert result["complete_other_edition"] == 0
    assert [track["title"] for track in result["albums"][0]["missing"]] == ["Three"]


def test_empty_edition_refetch_keeps_a_good_tracklist(library, monkeypatch):
    library["add"]("Artists/Act/Album", [_file("One", 1), _file("Two", 2), _file("Three", 3)])
    library["known"]["rel"].pop("edition_checks")
    conn = sqlite3.connect(":memory:")
    conn.execute("""CREATE TABLE album_tracklists (release_mbid TEXT PRIMARY KEY, year TEXT, title TEXT,
                 tracks TEXT, edition_checks TEXT, fetched_at TIMESTAMP)""")
    conn.execute("INSERT INTO album_tracklists VALUES ('rel', '2001', 'Album', ?, '{}', '2001-01-01')",
                 (json.dumps(FOUR["tracks"]),))

    @contextmanager
    def connection():
        yield conn

    monkeypatch.setattr(gaps, "db_conn", connection)
    monkeypatch.setattr(gaps, "fetch_album_release", lambda _: _release())
    monkeypatch.setitem(gaps._checks, "root", {"done": 0, "total": 0, "error": None})
    try:
        gaps._check(None, "root")
        tracks, editions = conn.execute("SELECT tracks, edition_checks FROM album_tracklists").fetchone()
        assert json.loads(tracks) == FOUR["tracks"]
        assert json.loads(editions) == {}
    finally:
        conn.close()


def test_standard_edition_with_one_extra_stays_complete(library, monkeypatch):
    big = _release(*FOUR["tracks"], _track("Bonus A", 5), _track("Bonus B", 6))
    big["release_group_mbid"] = "group"
    library["known"]["rel"] = {**big, "stale": False}
    library["add"]("Artists/Act/Album", [_file(t["title"], n) for n, t in enumerate(big["tracks"][:5], 1)])
    album = gaps._library_albums(None)[0]
    monkeypatch.setattr(gaps, "browse_album_editions", lambda group: [("standard", FOUR)])
    assert gaps.list_gaps(None)["unchecked"] == 1
    library["known"]["rel"]["edition_checks"] = gaps._check_editions("rel", big, [album], {})

    result = gaps.list_gaps(None)
    assert result["albums"] == []
    assert [track["title"] for track in result["edition_extras"][0]["missing"]] == ["Bonus B"]
    assert (result["edition_extras"][0]["complete_tracks"], result["edition_extras"][0]["extra_tracks"]) == (4, 1)


def test_a_title_the_bigger_edition_repeats_is_not_an_extra_you_own(library):
    big = _release(*FOUR["tracks"], _track("One", 5), _track("Bonus", 6))
    library["known"]["rel"] = {**big, "stale": False, "edition_checks": {"4": [FOUR]}}
    library["add"]("Artists/Act/Album", [_file(t["title"], n) for n, t in enumerate(FOUR["tracks"], 1)])

    album = gaps.list_gaps(None)["edition_extras"][0]
    assert [track["title"] for track in album["missing"]] == ["Bonus"]
    assert album["have"] == 5 and album["complete_tracks"] == 4 and album["extra_tracks"] == 0


def test_a_sampler_does_not_make_an_unfinished_album_complete(library):
    songs = [_track(f"Song {n}", n) for n in range(1, 13)]
    library["known"]["rel"] = {**_release(*songs), "stale": False, "edition_checks": {"10": [_release(*songs[:3])]}}
    library["add"]("Artists/Act/Album", [_file(t["title"], n) for n, t in enumerate(songs[:10], 1)])

    result = gaps.list_gaps(None)
    assert [track["title"] for track in result["albums"][0]["missing"]] == ["Song 11", "Song 12"]
    assert result["albums"][0]["complete_tracks"] == 0
    assert result["edition_extras"] == []


@pytest.mark.parametrize("title,artist,duration,matches", [
    ("One (Remastered)", "Act", 203, True),
    ("One", "Act", 204, False),
    ("One", "Act", None, False),
    ("One (Live)", "Act", 200, False),
    ("One", "Tribute Act", 200, False),
])
def test_duration_corroborates_title_and_artist_when_recording_ids_differ(title, artist, duration, matches):
    tracks = [dict(_track("One", 1), track_number=1, recording_mbid="standard-recording")]
    files = [dict(_file(title, recording="expanded-recording"), artist=artist, duration=duration)]
    assert gaps._same_edition_tracks(tracks, files) is matches


def test_browse_editions_follows_pages_and_reads_recordings(monkeypatch):
    import httpx
    from metadata import releases

    offsets = []
    official = {"id": "standard", "status": "Official", "media": [
        {"format": "CD", "position": 1, "tracks": [
            {"title": "One", "position": 1, "recording": {"id": "recording"}},
        ]},
    ]}
    dvd = {"id": "video", "status": "Official", "media": [{"format": "DVD-Video"}]}

    def get(url, *, params, **_):
        offsets.append(params["offset"])
        page = [dvd] * 50 if params["offset"] == 0 else [official]
        return httpx.Response(200, json={"release-count": 51, "releases": page})

    monkeypatch.setattr(releases, "_mb_get_with_retry", get)
    [(edition_id, standard)] = releases.browse_album_editions("group")
    assert (edition_id, standard["tracks"][0]["recording_mbid"], offsets) == ("standard", "recording", [0, 50])


def test_a_check_gives_up_when_musicbrainz_does(library, monkeypatch):
    for n in range(8):
        library["add"](f"Artists/Act/{n}", [_file(t, i, release_mbid=f"r{n}") for i, t in enumerate("abc", 1)])
    asked = []

    def down(release):
        asked.append(release)
        raise gaps.MusicBrainzUnavailable
    monkeypatch.setattr(gaps, "fetch_album_release", down)
    monkeypatch.setitem(gaps._checks, "root", {"done": 0, "total": 0, "error": None})
    gaps._check(None, "root")
    assert len(asked) == gaps.ALBUM_GAP_GIVE_UP_AFTER
    assert gaps._checks["root"]["finished"] and "MusicBrainz" in gaps._checks["root"]["error"]


def test_the_page_is_kept_from_peons_and_wired_up():
    from app_source import ROOT
    html = (ROOT / "static/index.html").read_text(encoding="utf-8")
    panel = html[html.index('id="libraryManagePanel"'):html.index('id="m3uFilesPanel"')]
    assert 'id="albumGapsList"' in panel and 'data-value="incomplete"' in panel
    assert "js/album-gaps.js" in html
    routes = (ROOT / "routes/library.py").read_text(encoding="utf-8")
    assert routes.count("_forbid_peons(http_request, _NO_LIBRARY)") == 3


@pytest.mark.ui
@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
@pytest.mark.parametrize("size,extra,missing,line", [
    (0, 0, 3, "9 of 12 tracks"),
    (12, 0, 9, "Complete album, 12 tracks. A bigger edition has 9 more."),
    (12, 1, 1, "Complete album, 12 tracks, plus 1 extra. A bigger edition has 1 more."),
    (12, 3, 6, "Complete album, 12 tracks, plus 3 extras. A bigger edition has 6 more."),
])
def test_each_album_says_what_is_here_and_what_a_bigger_edition_adds(size, extra, missing, line):
    from app_source import ROOT
    js = (ROOT / "static/js/album-gaps.js").read_text(encoding="utf-8")
    start = js.index("function _albumGapSummary(")
    body = js[start:js.index("function renderAlbumGaps(")]
    album = {"complete_tracks": size, "extra_tracks": extra, "have": 9, "total": 9 + missing, "missing": [{}] * missing}
    out = subprocess.run(["node", "-e", f"{body}\nconsole.log(_albumGapSummary({json.dumps(album)}))"],
                         capture_output=True, text=True, check=True, timeout=30).stdout
    assert out.strip() == line
