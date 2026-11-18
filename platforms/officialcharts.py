"""
MusicGrabber - UK Official Charts

officialcharts.com renders every chart server-side, so the page itself is the
data: one chart-name link and one chart-artist link per entry. The same markup
serves all seventy-odd charts, so any of them can be watched, not just the
handful the Watched tab offers to add for you.

The page is loaded in SeleniumBase by officialchartspage.py, run as its own
process, because the site's firewall turns away anything that is not a
browser. It takes about seven seconds; this module only reads what came back.

Supports:
  https://www.officialcharts.com/charts/uk-top-40-singles-chart/
  https://www.officialcharts.com/charts/singles-chart/
  https://www.officialcharts.com/charts/end-of-year-singles-chart/
  https://www.officialcharts.com/charts/singles-chart/20261023/7501/  (one past week)

Song charts only. An album chart lists albums and the film and video charts
list films, none of which a playlist can hold, so those say so and stop.

The site writes every name in capitals. The download takes its tags from
MusicBrainz when it can, but the Watched list and any fallback filename show
these, so they are tidied into title case on the way in.
"""

import html
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from fastapi import HTTPException

from core.constants import TIMEOUT_OFFICIAL_CHARTS_BROWSER
from platforms.base import Platform, PlaylistRead

_PAGE_SCRIPT = (Path(__file__).parent / "officialchartspage.py").resolve()

_PLAYLIST_RE = re.compile(
    r'^https?://(?:www\.)?officialcharts\.com/charts/([a-z0-9-]+)/(?:\d{8}/\d+/?)?(?:[?#].*)?$',
    re.IGNORECASE,
)

# One entry: the chart-name link (its href says what kind of thing it is), then
# the chart-artist link straight after it.
_ENTRY_RE = re.compile(
    r'<a\b([^>]*\bclass="[^"]*\bchart-name\b[^"]*"[^>]*)>(.*?)</a>\s*(?:<br\s*/?>)?\s*'
    r'<a\b[^>]*\bclass="[^"]*\bchart-artist\b[^"]*"[^>]*>(.*?)</a>',
    re.DOTALL,
)


def _text(fragment: str) -> str:
    """Tags out, entities decoded, whitespace collapsed. HUNTR/<wbr>X is one name."""
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', '', fragment))).strip()


_VOWELS = set("AEIOUY")


def _tidy_word(word: str) -> str:
    upper = word.upper()
    if upper in ("FT", "FEAT"):
        return upper.lower()
    # No vowels means initials, not a word: DJ, MK, BTS, MGMT stay as they are.
    # Plain ASCII only, or ÉTÉ would count as initials too.
    if len(word) > 1 and word.isascii() and not (set(upper) & _VOWELS):
        return upper
    return word[0].upper() + word[1:].lower()


def tidy_case(text: str) -> str:
    """Title case for a name the site wrote in capitals; anything else untouched.

    Not perfect: SZA becomes Sza and AC/DC becomes Ac/Dc. MusicBrainz puts the
    tags right when it recognises the song, which is most of a singles chart.
    """
    if not text or text != text.upper():
        return text
    return re.sub(r"[^\W\d_]+(?:['’][^\W\d_]+)*", lambda m: _tidy_word(m.group(0)), text)


def _chart_name(page: str, url: str) -> str:
    h1 = re.search(r'<h1[^>]*>(.*?)</h1>', page, re.DOTALL)
    name = _text(h1.group(1)) if h1 else ""
    if not name:
        slug = _PLAYLIST_RE.match(url)
        name = slug.group(1).replace("-", " ").title() if slug else "Official Chart"
    # A dated link is one past week's chart, frozen; say which week.
    dated = re.search(r'/charts/[^/]+/(\d{4})(\d{2})(\d{2})/', url)
    if dated:
        name = f"{name} {dated.group(1)}-{dated.group(2)}-{dated.group(3)}"
    return name


def parse_chart(page: str) -> tuple[list[tuple[str, str]], int]:
    """The chart's songs as (artist, title), in chart order, and how many
    entries were not songs (albums, films) and were left out."""
    # Counted from the title links alone: a film has no artist link to pair with.
    others = sum(
        1 for href in re.findall(r'<a\b[^>]*\bclass="[^"]*\bchart-name\b[^"]*"[^>]*>', page)
        if '"/songs/' not in href
    )
    songs = []
    for attrs, title_html, artist_html in _ENTRY_RE.findall(page):
        href = re.search(r'\bhref="([^"]*)"', attrs)
        if not (href and href.group(1).startswith("/songs/")):
            continue
        # The title link may carry a "New" badge in its own span before the title.
        spans = re.findall(r'<span>(.*?)</span>', title_html, re.DOTALL)
        title = _text(spans[-1] if spans else title_html)
        artist = _text(artist_html)
        if artist and title:
            songs.append((tidy_case(artist), tidy_case(title)))
    return songs, others


def _load_page(url: str) -> str:
    """The chart page's HTML as the browser rendered it, or an HTTPException."""
    # SeleniumBase writes locks and diagnostics relative to its cwd, so it gets
    # private scratch space, and the page lands there too rather than on stdout.
    with tempfile.TemporaryDirectory(prefix="mg-officialcharts-") as work_dir:
        out = Path(work_dir) / "chart.html"
        env = {**os.environ, "OFFICIAL_CHARTS_URL": url, "OFFICIAL_CHARTS_OUT": str(out)}
        try:
            result = subprocess.run(
                ["python3", str(_PAGE_SCRIPT)],
                capture_output=True, text=True, env=env, cwd=work_dir,
                timeout=TIMEOUT_OFFICIAL_CHARTS_BROWSER,
            )
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=504, detail="Timed out loading the Official Charts page.")
        if result.stderr:
            print(f"[Official Charts] browser stderr: {result.stderr[:500]}")
        # SeleniumBase chatters on stdout, so the verdict is the last JSON line.
        verdict = None
        for line in reversed((result.stdout or "").strip().splitlines()):
            if line.strip().startswith("{"):
                try:
                    verdict = json.loads(line)
                    break
                except json.JSONDecodeError:
                    continue
        if not (verdict and verdict.get("success")) or not out.exists():
            error = (verdict or {}).get("error") or (result.stdout or "no answer")[-200:]
            raise HTTPException(status_code=502, detail=f"Could not load the Official Charts page: {error}")
        return out.read_text(encoding="utf-8", errors="ignore")


def fetch_chart(url: str) -> tuple[list[tuple[str, str]], str]:
    """(songs, chart name) for an Official Charts page, or an HTTPException."""
    print(f"[Official Charts] Fetching: {url}")
    page = _load_page(url)
    songs, others = parse_chart(page)
    name = _chart_name(page, url)
    if not songs:
        raise HTTPException(
            status_code=422,
            detail=(
                f"{name} lists albums or films, not songs, so there is nothing to put in a playlist. "
                "Only the song charts can be watched."
                if others else
                "No songs found on that Official Charts page. It may be empty, or the page has changed shape."
            ),
        )
    print(f"[Official Charts] Found {len(songs)} songs in '{name}'")
    return songs, name


def _match_playlist(url: str) -> str | None:
    return url if _PLAYLIST_RE.match(url) else None


def _read_playlist(url: str, user_id: str | None) -> PlaylistRead:
    songs, name = fetch_chart(url)
    return PlaylistRead(songs, name, None, [None] * len(songs))


PLATFORMS = (
    Platform("officialcharts", match_playlist=_match_playlist, read_playlist=_read_playlist),
)
