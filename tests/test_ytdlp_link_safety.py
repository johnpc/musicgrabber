"""Nothing pasted as a YouTube playlist reaches yt-dlp as an option or another address.

Reported privately in December 2026: the playlist check looked for a YouTube
address anywhere in the text, and Mixes and personalised playlists then handed
yt-dlp the whole text. Offline throughout; yt-dlp is never run.
"""

import ast
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import platforms
from platforms import youtube
from toolkit import soundcloud_runner

VIDEO = "dQw4w9WgXcQ"
MIX = f"RD{VIDEO}"

REFUSED = [
    f"--config-locations=/does/not/exist?https://www.youtube.com/watch?v=x&list={MIX}",
    f"--exec=id https://www.youtube.com/watch?v={VIDEO}&list={MIX}",
    f"http://127.0.0.1:9/internal?u=https://www.youtube.com/watch?v=x&list={MIX}",
    f"http://127.0.0.1:9/watch?v={VIDEO}&list={MIX}",
    f"https://www.youtube.com.example.org/watch?v={VIDEO}&list={MIX}",
    f"https://www.youtube.com@127.0.0.1/watch?v={VIDEO}&list={MIX}",
    f"https://notyoutube.com/playlist?list={MIX}",
    f"file://www.youtube.com/playlist?list={MIX}",
    f"https://www.youtube.com/redirect?q=http://127.0.0.1/&list={MIX}",
    f"https://www.youtube.com/watch?v=x&list={MIX}",
    f"https://www.youtube.com/watch?v={VIDEO}&v=aaaaaaaaaaa&list={MIX}",
    f"https://www.youtube.com/watch?v={VIDEO}&list={MIX}&list=PLother",
    f"https://www.youtube.com/watch?v={VIDEO}&list={MIX}&list=",
    f"https://www.youtube.com/watch?v={VIDEO}&v=&list={MIX}",
    f"https://www.youtube.com/playlist?v={VIDEO}&v=&list={MIX}",
    f"https://www.youtube.com/watch?v={VIDEO}&mylist={MIX}",
    f"https://www.youtube.com/playlist?list={MIX}%20--exec",
    "https://www.youtube.com/playlist?list=",
    "https://[broken/playlist?list=RDx",
    "",
]

ACCEPTED = [
    (f"https://www.youtube.com/watch?v={VIDEO}&list={MIX}&start_radio=1&index=3",
     MIX, f"https://www.youtube.com/watch?v={VIDEO}&list={MIX}"),
    (f"  http://music.youtube.com/watch?list={MIX}&v={VIDEO}#t=4 ",
     MIX, f"https://music.youtube.com/watch?v={VIDEO}&list={MIX}"),
    ("https://music.youtube.com/playlist?list=RDTMAK5uy_abc&si=tracking",
     "RDTMAK5uy_abc", "https://music.youtube.com/playlist?list=RDTMAK5uy_abc"),
    ("https://music.youtube.com/playlist?list=LM", "LM", "https://music.youtube.com/playlist?list=LM"),
    ("https://youtube.com/playlist?list=PLabc_-1", "PLabc_-1", "https://www.youtube.com/playlist?list=PLabc_-1"),
]


@pytest.fixture
def commands(monkeypatch):
    seen = []

    def run(cmd, *args, **kwargs):
        seen.append(cmd)
        line = json.dumps({"id": VIDEO, "title": "Artist - Song", "playlist_title": "Mix"})
        return subprocess.CompletedProcess(cmd, 0, line, ""), False

    monkeypatch.setattr(youtube, "run_ytdlp_with_retries", run)
    monkeypatch.setattr(youtube, "_ytdlp_base_args", lambda *a, **k: [])
    monkeypatch.setattr(youtube, "resolve_cookie_file", lambda *a, **k: "/tmp/cookies.txt")
    return seen


@pytest.mark.parametrize("pasted", REFUSED)
def test_anything_but_a_youtube_playlist_link_never_reaches_ytdlp(commands, pasted):
    assert youtube._match_playlist(pasted) is None
    # Watched playlists saved before the fix skip the match and are read directly.
    with pytest.raises(HTTPException) as refused:
        platforms.require("youtube").read_playlist(pasted, None)
    assert refused.value.status_code == 400
    assert commands == []


@pytest.mark.parametrize("pasted,playlist_id,rebuilt", ACCEPTED)
def test_a_real_link_reaches_ytdlp_as_one_rebuilt_address(commands, pasted, playlist_id, rebuilt):
    assert youtube._match_playlist(pasted) == playlist_id
    assert youtube._read_playlist(pasted, None).tracks == [("Artist", "Song")]
    assert commands[0][-2:] == ["--", rebuilt]
    assert commands[0].count("--") == 1


def test_every_ytdlp_command_ends_its_options_before_the_link():
    """The second lock: whatever the last argument is, yt-dlp cannot read it as an option."""
    found, bare = 0, []
    for path in ROOT.rglob("*.py"):
        parts = path.relative_to(ROOT).parts
        if parts[0].startswith(".") or parts[0] == "tests":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.List) or len(node.elts) < 2:
                continue
            first, before_last = node.elts[0], node.elts[-2]
            if isinstance(first, ast.Constant) and first.value == "yt-dlp":
                found += 1
                if not (isinstance(before_last, ast.Constant) and before_last.value == "--"):
                    bare.append(f"{'/'.join(parts)}:{node.lineno}")
    assert found >= 12
    assert bare == []


def test_the_soundcloud_helper_keeps_its_own_options_ahead_of_the_link(monkeypatch):
    seen = []
    device = SimpleNamespace(private_key=1, client_id=1)
    monkeypatch.setitem(sys.modules, "pywidevine", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "pywidevine.device",
                        SimpleNamespace(Device=SimpleNamespace(load=lambda path: device)))
    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=object, main=seen.append))

    link = "https://soundcloud.com/artist/track"
    assert soundcloud_runner.main(["--device-file", "/data/device.wvd", "-f", "bestaudio", "--", link]) == 0

    assert seen[0][-2:] == ["--", link]
    assert "--use-postprocessor" in seen[0] and "--quiet" in seen[0]
    assert "--device-file" not in seen[0]
