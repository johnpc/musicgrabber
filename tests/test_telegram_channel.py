"""A Telegram channel as a watched playlist, with Telegram itself played by a fake."""

import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

pytest.importorskip("telethon")

import platforms
import sources
from core import db
from downloads import acquisition_cycle, worker_ytdlp
from ingest import bulk_import
from ingest.watched_playlists import fetch_playlist_tracks
from search import engine
from tests.test_bulk_import_worker import fresh_db  # noqa: F401
from toolkit import telegram_channel, telegram_connection

CHANNEL = -1001234567890
LINK = "https://t.me/c/1234567890?from=5"


def _post(message_id, performer="Blur", title="Song 2", name="x.mp3", seconds=122, size=1000):
    return SimpleNamespace(id=message_id, file=SimpleNamespace(
        performer=performer, title=title, name=name, duration=seconds, size=size))


class FakeTelegram:
    def __init__(self, posts, noforwards=False, content=b"music, honest"):
        self.posts = sorted(posts, key=lambda p: -p.id)
        self.entity = SimpleNamespace(id=CHANNEL, noforwards=noforwards)
        self.content = content

    async def iter_dialogs(self):
        for entity in (SimpleNamespace(id=-1009, noforwards=False), self.entity):
            yield SimpleNamespace(entity=entity)

    async def iter_messages(self, channel, limit=None, min_id=0, filter=None):
        assert channel is self.entity
        for post in [p for p in self.posts if p.id > min_id][:limit]:
            yield post

    async def get_messages(self, channel, ids):
        return next((p for p in self.posts if p.id == ids), None)

    async def download_media(self, message, file):
        file.write(self.content)


@pytest.fixture
def channel(monkeypatch, tmp_path):
    monkeypatch.setattr(telegram_connection, "DB_PATH", tmp_path / "music.db")
    folder = tmp_path / "telegram"
    folder.mkdir()
    (folder / "connection.json").write_text(json.dumps({"api_id": 1, "api_hash": "a" * 32, "session": "saved"}))
    monkeypatch.setattr(telegram_channel.utils, "get_peer_id", lambda entity: entity.id)
    monkeypatch.setattr(telegram_channel.utils, "get_display_name", lambda entity: "Test Tunes")

    def open_with(*posts, **options):
        fake = FakeTelegram(posts, **options)

        @asynccontextmanager
        async def connected():
            yield fake

        monkeypatch.setattr(telegram_connection, "connected_client", connected)
        return fake

    return open_with


def _read(url=LINK):
    return platforms.require("telegram").read_playlist(url, None)


def test_a_channel_reads_oldest_first_from_its_starting_post(channel):
    channel(_post(4, title="Too old"), _post(5, title="First"), _post(9, title="Second", seconds=None))
    read = _read()
    assert read.name == "Test Tunes" and read.tracks == [("Blur", "First"), ("Blur", "Second")]
    assert [sources.owner_of(url).id for url in read.video_ids] == ["telegram", "telegram"]
    assert platforms.base.read_lengths(read) == [122.0, None]
    assert not read.partial and read.warning is None


def test_posts_that_name_no_song_are_counted_not_guessed(channel):
    channel(_post(5), _post(6, performer="", title="", name="voice.mp3"),
            _post(7, performer=None, title=None, name="03. Pulp - Common_People.flac"))
    read = _read()
    assert read.tracks == [("Blur", "Song 2"), ("Pulp", "Common People")]
    assert "Skipped 1 audio post " in read.warning


def test_a_very_long_channel_says_it_is_partial(channel, monkeypatch):
    monkeypatch.setattr(telegram_channel, "MAX_POSTS", 2)
    channel(*(_post(n, title=str(n)) for n in range(5, 10)))
    read = _read()
    assert read.partial and [title for _, title in read.tracks] == ["8", "9"]


@pytest.mark.parametrize("last, first", [(2, 8), (50, 3)])
def test_last_x_songs_becomes_a_starting_post(channel, last, first):
    channel(_post(3), _post(8), _post(9))
    assert telegram_channel.first_post(CHANNEL, last) == first


def test_a_channel_nobody_may_save_from_is_refused(channel):
    channel(_post(5), noforwards=True)
    with pytest.raises(HTTPException) as refused:
        _read()
    assert refused.value.status_code == 502 and "does not allow" in refused.value.detail


def test_only_the_pickers_links_are_channels():
    telegram = platforms.require("telegram")
    assert telegram.match_playlist(LINK) == LINK
    assert telegram.match_playlist("https://example.com/c/1234567890?from=5") is None
    with pytest.raises(HTTPException):
        telegram.match_playlist("https://t.me/s/some_channel")


@pytest.fixture
def accounts(fresh_db):  # noqa: F811
    with db.db_conn() as conn:
        for name, role, active in (("boss", "admin", 1), ("guest", "user", 1), ("gone", "admin", 0)):
            conn.execute("INSERT INTO users (id, username, password_hash, role, is_active) VALUES (?, ?, 'x', ?, ?)",
                         (name, name, role, active))
        conn.commit()


@pytest.mark.parametrize("who, allowed", [(None, True), ("boss", True), ("guest", False), ("gone", False), ("nobody", False)])
def test_only_an_administrator_reads_or_downloads(channel, accounts, monkeypatch, who, allowed):
    """Checked where every route ends up, so holding a real handle is not enough."""
    channel(_post(5))
    try:
        assert fetch_playlist_tracks(LINK, "telegram", user_id=who).tracks and allowed
    except HTTPException as refused:
        assert refused.status_code == 403 and not allowed

    reached = []
    monkeypatch.setattr(worker_ytdlp, "_wait_for_library", lambda job: True)
    monkeypatch.setattr(worker_ytdlp, "_process_direct_mp3_download", lambda *a, **k: reached.append(a[0]))
    url = telegram_channel.handle(CHANNEL, 5)
    with db.db_conn() as conn:
        conn.execute("INSERT INTO jobs (id, video_id, title, artist, status, source, source_url, user_id) "
                     "VALUES ('j', '', 'Song 2', 'Blur', 'queued', 'telegram', ?, ?)", (url, who))
        conn.commit()
    # Said to be an admin's by the caller; the job's own row knows better.
    worker_ytdlp.process_download("j", "", source_url=url, user_id=None)
    assert reached == (["j"] if allowed else [])


def test_changing_the_account_part_way_through_keeps_nothing(channel, monkeypatch, tmp_path):
    fake = channel(_post(5))
    url = telegram_channel.handle(CHANNEL, 5)

    async def swapped(message, file):
        file.write(b"another account's file")
        saved = json.loads(telegram_connection._path().read_text())
        telegram_connection._path().write_text(json.dumps({**saved, "session": "somebody else"}))

    monkeypatch.setattr(fake, "download_media", swapped)
    with pytest.raises(telegram_connection.TelegramConnectionError, match="changed part-way"):
        telegram_channel.download_post(url, tmp_path / "song.mp3")
    assert list(tmp_path.glob("song*")) == []


def test_a_handle_cannot_be_made_up_or_altered(channel):
    channel()
    real = telegram_channel.handle(CHANNEL, 5)
    assert telegram_channel.read_handle(real) == (CHANNEL, 5)
    signature = real.rsplit("/", 1)[1]
    for forged in (f"telegram://{CHANNEL}/6/{signature}", f"telegram://{CHANNEL}/5/{'0' * 32}", f"telegram://{CHANNEL}/5"):
        assert sources.owner_of(forged) is None
    telegram_connection._path().unlink()
    assert sources.owner_of(real) is None


def test_a_post_is_kept_under_the_type_it_really_is(channel, monkeypatch, tmp_path):
    channel(_post(5))
    checked = []
    monkeypatch.setattr(telegram_channel, "check_attachment", lambda path, seconds: checked.append(seconds) or path.rename(path.with_suffix(".flac")))
    got = sources.get("telegram").download(telegram_channel.handle(CHANNEL, 5), tmp_path / "Blur - Song 2.mp3")
    assert got == tmp_path / "Blur - Song 2.flac" and got.read_bytes() == b"music, honest"
    assert checked == [122]


def test_what_is_not_music_leaves_nothing_behind(channel, tmp_path):
    channel(_post(5), content=b"#EXTM3U\nhttp://192.168.0.1/\n")
    with pytest.raises(ValueError, match="not a music file") as refused:
        sources.get("telegram").download(telegram_channel.handle(CHANNEL, 5), tmp_path / "song.mp3")
    assert refused.value.plain == str(refused.value), "the Queue shows it as it is"
    assert list(tmp_path.glob("song*")) == []


def test_an_enormous_file_is_refused_before_it_is_fetched(channel, monkeypatch, tmp_path):
    fake = channel(_post(5, size=telegram_channel.MAX_ATTACHMENT_BYTES + 1))
    monkeypatch.setattr(fake, "download_media", lambda *a, **k: pytest.fail("downloaded it"))
    with pytest.raises(telegram_connection.TelegramConnectionError, match="too big"):
        telegram_channel.download_post(telegram_channel.handle(CHANNEL, 5), tmp_path / "song.mp3")


def test_it_is_never_searched_or_offered():
    telegram = sources.get("telegram")
    assert telegram.pinned_only
    assert "telegram" not in engine._enabled_sources(include_slow=True)
    assert engine.search_source("telegram", "blur", 5) == []


def test_an_import_takes_the_posts_own_file_without_searching(channel, fresh_db, monkeypatch):  # noqa: F811
    channel(_post(5))
    url = telegram_channel.handle(CHANNEL, 5)
    monkeypatch.setattr(bulk_import, "search_all_cached", lambda *a, **k: pytest.fail("searched"))
    monkeypatch.setattr(bulk_import, "spawn_daemon_thread", lambda *a, **k: None)
    picked = []
    monkeypatch.setattr(bulk_import, "process_acquisition_cycle", lambda job, best, *a, **k: picked.append(best))
    import_id = bulk_import.start_bulk_import_for_tracks([("Blur", "Song 2")], False, original_youtube_video_ids=[url])
    bulk_import.process_bulk_import_worker(import_id)
    assert [(p["source"], p["source_url"]) for p in picked] == [("telegram", url)]


def test_a_pinned_post_is_not_mistaken_for_a_youtube_video(monkeypatch):
    monkeypatch.setattr(acquisition_cycle, "get_setting_bool", lambda *a, **k: True)
    ask = acquisition_cycle._requested_video_fallback_candidate
    assert ask("telegram://-100/5/abc", "Blur", "Song 2", None, None) is None
    assert ask("dQw4w9WgXcQ", "Blur", "Song 2", None, None)["source"] == "youtube"


def test_the_picker_makes_links_the_importer_reads():
    link = platforms.require("telegram").channel_link(CHANNEL, 5)
    assert link == LINK and platforms.detect_playlist(link) == ("telegram", link)


@pytest.mark.parametrize("file_name, expected", [
    ("07-Seal-Kiss_From_A_Rose_Piano_Instrumental.mp3", ("Seal", "Kiss From A Rose Piano Instrumental")),
    ("12-daft_punk-one_more_time.flac", ("daft punk", "one more time")),
    ("07-Anti-Hero.mp3", None),               # could just be track 7, "Anti-Hero"
    ("Anti-Hero_(Acoustic).mp3", None),
    ("07-Jay-Z-99_Problems.mp3", None),       # which hyphen?
    ("07-_-Kiss_From_A_Rose.mp3", None),
    ("07 - Seal - Kiss From A Rose.mp3", ("Seal", "Kiss From A Rose")),
])
def test_a_compact_file_name_is_read_only_when_it_is_unmistakable(file_name, expected):
    from toolkit.telegram_channel import names_of

    assert names_of(None, None, file_name) == expected
