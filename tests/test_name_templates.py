"""Naming templates: what a download's folders and file are called.

The engine on its own (rendering, the tidying an empty token does, Lidarr's
names, validation), the templates the old toggles still describe, a custom
template through plan_final_path, and the Settings API's validation and preview.
"""
import pytest

from downloads import name_templates as nt
from package_view import downloads

V = dict(nt.EXAMPLE_VALUES)


@pytest.mark.parametrize("template, values, expected", [
    ("{Artist}/{Title}", {}, ["Radiohead", "Karma Police"]),
    ("{Artist} - {Title}", {}, ["Radiohead - Karma Police"]),
    ("{Album} ({Year})/{track:00} - {Title}", {}, ["OK Computer (1997)", "06 - Karma Police"]),
    # An empty token takes its brackets and separators with it.
    ("{Album} ({Year})/{track:00} - {Title}", {"year": "", "track": None}, ["OK Computer", "Karma Police"]),
    ("{Artist} - {disc:00}-{track} - {Title}", {}, ["Radiohead - 06 - Karma Police"]),
    ("{Artist} - {disc:00}-{track} - {Title}", {"track": None}, ["Radiohead - Karma Police"]),
    ("[{Year}] {Album}/{Title}", {"year": None}, ["OK Computer", "Karma Police"]),
    # A folder with nothing to say is left out rather than named "".
    ("{Artist}/{Album}/{Title}", {"album": ""}, ["Radiohead", "Karma Police"]),
    # Lidarr's own names, pasted straight in.
    ("{Artist Name}/{Album Title} ({Release Year})/{medium:00}-{track:00} {Track Title}", {},
     ["Radiohead", "OK Computer (1997)", "06 Karma Police"]),
    ("{ARTIST}/{title}", {}, ["Radiohead", "Karma Police"]),
    # {Lead Artist} is the credit's first artist, and the whole credit when nobody said.
    ("{Lead Artist}/{Artist} - {Title}", {"artist": "Daft Punk & Pharrell Williams", "lead artist": "Daft Punk"},
     ["Daft Punk", "Daft Punk & Pharrell Williams - Karma Police"]),
    ("{Lead Artist}/{Title}", {"lead artist": ""}, ["Radiohead", "Karma Police"]),
])
def test_rendering(template, values, expected):
    assert nt.render(template, {**V, **values}) == expected


def test_a_value_is_never_tidied_or_split():
    parts = nt.render("{Artist}/{Title}", {**V, "artist": "AC/DC", "title": "Re-Up - - (Live)"})
    assert parts == ["ACDC", "Re-Up - - (Live)"]


def test_track_padding_follows_the_album_unless_told():
    box_set = {**V, "track": 7, "track_total": 120}
    assert nt.render("{track} {Title}", box_set) == ["007 Karma Police"]
    assert nt.render("{track:00} {Title}", box_set) == ["07 Karma Police"]
    assert nt.render("{track:0} {Title}", box_set) == ["7 Karma Police"]


def test_disc_is_blank_on_a_single_disc_release():
    assert nt.render("{disc}-{track} {Title}", V) == ["06 Karma Police"]
    assert nt.render("{disc}-{track} {Title}", {**V, "disc": 2, "disc_total": 2}) == ["2-06 Karma Police"]


def test_a_nameless_artist_is_unknown_not_blank():
    assert nt.render("{Artist} - {Title}", {**V, "artist": "..."}) == ["Unknown Artist - Karma Police"]


@pytest.mark.parametrize("kind, template, problem", [
    ("singles", "{Artist}/{Title}", None),
    ("singles", "{Artist}/{Album}/{track} - {Title}", None),
    ("albums", "{Album} ({Year})/{Album Artist} - {Album} - {track:00} - {Title}", None),
    ("singles", "", "empty"),
    ("singles", "{Artist}/{Foo} {Title}", "Unknown {Foo}"),
    ("singles", "{Artist}/{track:xx} {Title}", "padding"),
    ("singles", "{Artist}: {Title}", "cannot contain"),
    ("singles", "{Artist}/{Album}", "needs {Title}"),
    ("singles", "a/b/{Artist}/{Title}", "two folders"),
    ("singles", "{Artist}//{Title}", "empty parts"),
    ("singles", "../{Title}", "empty parts"),
    ("singles", "{Artist}/{Title", "not matched"),
    ("albums", "{Artist}/{Album}/{Title}", "album folder and a file name"),
    ("albums", "{Year}/{Title}", "needs {Album}"),
    ("albums", "{Album} {track}/{Title}", "can only use"),
])
def test_validation(kind, template, problem):
    found = nt.validate(kind, template)
    if problem is None:
        assert found is None
    else:
        assert found and problem in found


@pytest.fixture
def toggles(monkeypatch):
    settings = {}
    monkeypatch.setattr(nt, "get_setting_bool", lambda key, default=False, user_id=None: settings.get(key, default))
    monkeypatch.setattr(nt, "get_setting", lambda key, default=None, user_id=None: settings.get(key, default))
    return settings


@pytest.mark.parametrize("set_toggles, singles, albums", [
    ({}, "{Artist}/{Title}", "{Album}/{Title}"),
    ({"organise_by_artist": False}, "{Artist} - {Title}", "{Album}/{Album Artist} - {Title}"),
    ({"include_track_number_in_filename": True},
     "{Artist}/{disc:00}-{track} - {Title}", "{Album}/{disc:00}-{track} - {Title}"),
    ({"album_folder_year": True}, "{Artist}/{Title}", "{Album} ({Year})/{Title}"),
])
def test_the_old_toggles_become_the_default_template(toggles, set_toggles, singles, albums):
    toggles.update(set_toggles)
    assert nt.singles_template() == singles
    assert nt.albums_template() == albums


def test_a_saved_template_wins_and_a_broken_one_is_ignored(toggles):
    toggles["singles_template"] = "{Artist}/{Album}/{Title}"
    assert nt.singles_template() == "{Artist}/{Album}/{Title}"
    toggles["singles_template"] = "{Nonsense}"
    assert nt.singles_template() == "{Artist}/{Title}"


def test_the_legacy_templates_name_files_exactly_as_the_toggles_did():
    # Organised and numbered: "06 - Title", "02-06 - Title" on a second disc.
    assert nt.render("{Artist}/{disc:00}-{track} - {Title}", V) == ["Radiohead", "06 - Karma Police"]
    two_discs = {**V, "disc": 2, "disc_total": 2}
    assert nt.render("{Artist}/{disc:00}-{track} - {Title}", two_discs)[-1] == "02-06 - Karma Police"
    # Flat and numbered: "Artist - 06 - Title".
    assert nt.render("{Artist} - {disc:00}-{track} - {Title}", V) == ["Radiohead - 06 - Karma Police"]


def test_a_repeated_title_is_numbered_just_before_its_title():
    template = "{Album}/{Album Artist} - {Title}"
    assert nt.album_file_stem(template, V) == "Radiohead - Karma Police"
    assert nt.album_file_stem(template, V, force_number=True) == "Radiohead - 06 - Karma Police"
    assert nt.album_file_stem(template, {**V, "disc": 2, "disc_total": 2}, force_number=True) \
        == "Radiohead - 02-06 - Karma Police"
    # A template already numbering its tracks only gains the disc it lacks.
    numbered = "{Album}/{track} - {Title}"
    assert nt.album_file_stem(numbered, V, force_number=True) == "06 - Karma Police"
    assert nt.album_file_stem(numbered, {**V, "disc": 2, "disc_total": 2}, force_number=True) \
        == "02-06 - Karma Police"


def test_the_album_folder_and_artist_folder_questions():
    assert nt.album_folder("{Year} - {Album}/{Title}", V) == "1997 - OK Computer"
    assert nt.singles_artist_folder("{Artist}/{Title}") == "artist"
    assert nt.singles_artist_folder("{Artist Name}/{Album}/{Title}") == "artist"
    assert nt.singles_artist_folder("{Lead Artist}/{Title}") == "lead artist"
    assert not nt.singles_artist_folder("{Artist} - {Title}")
    assert not nt.singles_artist_folder("{Artist} ({Year})/{Title}")
    assert not nt.singles_artist_folder("{Lead Artist} - {Title}")
    assert not nt.singles_artist_folder("{Album Artist}/{Title}")


# ── Through plan_final_path ─────────────────────────────────────────────

@pytest.fixture
def planner(tmp_path, monkeypatch):
    from core import settings as core_settings
    toggles = {}
    # Through the package view, which patches every downloads module at once,
    # the template engine included.
    monkeypatch.setattr(nt, "get_setting", lambda key, default=None, user_id=None: toggles.get(key, default))
    music = tmp_path / "music"
    # The real get_download_dir, so the template (and {Lead Artist}) decides the folder.
    monkeypatch.setattr(core_settings, "get_singles_dir", lambda user_id=None: music / "Singles")
    monkeypatch.setattr(downloads, "get_download_dir", core_settings.get_download_dir)
    monkeypatch.setattr(downloads, "get_singles_dir", lambda user_id=None: music / "Singles")
    monkeypatch.setattr(downloads, "get_albums_dir", lambda user_id=None: music / "Albums")
    monkeypatch.setattr(downloads, "get_setting_bool", lambda key, default=False, user_id=None: toggles.get(key, default))
    monkeypatch.setattr(downloads, "_watched_playlist_m3u_disabled", lambda name, user_id: False)
    staged = tmp_path / "staged.flac"
    staged.write_bytes(b"audio")

    def plan(job=None, mb=None, **tags):
        from downloads.finish import TrackJob
        job = job or TrackJob(job_id="job-1", dest_dir=music / "Singles" / "radiohead", stem="x")
        values = dict(artist="radiohead", tag_artist="Radiohead", tag_title="Karma Police",
                      tag_album_artist=None, track_number=6, track_total=12,
                      tag_album="OK Computer", year="1997")
        values.update(tags)
        return downloads.plan_final_path(job, staged, mb_metadata=mb, stem_fallback="fb", **values)
    return type("Planner", (), {"music": music, "plan": staticmethod(plan), "toggles": toggles})


def test_a_custom_singles_template_names_the_single(planner):
    planner.toggles["singles_template"] = "{Artist}/{Album} ({Year})/{track} - {Title}"
    final, album_dir, _ = planner.plan()
    assert final == planner.music / "Singles" / "Radiohead" / "OK Computer (1997)" / "06 - Karma Police.flac"
    assert album_dir is None


def test_a_flat_custom_singles_template(planner):
    planner.toggles["singles_template"] = "{Year} - {Artist} - {Title}"
    final, _, _ = planner.plan()
    assert final == planner.music / "Singles" / "1997 - Radiohead - Karma Police.flac"


def test_a_routed_single_takes_the_albums_template(planner):
    planner.toggles.update(auto_album_singles=True, albums_template="{Year} - {Album}/{track} - {Title}")
    final, album_dir, album_artist = planner.plan(
        mb={"album": "OK Computer", "album_artist": "Radiohead", "year": "1997"})
    assert album_dir == planner.music / "Albums" / "Radiohead" / "1997 - OK Computer"
    assert final == album_dir / "06 - Karma Police.flac"
    assert album_artist == "Radiohead"


def test_a_routed_single_finds_the_album_folder_the_template_made(planner):
    planner.toggles.update(auto_album_singles=True, albums_template="{Year} - {Album}/{Title}")
    existing = planner.music / "Albums" / "Radiohead" / "1997 - OK Computer"
    existing.mkdir(parents=True)
    _final, album_dir, _ = planner.plan(mb={"album": "OK Computer", "album_artist": "Radiohead", "year": "1997"})
    assert album_dir == existing


def test_an_album_track_takes_the_albums_template_in_its_own_folder(planner):
    from downloads.finish import TrackJob
    planner.toggles["albums_template"] = "{Album}/{Album Artist} - {track:00} - {Title}"
    folder = planner.music / "Albums" / "Radiohead" / "OK Computer"
    job = TrackJob(job_id="job-1", dest_dir=folder, stem="x", override_dir=str(folder),
                   album={"album_artist": "Radiohead", "track_title": "Karma Police",
                          "title_unique": True, "stem_unique": True})
    final, _, _ = planner.plan(job=job)
    assert final == folder / "Radiohead - 06 - Karma Police.flac"


# ── {Lead Artist} (GitLab #132) ─────────────────────────────────────────

def test_lead_artist_is_a_singles_preset_and_never_an_album_folder():
    assert "{Lead Artist}/{Title}" in nt.SINGLES_PRESETS
    assert nt.validate("singles", "{Lead Artist}/{Title}") is None
    assert nt.validate("albums", "{Album}/{Lead Artist} - {Title}") is None
    assert "can only use" in nt.validate("albums", "{Album} {Lead Artist}/{Title}")


@pytest.mark.parametrize("credit, lead", [
    ("Calvin Harris feat. Ellie Goulding", "Calvin Harris"),
    ("Calvin Harris ft. Ellie Goulding", "Calvin Harris"),
    ("Calvin Harris (feat. Ellie Goulding)", "Calvin Harris"),
    # Text alone cannot tell a guest from a band: these stay whole.
    ("Simon & Garfunkel", "Simon & Garfunkel"),
    ("Tyler, The Creator", "Tyler, The Creator"),
    ("Earth, Wind & Fire", "Earth, Wind & Fire"),
    ("Kendrick Lamar & Lefty GunPlay", "Kendrick Lamar & Lefty GunPlay"),
    ("", ""),
])
def test_lead_artist_from_text_drops_only_a_feat_guest(credit, lead):
    from core.utils import lead_artist
    assert lead_artist(credit) == lead


def test_musicbrainz_names_the_lead_from_its_own_list_of_artists():
    from metadata.musicbrainz import lead_credit
    assert lead_credit([{"name": "Kendrick Lamar", "joinphrase": " & "}, {"name": "Lefty GunPlay"}]) == "Kendrick Lamar"
    assert lead_credit([{"artist": {"name": "Simon & Garfunkel"}}]) == "Simon & Garfunkel"
    assert lead_credit([]) is None and lead_credit(None) is None


def test_a_lead_artist_template_files_the_track_under_musicbrainz_lead(planner):
    planner.toggles["singles_template"] = "{Lead Artist}/{Title}"
    final, _, _ = planner.plan(tag_artist="Kendrick Lamar & Lefty GunPlay", tag_title="tv off",
                               lead_artist="Kendrick Lamar")
    assert final == planner.music / "Singles" / "Kendrick Lamar" / "tv off.flac"


def test_without_musicbrainz_the_lead_is_read_from_the_text(planner):
    planner.toggles["singles_template"] = "{Lead Artist}/{Title}"
    final, _, _ = planner.plan(tag_artist="Calvin Harris feat. Ellie Goulding", tag_title="Outside")
    assert final == planner.music / "Singles" / "Calvin Harris" / "Outside.flac"
    final, _, _ = planner.plan(tag_artist="Simon & Garfunkel", tag_title="America")
    assert final == planner.music / "Singles" / "Simon & Garfunkel" / "America.flac"


def test_the_artist_template_still_files_by_the_whole_credit(planner):
    planner.toggles["singles_template"] = "{Artist}/{Title}"
    final, _, _ = planner.plan(tag_artist="Kendrick Lamar & Lefty GunPlay", tag_title="tv off",
                               lead_artist="Kendrick Lamar")
    assert final == planner.music / "Singles" / "Kendrick Lamar & Lefty GunPlay" / "tv off.flac"


def test_a_lidarr_style_album_folder_is_recognised_as_the_album(tmp_path, monkeypatch):
    from ingest import albums
    assert albums._folder_names_equivalent("OK Computer", "1997 - OK Computer", album=True)
    assert albums._folder_names_equivalent("OK Computer", "OK Computer - 1997", album=True)
    assert albums._folder_names_equivalent("1999", "1982 - 1999", album=True)
    assert not albums._folder_names_equivalent("Kid A", "1997 - OK Computer", album=True)


# ── The Settings API ────────────────────────────────────────────────────

def test_a_broken_template_is_refused_with_a_reason(api, base_url):
    r = api.put(f"{base_url}/api/settings", json={"singles_template": "{Artist}/{Nonsense} {Title}"}, timeout=10)
    assert r.status_code == 400
    assert "Unknown {Nonsense}" in r.json()["detail"]


def test_the_preview_shows_an_example_and_says_what_is_wrong(api, base_url):
    r = api.post(f"{base_url}/api/settings/naming-preview", json={
        "singles_template": "{Artist}/{track} - {Title}", "albums_template": "{Album}",
        "singles_subdir": "Singles", "albums_subdir": "Albums",
    }, timeout=10)
    assert r.status_code == 200
    data = r.json()
    assert data["singles"]["example"] == "Singles/Radiohead/06 - Karma Police.flac"
    assert data["singles"]["error"] is None
    assert data["albums"]["example"] is None and "needs {Title}" in data["albums"]["error"]
    assert "{Artist}/{Title}" in data["presets"]["singles"]
    assert data["singles"]["guest_example"] is None


def test_the_preview_shows_where_a_guest_track_goes_under_lead_artist(api, base_url):
    r = api.post(f"{base_url}/api/settings/naming-preview", json={
        "singles_template": "{Lead Artist}/{Title}", "singles_subdir": "Singles", "albums_subdir": "Albums",
    }, timeout=10)
    assert r.status_code == 200
    singles = r.json()["singles"]
    assert singles["error"] is None
    assert singles["guest_example"] == "Singles/Daft Punk/Get Lucky.flac"
    assert "{Lead Artist}/{Title}" in r.json()["presets"]["singles"]


def test_the_settings_page_opens_with_the_template_in_use(api, base_url):
    settings = api.get(f"{base_url}/api/settings", timeout=10).json()["settings"]
    assert settings["singles_template"] and not nt.validate("singles", settings["singles_template"])
    assert settings["albums_template"] and not nt.validate("albums", settings["albums_template"])
