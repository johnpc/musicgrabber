"""
Torrents through Prowlarr and qBittorrent: whole albums, copied out, never moved.

Fast, no-network tests. Prowlarr and qBittorrent are stood in for, and a
torrent's files are folders under tmp_path. The names are real ones, from
searches for Kraftwerk's Computer World and the Euphoria mixes on 2026-10-23.
"""

import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from toolkit import prowlarr as prowlarr_client, qbittorrent, release_files  # noqa: E402
from toolkit.release_files import NotTheAlbum, check_file_names  # noqa: E402
from sources import torrents  # noqa: E402

FLAC = [{"id": 3000}, {"id": 3040}]
MP3 = [{"id": 3000}, {"id": 3010}]
TITLES = ["Pocket Calculator", "Numbers", "Computer World", "Home Computer"]


def _hash(n):
    return f"{n:040x}"


def _torrent(title, n=1, seeders=5, files=None, categories=FLAC, indexer_id=2):
    return {
        "title": title, "categories": categories, "indexer": "The Pirate Bay", "indexerId": indexer_id,
        "guid": f"guid:{title}", "protocol": "torrent", "seeders": seeders, "files": files,
        "infoHash": _hash(n).upper(),
    }


def _state(n, state="downloading", progress=0.5, downloaded=None, availability=2.0,
           added_ago=60, has_metadata=True, content=None):
    return qbittorrent.Torrent(
        hash=_hash(n), name=f"torrent {n}", state=state, progress=progress,
        downloaded=downloaded if downloaded is not None else int(progress * 1000),
        dlspeed=500_000, seeds=3, availability=availability, eta=120,
        added_on=int(time.time()) - added_ago, content_path=content or f"/downloads/torrent {n}",
        has_metadata=has_metadata,
    )


@pytest.fixture
def swarm(monkeypatch, tmp_path):
    """A fake Prowlarr and qBittorrent. A grab adds the torrent; each look at
    it then takes the next of the states the test lined up for it, the last
    one repeating, and its files sit in a folder named after it."""
    root = tmp_path / "torrents"
    root.mkdir()
    state = {"releases": [], "grabbed": [], "states": {}, "files": {}, "present": set(), "said": []}

    monkeypatch.setattr(torrents, "prowlarr_configured", lambda: True)
    monkeypatch.setattr(torrents.qbittorrent, "qbittorrent_configured", lambda: True)
    monkeypatch.setattr(torrents, "_downloads_root", lambda: root)
    monkeypatch.setattr(prowlarr_client, "search_releases", lambda query, protocol: state["releases"])
    monkeypatch.setattr(torrents, "TORRENT_POLL_SECONDS", 0)
    monkeypatch.setattr(torrents.qbittorrent, "save_path", lambda: "/downloads")

    def grab(release):
        state["grabbed"].append(release["title"])
        state["present"].add(release["infoHash"].lower())

    def look(info_hash):
        if info_hash not in state["present"]:
            return None
        queue = state["states"][info_hash]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    monkeypatch.setattr(torrents, "grab", grab)
    monkeypatch.setattr(torrents.qbittorrent, "torrent", look)
    monkeypatch.setattr(torrents.qbittorrent, "files", lambda info_hash: state["files"].get(info_hash, []))
    monkeypatch.setattr(release_files, "read_track", lambda path, artist="": {
        "path": path, "title": path.stem, "track": None, "disc": None, "seconds": 200,
        "lossless": True, "quality": "FLAC 16/44.1", "album": "", "year": "", "audio": True,
    })
    state["root"] = root
    state["progress"] = lambda text: state["said"].append(text)
    return state


def _lands(swarm, n, titles=TITLES, states=None):
    """Torrent n downloads fine and holds these tracks."""
    folder = swarm["root"] / f"torrent {n}"
    folder.mkdir()
    for title in titles:
        (folder / f"{title}.flac").write_bytes(b"x")
    swarm["files"][_hash(n)] = [f"torrent {n}/{title}.flac" for title in titles]
    swarm["states"][_hash(n)] = (states or [_state(n)]) + [_state(n, state="stalledUP", progress=1.0)]


def test_a_finished_torrent_is_copied_track_by_track(swarm):
    swarm["releases"] = [_torrent("Kraftwerk - Computer World (1981) [FLAC]")]
    _lands(swarm, 1)

    results = torrents.fetch_album("Kraftwerk", "Computer World", TITLES, progress=swarm["progress"])

    assert sorted(results) == [0, 1, 2, 3]
    assert results[0]["source"] == "torrents"
    assert results[0]["source_url"].startswith("torrent://")
    assert results[0]["channel"] == "The Pirate Bay · CD FLAC"
    assert any("downloading" in said and "3 seeds" in said for said in swarm["said"])


def test_the_copy_leaves_the_torrents_file_where_it_was(swarm, tmp_path):
    swarm["releases"] = [_torrent("Kraftwerk - Computer World (1981) [FLAC]")]
    _lands(swarm, 1)
    results = torrents.fetch_album("Kraftwerk", "Computer World", TITLES)
    original = swarm["root"] / "torrent 1" / "Pocket Calculator.flac"

    torrents.download(results[0]["source_url"], tmp_path / "staged.flac")

    assert (tmp_path / "staged.flac").read_bytes() == b"x"
    assert original.exists()  # still there, still seeding


def test_a_handle_outside_qbittorrents_folder_is_refused(swarm, tmp_path):
    (tmp_path / "secret.flac").write_bytes(b"x")
    (swarm["root"] / "link").symlink_to(tmp_path)
    for url in ("torrent://../secret.flac", "torrent://link/secret.flac", "torrent://%2Fetc%2Fpasswd.flac"):
        with pytest.raises(Exception, match="not a track"):
            torrents.download(url, tmp_path / "out.flac")


def test_order_is_quality_then_seeders_and_the_unseeded_go_last(swarm):
    found = [
        _torrent("Kraftwerk - Computer World [MP3 320]", 1, seeders=50, categories=MP3),
        _torrent("Kraftwerk - Computer World [FLAC]", 2, seeders=0),
        _torrent("Kraftwerk - Computer World (1981) [FLAC]", 3, seeders=2),
        _torrent("Kraftwerk - Computer World (2009) [FLAC]", 4, seeders=9),
        # Two files for four tracks: one per side, each with its cue sheet, or not.
        _torrent("Kraftwerk - Computer World (Vinyl rip) [FLAC]", 5, seeders=80, files=2),
        # A CD image whose name does not say so: worth a go, after the ones with a file per track.
        _torrent("Kraftwerk - Computer World (1981 CD) [FLAC]", 6, seeders=99, files=2),
    ]
    order = [r["title"] for r in torrents._ranked(found, "Kraftwerk", "Computer World", TITLES, False)]
    assert order == [
        "Kraftwerk - Computer World (2009) [FLAC]",
        "Kraftwerk - Computer World (1981) [FLAC]",
        "Kraftwerk - Computer World (1981 CD) [FLAC]",
        "Kraftwerk - Computer World [MP3 320]",
        "Kraftwerk - Computer World (Vinyl rip) [FLAC]",
        "Kraftwerk - Computer World [FLAC]",
    ]


def test_a_magnet_nobody_answers_is_given_up_on_and_the_next_tried(swarm):
    swarm["releases"] = [_torrent("Kraftwerk - Computer World [FLAC]", 1), _torrent("Kraftwerk - Computer World [FLAC] x", 2)]
    swarm["states"][_hash(1)] = [_state(1, state="metaDL", progress=0, has_metadata=False, added_ago=11 * 60)]
    _lands(swarm, 2)

    results = torrents.fetch_album("Kraftwerk", "Computer World", TITLES, progress=swarm["progress"])

    assert sorted(results) == [0, 1, 2, 3]
    assert swarm["grabbed"] == ["Kraftwerk - Computer World [FLAC]", "Kraftwerk - Computer World [FLAC] x"]
    assert any("the last one found nobody to download it from" in said for said in swarm["said"])


def test_the_file_list_is_checked_before_the_download_finishes(swarm, monkeypatch, capsys):
    monkeypatch.setattr(torrents, "TORRENT_STALL_MINUTES", -1)  # so a miss cannot wait for ever
    swarm["releases"] = [_torrent("Kraftwerk - Computer World [FLAC]", 1)]
    swarm["states"][_hash(1)] = [_state(1)]
    swarm["files"][_hash(1)] = ["Computer World/Side A.flac", "Computer World/Side B.flac"]

    assert torrents.fetch_album("Kraftwerk", "Computer World", TITLES) == {}
    assert "has none of the 4 tracks, going by its file names, and is left in qBittorrent" in capsys.readouterr().out


@pytest.mark.parametrize("states,setting,why", [
    ([_state(1, downloaded=10)], "TORRENT_STALL_MINUTES", "received nothing"),
    ([_state(1, downloaded=10, availability=0.4)], "TORRENT_INCOMPLETE_SWARM_MINUTES", "nobody with all of it"),
])
def test_a_dead_swarm_is_given_up_on(swarm, monkeypatch, capsys, states, setting, why):
    monkeypatch.setattr(torrents, setting, -1)  # at once, rather than in twenty minutes
    swarm["releases"] = [_torrent("Kraftwerk - Computer World [FLAC]", 1)]
    swarm["states"][_hash(1)] = states
    swarm["files"][_hash(1)] = [f"{title}.flac" for title in TITLES]

    assert torrents.fetch_album("Kraftwerk", "Computer World", TITLES) == {}
    assert why in capsys.readouterr().out


def test_a_slow_torrent_gets_three_hours_and_no_more(swarm, capsys):
    swarm["releases"] = [_torrent("Kraftwerk - Computer World [FLAC]", 1)]
    swarm["states"][_hash(1)] = [_state(1, added_ago=3 * 3600 + 60)]
    swarm["files"][_hash(1)] = [f"{title}.flac" for title in TITLES]

    assert torrents.fetch_album("Kraftwerk", "Computer World", TITLES) == {}
    assert "still at 50% after 3 hours, and is left in qBittorrent" in capsys.readouterr().out


def test_waiting_in_qbittorrents_own_queue_is_not_a_stall(swarm, monkeypatch):
    """Nor a dead swarm: a queued torrent is not talking to anybody yet."""
    monkeypatch.setattr(torrents, "TORRENT_STALL_MINUTES", -1)
    monkeypatch.setattr(torrents, "TORRENT_INCOMPLETE_SWARM_MINUTES", -1)
    swarm["releases"] = [_torrent("Kraftwerk - Computer World [FLAC]", 1)]
    queued = _state(1, state="queuedDL", downloaded=0, availability=0)
    _lands(swarm, 1, states=[queued, queued])
    said = []

    results = torrents.fetch_album("Kraftwerk", "Computer World", TITLES, progress=lambda t: said.append(t) or True)

    assert sorted(results) == [0, 1, 2, 3]
    assert any("waiting in qBittorrent's queue" in s for s in said)


def test_one_already_in_qbittorrent_costs_no_attempt(swarm):
    """Given up on last time, finished since: picked up for nothing."""
    swarm["releases"] = [_torrent("Kraftwerk - Computer World [FLAC]", 1)]
    _lands(swarm, 1, states=[_state(1, state="stalledUP", progress=1.0)])
    swarm["present"].add(_hash(1))

    assert sorted(torrents.fetch_album("Kraftwerk", "Computer World", TITLES)) == [0, 1, 2, 3]
    assert swarm["grabbed"] == []


def test_one_already_in_qbittorrent_that_is_still_dead_costs_no_attempt_either(swarm):
    swarm["releases"] = [_torrent(f"Kraftwerk - Computer World [FLAC] {n}", n) for n in range(1, 6)]
    for n in range(1, 6):
        swarm["states"][_hash(n)] = [_state(n, state="metaDL", has_metadata=False, added_ago=3600)]
    swarm["present"].add(_hash(1))

    torrents.fetch_album("Kraftwerk", "Computer World", TITLES)

    assert swarm["grabbed"] == [f"Kraftwerk - Computer World [FLAC] {n}" for n in (2, 3, 4)]


def test_a_torrent_of_one_long_file_is_an_image(swarm, monkeypatch, capsys):
    swarm["releases"] = [_torrent("Kraftwerk - Computer World (1981) [FLAC]", 1)]
    (swarm["root"] / "Computer World.flac").write_bytes(b"x")
    swarm["files"][_hash(1)] = ["Computer World.flac"]
    swarm["states"][_hash(1)] = [_state(1, state="stalledUP", progress=1.0, content="/downloads/Computer World.flac")]
    monkeypatch.setattr(release_files, "read_track", lambda path, artist="": {
        "path": path, "title": path.stem, "track": None, "disc": None, "seconds": 2058,
        "lossless": True, "quality": "FLAC 16/44.1", "album": "", "year": "", "audio": True,
    })

    assert torrents.fetch_album("Kraftwerk", "Computer World", TITLES) == {}
    assert "was one file per side or for the whole album" in capsys.readouterr().out


def test_three_grabs_then_the_album_moves_on_unless_nothing_else_could_fetch_it(swarm):
    swarm["releases"] = [_torrent(f"Kraftwerk - Computer World [FLAC] {n}", n) for n in range(1, 6)]
    for n in range(1, 6):
        swarm["states"][_hash(n)] = [_state(n, state="metaDL", has_metadata=False, added_ago=3600)]

    torrents.fetch_album("Kraftwerk", "Computer World", TITLES)
    assert len(swarm["grabbed"]) == 3

    swarm["grabbed"].clear()
    swarm["present"].clear()
    torrents.fetch_album("Kraftwerk", "Computer World", TITLES, alone=True)
    assert len(swarm["grabbed"]) == 5


def test_a_torrent_without_a_hash_is_never_grabbed_blind(swarm):
    swarm["releases"] = [{**_torrent("Kraftwerk - Computer World [FLAC]", 1), "infoHash": None}]

    assert torrents.fetch_album("Kraftwerk", "Computer World", TITLES) == {}
    assert swarm["grabbed"] == []


def test_qbittorrents_own_paths_are_found_under_the_mounted_folder(swarm):
    (swarm["root"] / "Some Album").mkdir()
    (swarm["root"] / "single.flac").write_bytes(b"x")

    assert torrents._local_path("/downloads/Some Album") == swarm["root"] / "Some Album"
    assert torrents._local_path("/downloads/single.flac") == swarm["root"] / "single.flac"
    assert torrents._local_path("/downloads/Not There") is None


@pytest.mark.parametrize("release,expected", [
    ({"infoHash": "A" * 40}, "a" * 40),
    ({"magnetUrl": "magnet:?xt=urn:btih:" + "b" * 40 + "&dn=x"}, "b" * 40),
    # Base32, as some magnets carry it: 20 bytes of 0xff.
    ({"magnetUrl": "magnet:?xt=urn:btih:" + "7" * 32}, "f" * 40),
    ({"link": "https://example.org/x.torrent"}, ""),
])
def test_a_torrents_hash_comes_from_prowlarr_or_its_magnet(release, expected):
    assert qbittorrent.hash_of(release) == expected


@pytest.mark.parametrize("names,why", [
    (["Album/01 Track.flac", "Album/setup.exe"], "is a fake"),
    (["Album/album.rar", "Album/album.r00"], "is packed"),
    (["Album/01.dsf", "Album/02.dsf"], "is DSD"),
    (["Album/cover.jpg", "Album/info.nfo"], "has no music"),
    (["Album/Pocket Calculator.flac"], "has only 1 of the 4 tracks, going by its file names"),
])
def test_a_file_list_that_is_not_the_album_says_why(names, why):
    with pytest.raises(NotTheAlbum, match=why):
        check_file_names(names, "Kraftwerk", TITLES)


def test_a_wavpack_file_list_is_the_album_too():
    check_file_names([f"Kraftwerk - Computer World/0{n} - {t}.wv" for n, t in enumerate(TITLES, 1)], "Kraftwerk", TITLES)


def test_a_file_list_that_is_the_album_passes():
    check_file_names([f"Kraftwerk - Computer World/0{n} - Kraftwerk - {t}.flac" for n, t in enumerate(TITLES, 1)]
                     + ["Kraftwerk - Computer World/cover.jpg", "Kraftwerk - Computer World/.DS_Store"],
                     "Kraftwerk", TITLES)
