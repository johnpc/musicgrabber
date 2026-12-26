"""Read the release pages loaded by Spotify's public discography view."""

import re
import time


def read_discography(page, artist_id: str, deadline: float, stall_seconds: int) -> dict:
    from playwright.sync_api import Error

    releases_by_position = {}
    total = None
    artist_uri = f"spotify:artist:{artist_id}"

    def capture(response):
        nonlocal total
        if not response.url.startswith("https://api-partner.spotify.com/") or not response.ok:
            return
        try:
            request = response.request.post_data_json
            if request.get("operationName") != "queryArtistDiscographyAll":
                return
            variables = request["variables"]
            if variables["uri"] != artist_uri:
                return
            catalogue = response.json()["data"]["artistUnion"]["discography"]["all"]
            total = catalogue["totalCount"]
            for position, entry in enumerate(catalogue["items"], start=variables["offset"]):
                # Each entry can contain alternate editions. Spotify's page
                # shows the first release of each entry.
                editions = entry["releases"]["items"]
                if editions and re.fullmatch(r"[A-Za-z0-9]{22}", editions[0].get("id", "")):
                    release = editions[0]
                    releases_by_position[position] = {
                        "id": release["id"],
                        "track_count": release["tracks"]["totalCount"],
                    }
        except (AttributeError, Error, KeyError, TypeError, ValueError):
            return

    page.on("response", capture)
    url = f"https://open.spotify.com/artist/{artist_id}/discography/all"
    page.goto(url, timeout=60000, wait_until="domcontentloaded")
    if "accounts.spotify.com" in page.url or "/login" in page.url:
        return {"success": False, "error": "spotify_cookies_expired"}

    artist_link = page.locator(f'main a[href="/artist/{artist_id}"]').first
    artist = artist_link.inner_text(timeout=30000).strip()
    if total is None or len(releases_by_position) < total:
        # Grid view keeps a large discography short enough to page through
        # without loading the track rows for every release into the browser.
        try:
            page.locator('main button[aria-controls="sort-and-view-picker"]').click(timeout=2000)
            page.get_by_role("menuitemradio", name="Grid", exact=True).click(timeout=2000)
        except Error:
            page.keyboard.press("Escape")
        page.locator("main").hover(timeout=5000)

    progress_at = time.monotonic()
    while total is None or len(releases_by_position) < total:
        if time.monotonic() >= min(deadline, progress_at + stall_seconds):
            break
        previous_count = len(releases_by_position)
        page.mouse.wheel(0, 560)
        page.wait_for_timeout(300)
        if len(releases_by_position) > previous_count:
            progress_at = time.monotonic()

    if not releases_by_position:
        return {"success": False, "error": "No releases were found on the Spotify discography page."}
    releases = {}
    for position in sorted(releases_by_position):
        release = releases_by_position[position]
        releases.setdefault(release["id"], release)
    return {
        "success": True,
        "playlist_name": f"{artist} - Spotify Discography",
        "releases": list(releases.values()),
        "partial": total is None or len(releases_by_position) < total,
    }
