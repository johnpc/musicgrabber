"""
Prowlarr and SABnzbd: whole albums from Usenet.

Fast, no-network tests. Prowlarr and SABnzbd are stood in for, and releases
are folders under tmp_path. The release names are real ones, from a search for
George Michael's Faith on 2026-10-22, because scene naming is the whole game.
"""

import errno
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from toolkit import prowlarr as prowlarr_client  # noqa: E402
from toolkit import release_files, sabnzbd  # noqa: E402
from toolkit.release_files import _title_from_filename, audio_files, match_tracklist, read_track  # noqa: E402
from sources import prowlarr  # noqa: E402

FLAC = [{"id": 3000}, {"id": 3040}]
MP3 = [{"id": 3000}, {"id": 3010}]


def _release(title, categories=FLAC, indexer="omgwtfnzbs.org", indexer_id=12, guid=None):
    return {
        "title": title, "categories": categories, "indexer": indexer,
        "indexerId": indexer_id, "guid": guid or f"guid:{title}", "protocol": "usenet",
    }


FAITH = [
    _release("George_Michael-Faith-LP-32BIT-WAVPACK-2010-REETKEVER"),
    _release("George Michael-Faith-2026,CD,FLAC", indexer="NzbPlanet", indexer_id=1),
    _release("George_Michael-Faith-(651119_6)-VINYL-FLAC-1987-WRE"),
    _release("George_Michael-True_Faith-WEB-2011-gnvr", categories=MP3),
    _release("George_Michael-Faith-(EPC_460000_2)-CD-FLAC-1987-YARD"),
    _release("George_Michael-Faith-(Remastered)-2CD-2010-C4", categories=MP3),
    _release("George_Michael-Faith-1987-DNR", categories=MP3),
    _release("George Michael - Faith Remastered 2CD FLAC 2010 PERFECT"),
    _release("George_Michael-Faith-WEB-1987-ENTiTLED_iNT", categories=MP3),
]


# --- Reading release names ---

def test_releases_are_tried_cd_flac_first_and_vinyl_last():
    ranked = prowlarr_client.rank_releases(FAITH, "George Michael", "Faith")

    assert [r["title"] for r in ranked] == [
        # The plain album in CD FLAC, in Prowlarr's own order...
        "George Michael-Faith-2026,CD,FLAC",
        "George_Michael-Faith-(EPC_460000_2)-CD-FLAC-1987-YARD",
        # ...then its special editions, then MP3, and vinyl after everything.
        "George Michael - Faith Remastered 2CD FLAC 2010 PERFECT",
        "George_Michael-Faith-1987-DNR",
        "George_Michael-Faith-WEB-1987-ENTiTLED_iNT",
        "George_Michael-Faith-(Remastered)-2CD-2010-C4",
        "George_Michael-Faith-LP-32BIT-WAVPACK-2010-REETKEVER",
        "George_Michael-Faith-(651119_6)-VINYL-FLAC-1987-WRE",
    ]


def test_another_song_with_the_album_in_its_name_is_not_the_album():
    assert prowlarr_client.describe_release(FAITH[3], "George Michael", "Faith") is None
    assert prowlarr_client.describe_release(_release("George_Michael-Faithful-CD-FLAC-1990-X"), "George Michael", "Faith") is None


def test_another_artist_is_not_the_album():
    assert prowlarr_client.describe_release(_release("Faith_No_More-Faith-CD-FLAC-1990-X"), "George Michael", "Faith") is None


@pytest.mark.parametrize("title,label", [
    ("George_Michael-Faith-(EPC_460000_2)-CD-FLAC-1987-YARD", "CD FLAC"),
    ("George Michael-Faith-2026,CD,FLAC", "CD FLAC"),
    ("George_Michael-Faith-WEB-FLAC-24BIT-2021-X", "WEB FLAC 24-bit"),
    ("George_Michael-Faith-LP-32BIT-WAVPACK-2010-REETKEVER", "Vinyl WavPack 32-bit"),
    ("George_Michael-Faith-(651119_6)-VINYL-FLAC-1987-WRE", "Vinyl FLAC"),
])
def test_every_release_says_whether_it_is_cd_web_or_vinyl(title, label):
    assert prowlarr_client.describe_release(_release(title), "George Michael", "Faith")["label"] == label


def test_untagged_posts_are_cd_by_convention():
    described = prowlarr_client.describe_release(FAITH[6], "George Michael", "Faith")
    assert (described["source"], described["format"]) == ("CD", "MP3")


@pytest.mark.parametrize("title", [
    "George_Michael-Faith-Live-CD-FLAC-1988-X",
    "George_Michael-Faith-Remixes-WEB-2011-X",
    "George_Michael-Faith-Instrumentals-WEB-2011-X",
    "George_Michael-Faith-5.1-DTS-1987-X",
    "George_Michael-Faith-6_Channels-SACD-1987-X",
    "George_Michael-Faith-CD-FLAC-IMAGE-1987-X",
])
def test_live_remixed_surround_and_image_releases_are_left_out(title):
    assert prowlarr_client.describe_release(_release(title), "George Michael", "Faith") is None


@pytest.mark.parametrize("title", [
    "Eagles.Hotel.California.1976.1080p.PURE.MBluRay.x264-TREBLE",
    "Eagles.Hotel.California.1976.COMPLETE.MBLURAY-MIDDLE",
    "Eagles.Hotel.California.40th.Anniversary.BluRay.Music-BD25",
])
def test_concert_films_and_video_discs_are_left_out(title):
    """Real posts from the audio category, 2026-10-22: gigabytes of video with
    no audio file in them to import."""
    assert prowlarr_client.describe_release(_release(title), "Eagles", "Hotel California") is None


def test_the_artist_is_the_albums_even_when_the_first_track_has_a_guest():
    assert prowlarr_client.describe_release(
        _release("Snoop_Doggy_Dogg-Doggystyle-US_Retail-CD-FLAC-1993-THEVOiD"),
        "Snoop Doggy Dogg featuring Dat Nigga Daz", "Doggystyle",
    )


GRACE = [
    # Real posts from a search for Jeff Buckley's Grace on 2026-10-23, in Prowlarr's order.
    _release("Jeff_Buckley-The_Grace-EP-16BIT-WEB-FLAC-1996-OBZEN"),
    _release("Jeff_Buckley-Grace_Around_The_World-16BIT-WEB-FLAC-2009-OBZEN"),
    _release("Jeff_Buckley-Grace-24-192-WEB-FLAC-REMASTERED-2015-OBZEN"),
    _release("Jeff_Buckley_-_Grace-1994-FAF_INT", categories=MP3),
    _release("Jeff_Buckley-Grace-REMASTERED-2CD-FLAC-2016-NBFLAC"),
    _release("Jeff_Buckley-Grace-2CD-Remastered-2016-gF", categories=MP3),
    _release("Jeff_Buckley-Grace-CD-FLAC-1994-AUDIO"),
    _release("Jeff_Buckley-Grace-(Legacy_Edition)-2CD-2004-RNS", categories=MP3),
    _release("Jeff_Buckley-The_Grace_EPs-5CD-2011-VBRV0", categories=MP3),
]


def test_an_album_title_has_to_stop_where_the_name_says_it_does():
    """Grace Around the World is a live album, and the Grace EPs are EPs. Both
    used to count as Grace, and the EP was first in line for a grab."""
    ranked = prowlarr_client.rank_releases(GRACE, "Jeff Buckley", "Grace")

    assert [r["title"] for r in ranked] == [
        "Jeff_Buckley-Grace-CD-FLAC-1994-AUDIO",
        "Jeff_Buckley-Grace-REMASTERED-2CD-FLAC-2016-NBFLAC",
        "Jeff_Buckley-Grace-24-192-WEB-FLAC-REMASTERED-2015-OBZEN",
        "Jeff_Buckley_-_Grace-1994-FAF_INT",
        "Jeff_Buckley-Grace-2CD-Remastered-2016-gF",
        "Jeff_Buckley-Grace-(Legacy_Edition)-2CD-2004-RNS",
    ]


@pytest.mark.parametrize("title,artist,album", [
    ("George Michael - Faith Remastered 2CD FLAC 2010 PERFECT", "George Michael", "Faith"),
    ("George Michael-Faith-2026,CD,FLAC", "George Michael", "Faith"),
    ("Snoop_Doggy_Dogg-Doggystyle-US_Retail-CD-FLAC-1993-THEVOiD", "Snoop Doggy Dogg", "Doggystyle"),
    ("The_Velvet_Underground_And_Nico-The_Velvet_Underground_And_Nico-(3715319)-Remastered-CD-FLAC-2012-k4",
     "The Velvet Underground & Nico", "The Velvet Underground & Nico"),
    ("Taylor_Swift-Speak_Now_(Taylors_Version)-3LP-24BIT-FLAC-2023-REETKEVER", "Taylor Swift", "Speak Now (Taylors Version)"),
    ("Jeff Buckley - Grace 1994 FLAC", "Jeff Buckley", "Grace"),
    ("Jeff Buckley - Grace Legacy Edition", "Jeff Buckley", "Grace"),
])
def test_tags_after_the_title_are_not_more_of_the_title(title, artist, album):
    assert prowlarr_client.describe_release(_release(title), artist, album)


@pytest.mark.parametrize("title", [
    "Jeff_Buckley-Grace_Around_The_World-16BIT-WEB-FLAC-2009-OBZEN",
    "Jeff_Buckley-Grace_Vol_2-WEB-FLAC-2020-X",
    "Jeff_Buckley-The_Grace-EP-16BIT-WEB-FLAC-1996-OBZEN",
    "Jeff_Buckley-Grace-(CDM)-1994-X",
])
def test_more_title_or_an_ep_is_not_the_album(title):
    assert prowlarr_client.describe_release(_release(title), "Jeff Buckley", "Grace") is None


def test_a_live_album_may_be_live():
    assert prowlarr_client.describe_release(
        _release("Queen-Live_Killers-CD-FLAC-1979-X"), "Queen", "Live Killers",
    ) is not None


def test_names_match_whatever_the_poster_did_with_the_and_ampersands():
    assert prowlarr_client.describe_release(_release("Prodigy-Dig_Your_Own_Hole-CD-FLAC-1997-X"), "The Prodigy", "Dig Your Own Hole")
    assert prowlarr_client.describe_release(_release("Simon_and_Garfunkel-Bookends-CD-FLAC-1968-X"), "Simon & Garfunkel", "Bookends")
    assert prowlarr_client.describe_release(_release("George Michael - 1987 - Faith [FLAC]"), "George Michael", "Faith")


# A compilation, or a DJ mix MusicBrainz credits to the DJ, is posted under VA,
# a series, or its title alone. These are the real names indexers gave.
@pytest.mark.parametrize("title,artist,album", [
    ("VA-Deep_And_Chilled_Euphoria_(Mixed_By_Red_Jerry)-(TTVCD3164)-2CD-FLAC-2001-YUK", "Red Jerry", "Deep & Chilled Euphoria"),
    ("Deep & Chilled EUPHORIA", "Red Jerry", "Deep & Chilled Euphoria"),
    ("Transcendental Euphoria: Mixed By Dave Pearce", "Dave Pearce", "Transcendental Euphoria"),
    ("Va_hard_house-euphoria__mixed_by_lisa_lashes_cd_2000-tclub", "Lisa Lashes", "Hard House Euphoria"),
    ("VA-Pure_Euphoria-Mat_Darey-2000-FLAC-tracks_.cue", "Matt Darey", "Pure Euphoria"),
    ("Ministry of Sound - Ibiza Annual 2012 [EAC - FLAC](oan)", "Various Artists", "Ibiza Annual 2012"),
    ("VA / Ministry Of Sound - Ibiza Annual 2014 (2014) MP3, 320 Кбит/c", "Various Artists", "Ibiza Annual 2014"),
    ("VA-Ministry_Of_Sound-Ibiza_Annual_2014-2CD-2014-VOiCE", "Various Artists", "Ibiza Annual 2014"),
])
def test_a_compilation_goes_by_va_a_series_or_its_title(title, artist, album):
    assert prowlarr_client.describe_release(_release(title), artist, album, various=True)
    # Anybody else's album has to lead with its artist.
    assert prowlarr_client.describe_release(_release(title), artist, album) is None


@pytest.mark.parametrize("title,artist,album", [
    ("Ibiza Euphoria - Mixed By Dave Pearce  - 2001 -FLAC", "Matt Darey", "Ibiza Euphoria"),
    ("VA-The_Ibiza_Annual_(Mixed_By_Judge_Jules_And_Tall_Paul)-2CD-FLAC-1999-X", "Judge Jules & Boy George", "The Ibiza Annual"),
])
def test_another_djs_mix_is_another_album(title, artist, album):
    assert prowlarr_client.describe_release(_release(title), artist, album, various=True) is None


@pytest.mark.parametrize("title", [
    "VA-Ibiza_Annual_Opening_Party_2017-(HUGHCOMP_159)-WEB-2017-BB8",
    "VA-Best_Of_Ibiza_Annual-WEB-2017-X",
    "VA-Move_Ibiza_Radio_Annual-(ROD0010)-WEB-FLAC-2023-HRDT",
])
def test_a_compilations_title_still_has_to_be_all_of_a_part(title):
    assert prowlarr_client.describe_release(_release(title), "Various Artists", "Ibiza Annual", various=True) is None


def test_two_cds_are_two_discs_not_a_cd_single():
    assert prowlarr_client.describe_release(
        _release("VA - Ibiza Euphoria - Mixed by Matt Darey [2 CDs] -=[320 kbps]=-", categories=[]),
        "Matt Darey", "Ibiza Euphoria", various=True,
    )["label"] == "CD MP3"


SAB = {"protocol": "usenet", "enable": True, "name": "SABnzbd", "implementation": "Sabnzbd"}
QBIT = {"protocol": "torrent", "enable": True, "name": "qBittorrent", "implementation": "QBittorrent"}
NZBGET = {"protocol": "usenet", "enable": True, "name": "NZBGet", "implementation": "Nzbget"}
USENET, TORRENT = {"protocol": "usenet", "enable": True}, {"protocol": "torrent", "enable": True}


@pytest.mark.parametrize("clients,indexers,ok,warned,said", [
    ([SAB], [USENET, TORRENT], True, False, "1 Usenet indexer, sending grabs to SABnzbd."),
    ([QBIT], [TORRENT, TORRENT], True, False, "2 torrent indexers, sending grabs to qBittorrent."),
    ([{**QBIT, "enable": False}], [TORRENT], False, False, "none of its indexers has a download client"),
    # Prowlarr grabs to NZBGet happily; MusicGrabber would then wait for SABnzbd for ever.
    ([NZBGET], [USENET], False, False, "sends Usenet grabs to NZBGet, which MusicGrabber cannot watch"),
    ([SAB, NZBGET, QBIT], [USENET, TORRENT], True, True, "can also send Usenet grabs to NZBGet"),
])
def test_prowlarr_is_usable_with_either_kind_of_client(monkeypatch, clients, indexers, ok, warned, said):
    answers = {"/api/v1/system/status": {"version": "2.6.5"}, "/api/v1/downloadclient": clients,
               "/api/v1/indexer": indexers}

    class Response:
        def __init__(self, path):
            self.path = path

        def json(self):
            return answers[self.path]
    monkeypatch.setattr(prowlarr_client, "_request", lambda method, path, **kw: Response(path))

    usable, message, warning = prowlarr_client.check_connection("http://prowlarr", "key")
    assert usable is ok and warning is warned and said in message


def test_torrents_are_left_out_of_a_usenet_search(monkeypatch):
    class Response:
        def json(self):
            return [FAITH[1], {**FAITH[4], "protocol": "torrent"}]
    monkeypatch.setattr(prowlarr_client, "_request", lambda *a, **k: Response())
    assert [r["title"] for r in prowlarr_client.search_releases("George Michael Faith")] == [FAITH[1]["title"]]


# --- What is in a release ---

def _track(title, n=None, disc=None, lossless=True, path=None, seconds=200):
    return {"path": Path(path or f"/r/{n or 0:02}-{title}.flac"), "title": title, "track": n,
            "disc": disc, "lossless": lossless, "seconds": seconds, "quality": "FLAC 16/44.1",
            "album": "", "year": "", "audio": True}


def test_each_title_gets_its_file_and_a_remix_never_stands_in_for_the_original():
    tracks = [_track("Hard Day (Shep Pettibone Mix)", 3, disc=2), _track("Faith", 1), _track("Hard Day", 5)]
    picks = match_tracklist(tracks, ["Faith", "Hard Day", "Hard Day (Shep Pettibone remix)"])

    assert {i: t["title"] for i, (t, _c) in picks.items()} == {
        0: "Faith", 1: "Hard Day", 2: "Hard Day (Shep Pettibone Mix)",
    }


def test_three_interludes_go_by_position():
    tracks = [_track("Interlude", n, path=f"/r/{n:02}.flac") for n in (2, 4, 6)] + \
             [_track(t, n) for n, t in ((1, "One"), (3, "Three"), (5, "Five"))]
    picks = match_tracklist(tracks, ["One", "Interlude", "Three", "Interlude", "Five", "Interlude"])

    assert [picks[i][0]["track"] for i in range(6)] == [1, 2, 3, 4, 5, 6]


def test_a_release_carrying_both_takes_the_flac_and_drops_lossy_stragglers():
    tracks = [_track("One", 1, lossless=False, path="/r/mp3/01.mp3"), _track("One", 1, path="/r/flac/01.flac"),
              _track("Two", 2, lossless=False, path="/r/mp3/02.mp3")]
    picks = match_tracklist(tracks, ["One", "Two"])

    assert {i: str(t["path"]) for i, (t, _c) in picks.items()} == {0: "/r/flac/01.flac"}


@pytest.mark.parametrize("name,title", [
    ("01-george_michael-faith.flac", "faith"),
    ("01 - Faith.flac", "faith"),
    ("George Michael - 01 - Father Figure.flac", "father figure"),
])
def test_untagged_files_are_named_from_their_filenames(name, title):
    assert _title_from_filename(Path(name), "George Michael") == title


def test_lengths_choose_between_files_with_the_same_name_but_never_refuse_one():
    """The live take on disc two answers to the same name; MusicBrainz's
    length says which one the album means. But a pressing's lengths can be
    guesses off the sleeve, so a file is never turned away for its length."""
    tracks = [_track("Hard Day", 5, seconds=290), _track("Hard Day", 3, disc=2, seconds=401)]

    assert match_tracklist(tracks, ["Hard Day"], [400])[0][0]["seconds"] == 401
    assert match_tracklist(tracks, ["Hard Day"], [300])[0][0]["seconds"] == 290
    # Computerwelt's 1981 LP says 180 seconds; the CD rip is 200.
    assert match_tracklist([_track("Nummern", 3, seconds=200)], ["Nummern"], [180])[0][0]["seconds"] == 200


def test_a_file_that_does_not_read_as_audio_is_never_a_track(tmp_path):
    fake = tmp_path / "01 - One.flac"
    fake.write_bytes(b"\x89PNG not a flac at all")
    assert read_track(fake)["audio"] is False


def test_hidden_files_are_never_tracks(tmp_path):
    """macOS leaves a `._` shadow beside every file it touched, with the same
    name and extension, and NAS boxes hide thumbnail folders."""
    for name in ("01 - One.flac", "._01 - One.flac", ".@__thumb/01 - One.flac"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(b"x")

    assert [p.name for p in audio_files(tmp_path)] == ["01 - One.flac"]


def test_only_audio_is_considered_and_symlinks_never(tmp_path):
    release = tmp_path / "Release"
    (release / "CD1").mkdir(parents=True)
    for name in ("CD1/01-one.flac", "02-two.mp3", "release.nfo", "release.sfv", "folder.jpg", "setup.exe"):
        (release / name).write_bytes(b"x")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "secret.flac").write_bytes(b"x")
    (release / "sneaky.flac").symlink_to(outside / "secret.flac")
    (release / "CD2").symlink_to(outside)

    assert [p.relative_to(release).as_posix() for p in audio_files(release)] == ["02-two.mp3", "CD1/01-one.flac"]


# --- SABnzbd ---

def test_a_failed_job_never_carries_the_stage_log():
    """SABnzbd writes the indexer's API key into it."""
    job = sabnzbd._from_history({
        "nzo_id": "SABnzbd_nzo_1", "name": "X", "status": "Failed",
        "fail_message": "Aborted, cannot be completed", "stage_log": [{"actions": ["apikey=secret"]}],
        "storage": "/complete/X",
    })
    assert (job.state, job.fail_message, job.storage) == ("failed", "Aborted, cannot be completed", "")
    assert "secret" not in repr(job)


def test_a_job_sabnzbd_paused_and_labelled_is_held_for_a_human():
    held = sabnzbd._from_queue({"nzo_id": "n", "filename": "X", "status": "Paused", "labels": ["ENCRYPTED"]})
    paused_by_hand = sabnzbd._from_queue({"nzo_id": "n", "filename": "X", "status": "Paused", "labels": []})

    assert (held.state, held.detail) == ("held", "ENCRYPTED")
    assert (paused_by_hand.state, paused_by_hand.detail) == ("queued", "Paused")


def test_a_paused_queue_is_said_so_rather_than_left_to_look_stuck():
    job = sabnzbd._from_queue({"nzo_id": "n", "filename": "X", "status": "Queued"}, queue_paused=True)
    assert "queue is paused" in prowlarr._stage(job, "X")


@pytest.mark.parametrize("pp,unpacked", [("", False), ("R", False), ("U", True), ("D", True), (None, True)])
def test_history_says_whether_sabnzbd_unpacked_it(pp, unpacked):
    slot = {"nzo_id": "n", "name": "X", "status": "Completed", "storage": "/c/X"}
    if pp is not None:
        slot["pp"] = pp
    assert sabnzbd._from_history(slot).unpacked is unpacked


def test_dead_posts_are_known_by_their_indexer_page_never_by_the_download_link(monkeypatch):
    """The download link carries the indexer's API key; the page link does not,
    and it is the one Prowlarr calls infoUrl."""
    asked = {}

    def fake_api(mode, **params):
        asked.update(params, mode=mode)
        return {"history": {"slots": [
            {"status": "Failed", "url_info": "https://omgwtfnzbs.org/details?id=nXvHvc",
             "url": "https://api.omgwtfnzbs.org/api?t=get&id=nXvHvc&apikey=secret"},
            {"status": "Failed", "url_info": ""},
        ]}}
    monkeypatch.setattr(sabnzbd, "_api", fake_api)

    assert sabnzbd.failed_links() == {"https://omgwtfnzbs.org/details?id=nXvHvc"}
    assert (asked["mode"], asked["failed_only"]) == ("history", 1)


@pytest.mark.parametrize("category,processing,unpacks", [
    ("prowlarr", {"*": "3", "prowlarr": ""}, True),     # blank follows Default
    ("prowlarr", {"*": "3", "prowlarr": "1"}, False),   # repair only
    ("prowlarr", {"*": "3", "prowlarr": "0"}, False),   # download only
    ("prowlarr", {"*": "2", "prowlarr": "2"}, True),
    ("music", {"*": "1", "prowlarr": "3"}, False),      # unknown to SABnzbd, so Default's
    ("", {"*": "3"}, True),                             # no category: Default
    ("prowlarr", {"prowlarr": ""}, None),               # nothing to go on
])
def test_a_category_unpacks_by_its_own_processing_or_defaults(monkeypatch, category, processing, unpacks):
    monkeypatch.setattr(sabnzbd, "_api", lambda mode, **params: {"config": {"categories": [
        {"name": name, "pp": pp} for name, pp in processing.items()]}})
    assert sabnzbd.category_unpacks(category) is unpacks


def test_prowlarr_says_which_categories_its_sabnzbd_clients_send_to(monkeypatch):
    clients = [
        {"implementation": "Sabnzbd", "enable": True, "fields": [{"name": "host", "value": "sab"}, {"name": "category", "value": "prowlarr"}]},
        {"implementation": "Sabnzbd", "enable": True, "fields": [{"name": "category", "value": None}]},
        {"implementation": "Sabnzbd", "enable": False, "fields": [{"name": "category", "value": "old"}]},
        {"implementation": "QBittorrent", "enable": True, "fields": [{"name": "category", "value": "prowlarr"}]},
    ]

    class Response:
        def json(self):
            return clients
    monkeypatch.setattr(prowlarr_client, "_request", lambda *a, **k: Response())
    assert prowlarr_client.usenet_categories() == ["prowlarr", ""]


def test_the_sabnzbd_test_warns_of_a_category_that_will_not_unpack(monkeypatch):
    from routes import connection_tests
    monkeypatch.setattr(prowlarr_client, "prowlarr_configured", lambda: True)
    monkeypatch.setattr(prowlarr_client, "usenet_categories", lambda: ["prowlarr", "", "prowlarr"])
    monkeypatch.setattr(sabnzbd, "category_unpacks", lambda c, **kw: {"prowlarr": False, "": True}[c])

    warnings = connection_tests._categories_left_packed("http://sab", "key")

    assert len(warnings) == 1 and "\"prowlarr\" category, which is set not to unpack" in warnings[0]


def test_the_sabnzbd_test_keeps_quiet_when_prowlarr_will_not_answer(monkeypatch):
    from routes import connection_tests
    monkeypatch.setattr(prowlarr_client, "prowlarr_configured", lambda: True)

    def down():
        raise RuntimeError("Prowlarr is not configured")
    monkeypatch.setattr(prowlarr_client, "usenet_categories", down)
    assert connection_tests._categories_left_packed("http://sab", "key") == []


def test_job_names_match_however_sabnzbd_spaced_them():
    assert sabnzbd.same_name("George Michael - Faith Remastered 2CD FLAC 2010 PERFECT",
                             "George_Michael_-_Faith_Remastered_2CD_FLAC_2010_PERFECT")


# --- The attempt loop, with Prowlarr and SABnzbd stood in for ---

TITLES = ["One", "Two", "Three", "Four"]


@pytest.fixture
def usenet(monkeypatch, tmp_path):
    """A fake Prowlarr and SABnzbd. Grabs land as completed jobs whose folders
    hold whichever tracks the test says that release has."""
    root = tmp_path / "complete"
    root.mkdir()
    state = {"releases": [], "jobs": [], "grabbed": [], "contents": {}, "refuse": set(), "fail": set(),
             "dead": set(), "resting": None, "held": {}, "packed_by": set(), "seconds": {}, "said": [],
             "not_audio": set()}

    monkeypatch.setattr(prowlarr, "prowlarr_configured", lambda: True)
    monkeypatch.setattr(prowlarr.sabnzbd, "sabnzbd_configured", lambda: True)
    monkeypatch.setattr(prowlarr, "_downloads_root", lambda: root)
    monkeypatch.setattr(prowlarr_client, "search_releases", lambda query, protocol="usenet": state["releases"])
    monkeypatch.setattr(prowlarr, "PROWLARR_POLL_SECONDS", 0)
    monkeypatch.setattr(prowlarr, "_claimed", set())
    monkeypatch.setattr(prowlarr.sabnzbd, "failed_links", lambda: state["dead"])
    monkeypatch.setattr(prowlarr, "usenet_resting_until", lambda: state["resting"])

    def grab(release):
        import httpx
        if release["indexerId"] in state["refuse"]:
            raise httpx.HTTPStatusError("429", request=None, response=httpx.Response(429))
        state["grabbed"].append(release["title"])
        n = len(state["jobs"])
        folder = root / f"{release['title']}.{n}"
        folder.mkdir()
        for name in state["contents"].get(release["title"], []):
            # A bare title is a FLAC of that track; anything with a suffix is that file.
            (folder / (name if Path(name).suffix else f"{name}.flac")).write_bytes(b"x")
        failed = release["title"] in state["fail"]
        held = state["held"].get(release["title"])
        state["jobs"].append(sabnzbd.SabJob(
            nzo_id=f"nzo_{n}", name=release["title"],
            state="failed" if failed else "held" if held else "completed",
            detail=held or "",
            storage="" if failed or held else str(folder),
            unpacked=release["title"] not in state["packed_by"],
            fail_message="Aborted, cannot be completed - https://sabnzbd.org/not-complete" if failed else "",
        ))

    monkeypatch.setattr(prowlarr, "grab", grab)
    monkeypatch.setattr(prowlarr.sabnzbd, "jobs_named",
                        lambda title: [j for j in state["jobs"] if sabnzbd.same_name(j.name, title)])
    monkeypatch.setattr(prowlarr.sabnzbd, "job",
                        lambda nzo_id: next((j for j in state["jobs"] if j.nzo_id == nzo_id), None))
    monkeypatch.setattr(release_files, "read_track", lambda path, artist="": {
        **_track(path.name.split(".")[0], path=path, seconds=state["seconds"].get(path.stem, 200)), "lossless": True,
        "audio": path.stem not in state["not_audio"],
    })
    state["root"] = root
    state["progress"] = lambda text: state["said"].append(text)
    return state


def _cd(title, indexer_id=12):
    return _release(f"Artist-Album-{title}-CD-FLAC-2020-X", indexer_id=indexer_id)


def test_a_complete_release_comes_back_as_tracks_in_the_completed_folder(usenet):
    usenet["releases"] = [_cd("A")]
    usenet["contents"] = {_cd("A")["title"]: TITLES}

    results = prowlarr.fetch_album("Artist", "Album", TITLES)

    assert sorted(results) == [0, 1, 2, 3]
    assert results[0]["source"] == "prowlarr"
    assert results[0]["source_url"].startswith("prowlarr://")
    assert results[0]["channel"] == "omgwtfnzbs.org · CD FLAC"
    assert prowlarr._release_path(results[0]["source_url"]).name == "One.flac"


def test_a_compilation_is_searched_for_by_its_title_alone(usenet, monkeypatch):
    asked = []
    monkeypatch.setattr(prowlarr_client, "search_releases", lambda query, protocol="usenet": asked.append(query) or [])

    prowlarr.fetch_album("Red Jerry", "Deep & Chilled Euphoria", TITLES, various=True)
    prowlarr.fetch_album("George Michael", "Faith", TITLES)

    assert asked == ["Deep & Chilled Euphoria", "George Michael Faith"]


def test_an_album_with_another_name_is_searched_for_under_both(usenet, monkeypatch):
    """MusicBrainz files Computer World as "Computerwelt"; most posts say Computer World."""
    english = _release("Kraftwerk-Computer_World-CD-FLAC-1981-GRP")
    german = _release("Kraftwerk-Computerwelt-CD-FLAC-1981-GRP")
    by_query = {"Kraftwerk Computerwelt": [german], "Kraftwerk Computer World": [english, german]}
    asked = []
    monkeypatch.setattr(prowlarr_client, "search_releases",
                        lambda query, protocol="usenet": asked.append(query) or by_query[query])

    found = prowlarr_client.search_album("Kraftwerk", ["Computerwelt", "Computer World"])
    ranked = prowlarr_client.rank_releases(found, "Kraftwerk", "Computerwelt", other_titles=("Computer World",))

    assert asked == ["Kraftwerk Computerwelt", "Kraftwerk Computer World"]
    assert [r["title"] for r in found] == [german["title"], english["title"]], "each release once"
    assert [r["title"] for r in ranked] == [german["title"], english["title"]]
    assert prowlarr_client.rank_releases(found, "Kraftwerk", "Computerwelt") == ranked[:1], \
        "without the other name, the English post is not the album"


def test_a_second_name_does_not_buy_a_second_set_of_grabs(usenet):
    usenet["releases"] = [_release(f"Kraftwerk-Computer_World-CD-FLAC-1981-GRP{n}") for n in range(5)]
    usenet["fail"] = {r["title"] for r in usenet["releases"]}

    prowlarr.fetch_album("Kraftwerk", "Computerwelt", TITLES, other_titles=("Computer World",))

    assert len(usenet["grabbed"]) == prowlarr.PROWLARR_MAX_ATTEMPTS


def test_a_compilations_va_release_is_downloaded(usenet):
    va = _release("VA-Album_(Mixed_By_DJ)-2CD-FLAC-2001-X")
    usenet["releases"] = [va]
    usenet["contents"] = {va["title"]: TITLES}

    assert prowlarr.fetch_album("DJ", "Album", TITLES) == {}
    assert sorted(prowlarr.fetch_album("DJ", "Album", TITLES, various=True)) == [0, 1, 2, 3]


def test_three_tracks_of_four_is_the_wrong_release(usenet):
    usenet["releases"] = [_cd("A")]
    usenet["contents"] = {_cd("A")["title"]: TITLES[:3]}

    assert prowlarr.fetch_album("Artist", "Album", TITLES) == {}


def test_a_missing_bonus_track_still_counts_as_the_album(usenet):
    titles = [f"Track {n}" for n in range(1, 14)]
    usenet["releases"] = [_cd("A")]
    usenet["contents"] = {_cd("A")["title"]: titles[:12]}

    assert len(prowlarr.fetch_album("Artist", "Album", titles)) == 12


def test_three_failed_releases_and_the_album_moves_on(usenet):
    usenet["releases"] = [_cd(t) for t in "ABCD"]
    usenet["fail"] = {_cd(t)["title"] for t in "ABCD"}

    assert prowlarr.fetch_album("Artist", "Album", TITLES) == {}
    assert len(usenet["grabbed"]) == 3


def test_alone_it_keeps_going_until_the_releases_run_out(usenet):
    usenet["releases"] = [_cd(t) for t in "ABCD"]
    usenet["fail"] = {_cd(t)["title"] for t in "ABC"}
    usenet["contents"] = {_cd("D")["title"]: TITLES}

    assert len(prowlarr.fetch_album("Artist", "Album", TITLES, alone=True)) == 4
    assert len(usenet["grabbed"]) == 4


def test_a_refused_grab_is_free_and_skips_that_indexers_other_releases(usenet):
    usenet["releases"] = [_cd("A", indexer_id=1), _cd("B", indexer_id=1), _cd("C"), _cd("D"), _cd("E")]
    usenet["refuse"] = {1}
    usenet["fail"] = {_cd(t)["title"] for t in "CD"}
    usenet["contents"] = {_cd("E")["title"]: TITLES}

    # C and D are two attempts; A and B cost nothing, so E still gets the third.
    assert len(prowlarr.fetch_album("Artist", "Album", TITLES)) == 4
    assert usenet["grabbed"] == [_cd(t)["title"] for t in "CDE"]


def test_after_a_failure_a_different_name_goes_next(usenet):
    same = _cd("A")
    usenet["releases"] = [same, {**same, "indexer": "NzbPlanet", "indexerId": 1, "guid": "other"}, _cd("B")]
    usenet["fail"] = {same["title"]}
    usenet["contents"] = {_cd("B")["title"]: TITLES}

    prowlarr.fetch_album("Artist", "Album", TITLES)

    assert usenet["grabbed"] == [same["title"], _cd("B")["title"]]


def test_a_new_job_is_never_one_that_was_there_before_the_grab(usenet):
    """The same release posted twice shares a name; attempt two must not
    claim attempt one's failed job."""
    usenet["jobs"].append(sabnzbd.SabJob(nzo_id="old", name=_cd("A")["title"], state="failed"))
    usenet["releases"] = [_cd("A")]
    usenet["contents"] = {_cd("A")["title"]: TITLES}

    assert len(prowlarr.fetch_album("Artist", "Album", TITLES)) == 4


def test_a_release_already_waiting_in_sabnzbd_is_picked_up_not_grabbed_again(usenet):
    folder = usenet["root"] / "Artist-Album-A-CD-FLAC-2020-X"
    folder.mkdir()
    for title in TITLES:
        (folder / f"{title}.flac").write_bytes(b"x")
    usenet["jobs"].append(sabnzbd.SabJob(nzo_id="before_restart", name=_cd("A")["title"],
                                         state="completed", storage=str(folder)))
    usenet["releases"] = [_cd("A")]

    assert len(prowlarr.fetch_album("Artist", "Album", TITLES)) == 4
    assert usenet["grabbed"] == []


def test_a_post_sabnzbd_already_failed_is_skipped_without_a_grab_or_an_attempt(usenet):
    dead = {**_cd("A"), "infoUrl": "https://omgwtfnzbs.org/details?id=nXvHvc"}
    usenet["dead"] = {dead["infoUrl"]}
    usenet["releases"] = [dead, _cd("B"), _cd("C"), _cd("D")]
    usenet["fail"] = {_cd(t)["title"] for t in "BC"}
    usenet["contents"] = {_cd("D")["title"]: TITLES}

    assert len(prowlarr.fetch_album("Artist", "Album", TITLES)) == 4
    assert usenet["grabbed"] == [_cd(t)["title"] for t in "BCD"]


def test_a_repost_under_a_dead_posts_name_still_gets_its_turn(usenet):
    """Dig Your Own Hole, 2026-10-21: one post was gone, its twin downloaded."""
    gone = {**_cd("A"), "infoUrl": "https://indexer/details?id=1"}
    twin = {**_cd("A"), "infoUrl": "https://indexer/details?id=2", "guid": "twin"}
    usenet["dead"] = {gone["infoUrl"]}
    usenet["releases"] = [gone, twin]
    usenet["contents"] = {_cd("A")["title"]: TITLES}

    assert len(prowlarr.fetch_album("Artist", "Album", TITLES)) == 4
    assert usenet["grabbed"] == [_cd("A")["title"]]


def test_looking_again_at_releases_already_in_sabnzbd_costs_no_attempts(usenet):
    for letter in "ABC":
        folder = usenet["root"] / letter
        folder.mkdir()
        (folder / "One.flac").write_bytes(b"x")
        usenet["jobs"].append(sabnzbd.SabJob(nzo_id=f"old_{letter}", name=_cd(letter)["title"],
                                             state="completed", storage=str(folder)))
    usenet["releases"] = [_cd(t) for t in "ABCD"]
    usenet["contents"] = {_cd("D")["title"]: TITLES}

    assert len(prowlarr.fetch_album("Artist", "Album", TITLES)) == 4
    assert usenet["grabbed"] == [_cd("D")["title"]]


def test_a_job_sabnzbd_holds_fails_at_once_and_the_next_one_says_why(usenet):
    usenet["releases"] = [_cd("A"), _cd("B")]
    usenet["held"] = {_cd("A")["title"]: "ENCRYPTED"}
    usenet["contents"] = {_cd("B")["title"]: TITLES}

    assert len(prowlarr.fetch_album("Artist", "Album", TITLES, progress=usenet["progress"])) == 4
    assert any("the last one was held by SABnzbd (ENCRYPTED)" in text for text in usenet["said"])


def test_a_failure_is_explained_without_sabnzbds_help_link(usenet):
    usenet["releases"] = [_cd("A"), _cd("B")]
    usenet["fail"] = {_cd("A")["title"]}
    usenet["contents"] = {_cd("B")["title"]: TITLES}

    prowlarr.fetch_album("Artist", "Album", TITLES, progress=usenet["progress"])

    said = [text for text in usenet["said"] if "the last one" in text]
    assert said and all("failed in SABnzbd (Aborted, cannot be completed)" in text for text in said)
    assert not any("https://" in text for text in usenet["said"])


def test_a_release_carrying_a_program_is_a_fake_and_nothing_is_taken_from_it(usenet):
    usenet["releases"] = [_cd("A"), _cd("B")]
    usenet["contents"] = {_cd("A")["title"]: TITLES + ["setup.exe"], _cd("B")["title"]: TITLES}

    results = prowlarr.fetch_album("Artist", "Album", TITLES, progress=usenet["progress"])

    assert {r["source_url"].split("/")[2].split(".")[0] for r in results.values()} == {_cd("B")["title"]}
    assert any("was a fake: it carried setup.exe" in text for text in usenet["said"])


def test_packed_because_sabnzbd_was_told_not_to_unpack_stops_usenet_for_the_album(usenet):
    usenet["releases"] = [_cd("A"), _cd("B")]
    usenet["contents"] = {_cd("A")["title"]: ["album.rar", "album.r00"], _cd("B")["title"]: TITLES}
    usenet["packed_by"] = {_cd("A")["title"]}

    assert prowlarr.fetch_album("Artist", "Album", TITLES, progress=usenet["progress"]) == {}
    assert usenet["grabbed"] == [_cd("A")["title"]]
    assert "set not to unpack" in usenet["said"][-1]


def test_packed_when_sabnzbd_did_try_is_one_failed_attempt(usenet):
    usenet["releases"] = [_cd("A"), _cd("B")]
    usenet["contents"] = {_cd("A")["title"]: ["album.part1.rar"], _cd("B")["title"]: TITLES}

    assert len(prowlarr.fetch_album("Artist", "Album", TITLES, progress=usenet["progress"])) == 4
    assert any("arrived packed, and SABnzbd could not unpack it" in text for text in usenet["said"])


@pytest.mark.parametrize("contents,seconds,why", [
    (["Album"], {"Album": 45 * 60}, "one file per side or for the whole album"),
    (["Album.dsf"], {}, "was DSD, which MusicGrabber does not import"),
    (["release.nfo", "folder.jpg"], {}, "had no music in it"),
    (TITLES[:2], {}, "had only 2 of the 4 tracks"),
])
def test_a_release_that_is_not_the_album_says_what_it_was(usenet, contents, seconds, why):
    """The shapes in SABnzbd's completed folder on 2026-10-23, vinyl rips mostly."""
    usenet["releases"] = [_cd("A"), _cd("B")]
    usenet["contents"] = {_cd("A")["title"]: contents, _cd("B")["title"]: TITLES}
    usenet["seconds"] = seconds

    assert len(prowlarr.fetch_album("Artist", "Album", TITLES, progress=usenet["progress"])) == 4
    assert any(why in text for text in usenet["said"])


def test_wavpack_in_disguise_is_titled_without_its_extra_suffix():
    assert _title_from_filename(Path("03 - Artist - Karma Police.wv.wvp"), "Artist") == "karma police"


def test_a_wavpack_release_is_imported_track_by_track(usenet):
    """Vinyl rips arrive as WavPack, sometimes as ".wv.wvp"; each becomes FLAC on arrival."""
    usenet["releases"] = [_cd("A")]
    usenet["contents"] = {_cd("A")["title"]: [f"{t}.wv" for t in TITLES[:2]] + [f"{t}.wv.wvp" for t in TITLES[2:]]}

    results = prowlarr.fetch_album("Artist", "Album", TITLES)

    assert sorted(results) == [0, 1, 2, 3]
    assert prowlarr._release_path(results[3]["source_url"]).name == f"{TITLES[3]}.wv.wvp"
    assert prowlarr._download_ext(results[3]["source_url"]) == ".wvp"


def test_files_that_are_not_really_audio_never_stand_in_for_tracks(usenet):
    usenet["releases"] = [_cd("A"), _cd("B")]
    usenet["contents"] = {_cd("A")["title"]: TITLES, _cd("B")["title"]: TITLES}
    usenet["not_audio"] = {"Two", "Three"}

    assert prowlarr.fetch_album("Artist", "Album", TITLES, progress=usenet["progress"]) == {}
    assert any("had only 2 of the 4 tracks" in text for text in usenet["said"])


def test_a_releases_own_timings_never_make_it_the_wrong_release(usenet):
    usenet["releases"] = [_cd("A")]
    usenet["contents"] = {_cd("A")["title"]: TITLES}
    usenet["seconds"] = {"Two": 230}

    assert len(prowlarr.fetch_album("Artist", "Album", TITLES, lengths=[200, 200, 200, 200])) == 4


def test_an_empty_search_says_when_prowlarrs_indexers_are_resting(usenet):
    from datetime import datetime, timedelta, timezone
    usenet["resting"] = datetime.now(timezone.utc) + timedelta(hours=2)

    assert prowlarr.fetch_album("Artist", "Album", TITLES, progress=usenet["progress"]) == {}
    assert "resting after errors, for about another 2 hours" in usenet["said"][-1]


def test_cancelling_stops_at_the_next_report(usenet):
    usenet["releases"] = [_cd("A")]
    usenet["contents"] = {_cd("A")["title"]: TITLES}

    assert prowlarr.fetch_album("Artist", "Album", TITLES, progress=lambda text: False) == {}
    assert usenet["grabbed"] == []


def test_without_settings_it_declines_politely(monkeypatch):
    monkeypatch.setattr(prowlarr, "prowlarr_configured", lambda: False)
    assert prowlarr.fetch_album("Artist", "Album", TITLES) == {}


def _indexers(monkeypatch, indexers, status):
    class Response:
        def __init__(self, body):
            self.body = body

        def json(self):
            return self.body
    monkeypatch.setattr(prowlarr_client, "_request",
                        lambda method, path, **k: Response(indexers if path.endswith("/indexer") else status))


def test_indexers_are_resting_only_when_every_usenet_one_is(monkeypatch):
    usenet = [{"id": 1, "protocol": "usenet", "enable": True}, {"id": 12, "protocol": "usenet", "enable": True}]
    torrent = {"id": 2, "protocol": "torrent", "enable": True}
    later, sooner = "2099-10-24T06:45:31Z", "2099-10-23T08:41:42Z"

    _indexers(monkeypatch, usenet + [torrent], [{"indexerId": 1, "disabledTill": later}])
    assert prowlarr_client.usenet_resting_until() is None

    _indexers(monkeypatch, usenet + [torrent], [{"indexerId": 1, "disabledTill": later},
                                                {"indexerId": 12, "disabledTill": sooner}])
    assert prowlarr_client.usenet_resting_until().isoformat() == "2099-10-23T08:41:42+00:00"

    _indexers(monkeypatch, usenet, [{"indexerId": 1, "disabledTill": "2001-01-01T00:00:00Z"},
                                    {"indexerId": 12, "disabledTill": sooner}])
    assert prowlarr_client.usenet_resting_until() is None


# --- Taking a track out of SABnzbd's folder ---

def test_a_track_is_moved_into_staging(tmp_path, monkeypatch):
    root = tmp_path / "complete"
    (root / "Release").mkdir(parents=True)
    (root / "Release" / "01.flac").write_bytes(b"flac bytes")
    (root / "Release" / "release.nfo").write_bytes(b"nfo")
    monkeypatch.setattr(prowlarr, "_downloads_root", lambda: root)
    dest = tmp_path / "staging" / "Track.flac"
    dest.parent.mkdir()

    prowlarr.download("prowlarr://Release/01.flac", dest)

    assert dest.read_bytes() == b"flac bytes"
    assert not (root / "Release" / "01.flac").exists()
    assert (root / "Release" / "release.nfo").exists()  # never ours to touch


def test_across_filesystems_the_copy_is_checked_before_the_original_goes(tmp_path, monkeypatch):
    root = tmp_path / "complete"
    (root / "Release").mkdir(parents=True)
    source = root / "Release" / "01.flac"
    source.write_bytes(b"flac bytes")
    monkeypatch.setattr(prowlarr, "_downloads_root", lambda: root)

    def cross_device(a, b):
        raise OSError(errno.EXDEV, "Invalid cross-device link")
    monkeypatch.setattr(prowlarr.os, "replace", cross_device)
    dest = tmp_path / "Track.flac"

    monkeypatch.setattr(prowlarr, "verify_copy", lambda a, b: (False, "SHA-256 mismatch"))
    with pytest.raises(Exception, match="failed its check"):
        prowlarr.download("prowlarr://Release/01.flac", dest)
    assert source.exists() and not dest.exists()

    monkeypatch.setattr(prowlarr, "verify_copy", lambda a, b: (True, ""))
    prowlarr.download("prowlarr://Release/01.flac", dest)
    assert dest.read_bytes() == b"flac bytes" and not source.exists()


@pytest.mark.parametrize("url", [
    "prowlarr://../music/Albums/x.flac",
    "prowlarr:///etc/passwd.flac",
    "prowlarr://Release/release.nfo",
    "prowlarr://Linked/01.flac",
    "prowlarr://Release/missing.flac",
])
def test_only_audio_inside_the_completed_folder_can_be_taken(tmp_path, monkeypatch, url):
    root = tmp_path / "complete"
    (root / "Release").mkdir(parents=True)
    (root / "Release" / "release.nfo").write_bytes(b"x")
    library = tmp_path / "music" / "Albums"
    library.mkdir(parents=True)
    (library / "x.flac").write_bytes(b"precious")
    (library / "01.flac").write_bytes(b"precious")
    (root / "Linked").symlink_to(library)
    monkeypatch.setattr(prowlarr, "_downloads_root", lambda: root)

    with pytest.raises(Exception):
        prowlarr.download(url, tmp_path / "out.flac")
    assert (library / "x.flac").read_bytes() == b"precious"
    assert (library / "01.flac").read_bytes() == b"precious"


def test_a_symlink_on_the_way_is_refused_even_one_pointing_back_inside(tmp_path, monkeypatch):
    """The playlist editor's rule since v4.4.1: no symlink anywhere on the path,
    not just none that leads somewhere else."""
    root = tmp_path / "complete"
    (root / "Release").mkdir(parents=True)
    (root / "Release" / "01.flac").write_bytes(b"x")
    (root / "Alias").symlink_to(root / "Release")
    monkeypatch.setattr(prowlarr, "_downloads_root", lambda: root)

    with pytest.raises(Exception, match="not a track"):
        prowlarr.download("prowlarr://Alias/01.flac", tmp_path / "out.flac")
    assert (root / "Release" / "01.flac").exists()


def test_sabnzbds_folder_is_found_at_its_own_path_or_under_the_setting(tmp_path, monkeypatch):
    root = tmp_path / "complete"
    (root / "music" / "Release").mkdir(parents=True)
    monkeypatch.setattr(prowlarr, "_downloads_root", lambda: root)

    # Same mount on both sides.
    assert prowlarr._local_folder(str(root / "music" / "Release")) == root / "music" / "Release"
    # SABnzbd's own path, translated: category/release under the setting.
    assert prowlarr._local_folder("/data/sab/complete/music/Release") == root / "music" / "Release"
    # Nowhere MusicGrabber can see.
    assert prowlarr._local_folder("/data/sab/complete/Missing") is None


# --- Being visible while it works ---

def test_the_queue_lists_albums_busy_before_their_tracks_have_jobs():
    import sqlite3
    from routes.common import _user_scope
    from routes.jobs import _album_fetches

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE bulk_imports (id TEXT, status TEXT, stage TEXT, override_dir TEXT, album_title TEXT, user_id TEXT, created_at TEXT)")
    conn.execute("CREATE TABLE bulk_import_tracks (import_id TEXT, line_num INTEGER, artist TEXT)")
    conn.executemany("INSERT INTO bulk_imports VALUES (?, ?, ?, ?, ?, ?, ?)", [
        ("mine", "processing", "Usenet: downloading Faith, 93%", "/music/Albums/George Michael/Faith (1987)", "Faith", "karl", "1"),
        ("older", "processing", "Looking for the whole album on Soulseek", "/music/Albums/Burial/Rival Dealer", None, "karl", "1"),
        ("theirs", "processing", "Usenet: downloading Bleach, 10%", "/music/Albums/Nirvana/Bleach", "Bleach", "someone", "2"),
        ("tracks-going", "processing", None, "/music/Albums/X/Y", "Y", "karl", "3"),
        ("finished", "completed", "left behind", "/music/Albums/X/Z", "Z", "karl", "4"),
    ])
    conn.executemany("INSERT INTO bulk_import_tracks VALUES (?, ?, ?)", [
        ("mine", 2, "George Michael"), ("mine", 1, "George Michael"), ("theirs", 1, "Nirvana"),
    ])

    frag, params = _user_scope("karl", False)
    # Named by its own title, not the folder's "(1987)"; an import from before
    # titles were stored falls back to the folder.
    assert _album_fetches(conn, frag, params) == [
        {"import_id": "mine", "artist": "George Michael", "album": "Faith",
         "stage": "Usenet: downloading Faith, 93%"},
        {"import_id": "older", "artist": "", "album": "Rival Dealer",
         "stage": "Looking for the whole album on Soulseek"},
    ]


@pytest.mark.ui
def test_the_queue_keeps_polling_briskly_and_draws_the_notice_while_an_album_is_fetched():
    from app_source import app_js_files

    js = {path.name: path.read_text(encoding="utf-8") for path in app_js_files()}
    queue = js["queue.js"]
    assert "queueAlbumFetches.length > 0 ||" in queue
    assert "queueAlbumFetches = data.album_fetches || [];" in queue
    assert "renderQueueAlbumFetches();\n            renderJobs(allQueueJobs);" in queue
    # Bulk Import and the album panel say the same thing in their own places.
    assert "albumFetchNoticeHtml('The whole album', stage)" in js["bulk.js"]
    assert "(data.stage || `Downloading: ${done}/${total} tracks…`)" in js["album-browser.js"]


# --- A single track, as a last resort ---

def _named(title, mb=10):
    return {"title": title, "categories": FLAC, "size": mb * 1_000_000}


@pytest.mark.parametrize("name,mb,artist,title,taken", [
    # Real names from Usenet and The Pirate Bay, 2026-10-24.
    ("Harvey_Danger-Flagpole_Sitta-CDS-FLAC-1997-LoKET", 71, "Harvey Danger", "Flagpole Sitta", True),
    ("Calvin_Harris_and_Clementine_Douglas_-_Blessings-(G010005518877S)-SINGLE-WEB-2025-ZzZz_INT", 11,
     "Calvin Harris feat. Clementine Douglas", "Blessings", True),
    ("Post_Malone_Feat_Morgan_Wallen_-_I_Had_Some_Help-SINGLE-WEB-2024-MST", 10,
     "Post Malone, Morgan Wallen", "I Had Some Help (Feat. Morgan Wallen)", True),
    ("Mr. Probz - Waves (Robin Schulz Radio Edit) [2014 - Single]", 8,
     "Mr. Probz, Robin Schulz", "Waves - Robin Schulz Radio Edit", True),
    ("Disturbed-The_Sound_of_Silence_(CYRIL_Remix)-SINGLE-16BIT-WEB-FLAC-2024-FLACED", 25,
     "Disturbed, CYRIL", "The Sound of Silence - CYRIL Remix", True),
    ("Calvin_Harris_And_Clementine_Douglas-Blessings_Cassian_Remix-WEB-2025-FALCON", 23,
     "Calvin Harris", "Blessings (Cassian Remix)", True),
    # A remix named in the same part is another song's name, unless it is the one asked for.
    ("Calvin_Harris_And_Clementine_Douglas-Blessings_Cassian_Remix-WEB-2025-FALCON", 23, "Calvin Harris", "Blessings", False),
    # An album named after the song, a concert film, a live take, and somebody else.
    ("Jeff Buckley - So Real - Songs From Jeff Buckley (2007) [EAC-FLAC]", 475, "Jeff Buckley", "So Real", False),
    ("RAYE-Where_Is_My_Husband_BW_Escapism_(2025_Capitals_Jingle_Bell_Ball)-DDC-1080p-h264-2025-SRPx", 472,
     "RAYE", "WHERE IS MY HUSBAND!", False),
    ("Harvey_Danger-Flagpole_Sitta_(Live)-WEB-2001-X", 20, "Harvey Danger", "Flagpole Sitta", False),
    ("Simon_Webbe-Lay_Your_Hands-SINGLE-WEB-2005-X", 10, "Simon", "Lay Your Hands", False),
    ("Autechre-Chiastic_Slide-(WARPCD49)-16BIT-WEB-FLAC-1997-DickersPeepeye", 455, "Autechre", "Chiastic Slide", False),
])
def test_a_single_is_known_by_its_name(name, mb, artist, title, taken):
    assert (prowlarr_client.describe_single(_named(name, mb), artist, title) is not None) is taken


def test_the_plain_single_is_tried_before_one_named_for_another_mix():
    releases = [_named("Jonas_Blue_And_Malive_-_Edge_Of_Desire_(Sunrise_Mix)-SINGLE-WEB-2025-iDC"),
                _named("Jonas_Blue_And_Malive_-_Edge_Of_Desire-SINGLE-WEB-2025-iDC")]

    ranked = prowlarr_client.rank_singles(releases, "Jonas Blue, Malive", "Edge of Desire")

    assert [r["title"] for r in ranked] == [releases[1]["title"], releases[0]["title"]]


def test_a_single_is_searched_for_as_asked_and_as_the_song(usenet, monkeypatch):
    asked = []
    monkeypatch.setattr(prowlarr_client, "search_releases", lambda query, protocol="usenet": asked.append(query) or [])

    prowlarr.find_single("Mr. Probz, Robin Schulz", "Waves (Robin Schulz Radio Edit)")

    assert asked == ["mr probz Waves Robin Schulz Radio Edit", "mr probz Waves"]


def test_the_radio_edit_comes_off_the_single_and_keeps_its_length_check(usenet):
    single = _release("Mr_Probz-Waves-CDS-FLAC-2014-X")
    usenet["releases"] = [single]
    usenet["contents"] = {single["title"]: ["Waves (Robin Schulz Extended Mix)", "Waves (Robin Schulz Radio Edit)"]}

    releases = prowlarr.find_single("Mr. Probz", "Waves (Robin Schulz Radio Edit)")
    result = prowlarr.fetch_single("Mr. Probz", "Waves (Robin Schulz Radio Edit)", releases, progress=usenet["progress"])

    assert prowlarr._release_path(result["source_url"]).name == "Waves (Robin Schulz Radio Edit).flac"
    assert result["source_url"].startswith("prowlarr://single:")
    assert prowlarr._whole_release(result["source_url"]) is False
    assert any("downloading" in text or "grabbing" in text for text in usenet["said"])


def test_a_single_without_the_track_is_one_failed_attempt_of_three(usenet):
    usenet["releases"] = [_release(f"Harvey_Danger-Flagpole_Sitta-CDS-FLAC-1997-GRP{n}") for n in range(5)]
    usenet["contents"] = {r["title"]: ["Radio Silence", "Save It For Later"] for r in usenet["releases"]}

    releases = prowlarr.find_single("Harvey Danger", "Flagpole Sitta")

    assert prowlarr.fetch_single("Harvey Danger", "Flagpole Sitta", releases) is None
    assert len(usenet["grabbed"]) == prowlarr.PROWLARR_MAX_ATTEMPTS


def test_an_album_track_from_usenet_still_skips_the_length_check():
    import sources
    assert sources.whole_release_of("prowlarr", "prowlarr://Album/01.flac") is True
    assert sources.whole_release_of("prowlarr", "prowlarr://single:Single/01.flac") is False
    assert sources.whole_release_of("torrents", "torrent://Album/01.flac") is True


# --- The album's Dolby Atmos release (Karl, 2026-10-27) ---
# Names as the VM's indexers had them that day: what audio-only Atmos there is
# comes as "for Headphones" binaural FLAC; the rest is concert-film video.

@pytest.mark.parametrize("name,artist,album", [
    ("R.E.M. - Automatic for the People (Dolby Atmos for Headphones)", "R.E.M.", "Automatic for the People"),
    ("INXS - Kick 30 (Dolby Atmos for Headphones) FLAC [ADHDerby]", "INXS", "Kick 30"),
    ("Megadeth - 2026 - Megadeth [Dolby Atmos]", "Megadeth", "Megadeth"),
    ("INXS-Kick_30-Dolby_Atmos-WEB-FLAC-2017-GRP", "INXS", "Kick 30"),
    ("INXS - Kick 30 Dolby Atmos FLAC", "INXS", "Kick 30"),  # Atmos in the same part as the title
])
def test_an_atmos_release_is_taken_only_when_atmos_is_asked_for(name, artist, album):
    described = prowlarr_client.describe_release(_release(name), artist, album, atmos=True)
    assert described and "Dolby Atmos" in described["label"]
    assert prowlarr_client.describe_release(_release(name), artist, album) is None


@pytest.mark.parametrize("name", [
    "R.E.M. - Automatic for the People [FLAC]",  # the stereo album
    "R.E.M. - Automatic for the People (25th) 1080p Blu-ray Atmos",  # a video disc
    "R.E.M. - Automatic for the People (Dolby Atmos) 5.1",
    "R.E.M. - Automatic for the People (Atmos) DTS",
])
def test_nothing_but_an_audio_atmos_release_answers_an_atmos_request(name):
    assert prowlarr_client.describe_release(_release(name), "R.E.M.", "Automatic for the People", atmos=True) is None


def test_an_album_called_atmos_is_still_just_an_album():
    garbarek = _release("Jan Garbarek - Atmos (1993) [EAC-FLAC]")
    assert prowlarr_client.describe_release(garbarek, "Jan Garbarek", "Atmos")
    assert prowlarr_client.describe_release(garbarek, "Jan Garbarek", "Atmos", atmos=True) is None


def test_an_atmos_search_says_atmos(monkeypatch):
    asked = []
    monkeypatch.setattr(prowlarr_client, "search_releases", lambda query, protocol="usenet": asked.append(query) or [])
    prowlarr_client.search_album("R.E.M.", ["Automatic for the People"], "torrent", atmos=True)
    prowlarr_client.search_album("R.E.M.", ["Automatic for the People"], "torrent")
    assert asked == ["R.E.M. Automatic for the People Atmos", "R.E.M. Automatic for the People"]


# --- When the Usenet side misbehaves ---
#
# The happy path is above. These are the afternoons where Prowlarr is
# rebooting, SABnzbd loses a job, or the indexer says no: each should cost the
# album a little patience, never a crash and never a stuck import.

def _said_last(usenet):
    return usenet["said"][-1]


def test_a_prowlarr_that_cannot_be_reached_is_a_free_skip_not_an_attempt(usenet, monkeypatch):
    import httpx
    usenet["releases"] = [_cd("A", indexer_id=1), _cd("B", indexer_id=1), _cd("C")]
    usenet["contents"] = {_cd("C")["title"]: TITLES}
    real_grab = prowlarr.grab

    def grab(release):
        if release["indexerId"] == 1:
            raise httpx.ConnectError("Prowlarr is rebooting")
        return real_grab(release)
    monkeypatch.setattr(prowlarr, "grab", grab)

    assert len(prowlarr.fetch_album("Artist", "Album", TITLES)) == 4
    assert usenet["grabbed"] == [_cd("C")["title"]]


def test_a_blip_asking_sabnzbd_does_not_lose_the_job(usenet, monkeypatch):
    usenet["releases"] = [_cd("A")]
    usenet["contents"] = {_cd("A")["title"]: TITLES}
    real_job = prowlarr.sabnzbd.job
    asked = []

    def job(nzo_id):
        asked.append(nzo_id)
        if len(asked) == 1:
            raise RuntimeError("SABnzbd is restarting")
        return real_job(nzo_id)
    monkeypatch.setattr(prowlarr.sabnzbd, "job", job)
    # The job as the first look found it: still going, so the blip has to be survived, not skipped.
    running = sabnzbd.SabJob(nzo_id="nzo_0", name=_cd("A")["title"], state="downloading", percentage=50)
    monkeypatch.setattr(prowlarr, "_wait_for_new_job", lambda title, before, report: running)

    assert len(prowlarr.fetch_album("Artist", "Album", TITLES)) == 4
    assert len(asked) == 2


def test_a_job_that_vanishes_from_sabnzbd_fails_the_attempt_and_says_so(usenet, monkeypatch):
    usenet["releases"] = [_cd("A")]
    monkeypatch.setattr(prowlarr.sabnzbd, "job", lambda nzo_id: None)

    assert prowlarr.fetch_album("Artist", "Album", TITLES, progress=usenet["progress"]) == {}
    assert "vanished from SABnzbd" in _said_last(usenet)


def test_a_download_that_never_finishes_is_left_to_sabnzbd_and_the_album_moves_on(usenet, monkeypatch):
    usenet["releases"] = [_cd("A")]
    monkeypatch.setattr(prowlarr, "TIMEOUT_PROWLARR_DOWNLOAD", 0)
    monkeypatch.setattr(prowlarr.sabnzbd, "job", lambda nzo_id: sabnzbd.SabJob(
        nzo_id=nzo_id, name=_cd("A")["title"], state="downloading", percentage=7))

    assert prowlarr.fetch_album("Artist", "Album", TITLES, progress=usenet["progress"]) == {}
    assert "still downloading" in _said_last(usenet) and "left in SABnzbd to finish" in _said_last(usenet)
    assert any("downloading" in line and "7%" in line for line in usenet["said"])


def test_a_grab_that_never_turns_up_in_sabnzbd_is_a_failed_attempt(usenet, monkeypatch):
    usenet["releases"] = [_cd("A")]
    monkeypatch.setattr(prowlarr, "PROWLARR_GRAB_APPEAR_SECONDS", 0)
    monkeypatch.setattr(prowlarr.sabnzbd, "jobs_named", lambda title: [])

    assert prowlarr.fetch_album("Artist", "Album", TITLES, progress=usenet["progress"]) == {}
    assert "never turned up in SABnzbd" in _said_last(usenet)


def test_what_the_queue_shows_follows_what_sabnzbd_is_doing():
    def job(state, **kw):
        return sabnzbd.SabJob(nzo_id="n", name="X", state=state, **kw)

    assert "queue is paused" in prowlarr._stage(job("queued", queue_paused=True), "X")
    assert prowlarr._stage(job("downloading", percentage=42), "X") == "Usenet: downloading X, 42%"
    assert prowlarr._stage(job("queued", detail="Queued"), "X") == "Usenet: X is queued in SABnzbd"
    assert prowlarr._stage(job("queued"), "X") == "Usenet: X is queued in SABnzbd"
    assert "checking and unpacking X (extracting)" in prowlarr._stage(job("processing", detail="Extracting"), "X")


def test_a_second_run_cannot_claim_a_job_the_first_already_has():
    job = sabnzbd.SabJob(nzo_id="only-one", name="X", state="queued")
    prowlarr._claimed.discard("only-one")

    assert prowlarr._claim(job) is True
    assert prowlarr._claim(job) is False
    prowlarr._claimed.discard("only-one")


def test_a_finished_job_with_no_folder_to_show_is_not_picked_up_again(usenet):
    usenet["jobs"].append(sabnzbd.SabJob(nzo_id="done", name=_cd("A")["title"], state="completed", storage=""))

    assert prowlarr._already_there(_cd("A")["title"]) is None


def test_a_dead_posts_lookup_that_fails_does_not_stop_the_album(usenet, monkeypatch):
    def down():
        raise RuntimeError("SABnzbd is restarting")
    monkeypatch.setattr(prowlarr.sabnzbd, "failed_links", down)
    usenet["releases"] = [_cd("A")]
    usenet["contents"] = {_cd("A")["title"]: TITLES}

    assert len(prowlarr.fetch_album("Artist", "Album", TITLES)) == 4


def test_a_resting_lookup_that_fails_does_not_hide_the_empty_search(usenet, monkeypatch):
    def down():
        raise RuntimeError("Prowlarr is rebooting")
    monkeypatch.setattr(prowlarr, "usenet_resting_until", down)

    assert prowlarr.fetch_album("Artist", "Album", TITLES, progress=usenet["progress"]) == {}


def test_a_search_that_blows_up_gives_up_on_the_album_quietly(usenet, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("Prowlarr said something odd")
    monkeypatch.setattr(prowlarr, "search_album", boom)

    assert prowlarr.fetch_album("Artist", "Album", TITLES) == {}


def test_cancelling_while_waiting_leaves_sabnzbd_to_finish(usenet, monkeypatch):
    usenet["releases"] = [_cd("A")]
    calls = []

    def progress(text):
        calls.append(text)
        return "waiting" not in text and "downloading" not in text and len(calls) < 3
    monkeypatch.setattr(prowlarr.sabnzbd, "job", lambda nzo_id: sabnzbd.SabJob(
        nzo_id=nzo_id, name=_cd("A")["title"], state="downloading", percentage=1))

    assert prowlarr.fetch_album("Artist", "Album", TITLES, progress=progress) == {}
    assert len(calls) >= 3


def test_a_single_search_that_blows_up_finds_nothing(usenet, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("Prowlarr said something odd")
    monkeypatch.setattr(prowlarr, "search_album", boom)

    assert prowlarr.find_single("Artist", "Song") == []


def test_singles_are_not_searched_for_when_usenet_is_not_set_up(usenet, monkeypatch):
    monkeypatch.setattr(prowlarr, "_downloads_root", lambda: None)

    assert prowlarr.find_single("Artist", "Song") == []


def test_a_track_cannot_be_taken_with_no_completed_folder_set(monkeypatch):
    monkeypatch.setattr(prowlarr, "_downloads_root", lambda: None)

    with pytest.raises(Exception, match="completed folder is not set"):
        prowlarr.download("prowlarr://Release/01.flac", Path("/tmp/never"))


def test_a_rename_that_is_refused_falls_back_to_a_checked_copy(tmp_path, monkeypatch):
    root = tmp_path / "complete"
    (root / "Release").mkdir(parents=True)
    source = root / "Release" / "01.flac"
    source.write_bytes(b"flac bytes")
    monkeypatch.setattr(prowlarr, "_downloads_root", lambda: root)

    def refused(a, b):
        raise OSError(errno.EPERM, "Operation not permitted")
    monkeypatch.setattr(prowlarr.os, "replace", refused)
    dest = tmp_path / "Track.flac"

    prowlarr.download("prowlarr://Release/01.flac", dest)

    assert dest.read_bytes() == b"flac bytes" and not source.exists()


def test_a_copy_whose_original_cannot_be_removed_still_counts_as_delivered(tmp_path, monkeypatch):
    root = tmp_path / "complete"
    (root / "Release").mkdir(parents=True)
    source = root / "Release" / "01.flac"
    source.write_bytes(b"flac bytes")
    monkeypatch.setattr(prowlarr, "_downloads_root", lambda: root)

    def cross_device(a, b):
        raise OSError(errno.EXDEV, "Invalid cross-device link")
    monkeypatch.setattr(prowlarr.os, "replace", cross_device)
    monkeypatch.setattr(prowlarr, "verify_copy", lambda a, b: (True, ""))
    real_unlink = Path.unlink

    def read_only(self, missing_ok=False):
        if self == source:
            raise PermissionError(errno.EACCES, "Read-only file system")
        return real_unlink(self, missing_ok=missing_ok)
    monkeypatch.setattr(Path, "unlink", read_only)
    dest = tmp_path / "Track.flac"

    prowlarr.download("prowlarr://Release/01.flac", dest)

    assert dest.read_bytes() == b"flac bytes" and source.exists()


# --- What the registry asks of it ---

def test_prowlarr_is_never_part_of_a_track_search():
    assert prowlarr._search("anything") == []
    assert prowlarr.SOURCE.albums_only is True


def test_off_is_healthy_and_on_needs_both_services_to_answer(monkeypatch):
    monkeypatch.setattr(prowlarr, "prowlarr_configured", lambda: False)
    assert prowlarr._health() == (True, "")

    monkeypatch.setattr(prowlarr, "prowlarr_configured", lambda: True)
    monkeypatch.setattr(prowlarr.sabnzbd, "sabnzbd_configured", lambda: True)
    monkeypatch.setattr(prowlarr, "prowlarr_version", lambda: "1.0")
    monkeypatch.setattr(prowlarr.sabnzbd, "list_jobs", lambda: [])
    assert prowlarr._health() == (True, "")

    def down(*args, **kwargs):
        raise RuntimeError("refused")
    monkeypatch.setattr(prowlarr, "prowlarr_version", down)
    healthy, reason = prowlarr._health()
    assert not healthy and reason == "Prowlarr unreachable (refused)"

    monkeypatch.setattr(prowlarr, "prowlarr_version", lambda: "1.0")
    monkeypatch.setattr(prowlarr.sabnzbd, "list_jobs", down)
    healthy, reason = prowlarr._health()
    assert not healthy and reason == "SABnzbd unreachable (refused)"


@pytest.mark.parametrize("quality,verified", [("FLAC", True), ("ALAC 16", True), ("WAV", True), ("320kbps", True), ("", False), ("MP3", False)])
def test_quality_is_read_from_the_file_so_it_is_believed(quality, verified):
    tier, believed = prowlarr._estimate_tier({"quality": quality})

    assert believed is verified
    if quality in ("FLAC", "ALAC 16", "WAV"):
        assert tier == prowlarr.TIER_LOSSLESS
