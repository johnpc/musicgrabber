"""
MusicGrabber - Source URL validation

The browser hands us a `source` and a `source_url` and asks us to go and fetch
it. Left unchecked that is a request to make the server fetch anything at all,
from inside the container: `http://127.0.0.1:8080/api/...`, the NAS admin panel
next door on the Docker network, `http://169.254.169.254/` on a cloud box. The
declared source proves nothing, since the caller writes that too.

So every source decides which URLs are its own (its owns_url, mostly a hostname
allowlist with exact-or-subdomain matching, see sources/base.py), and the URL
must actually belong to the provider it claims to come from. An unknown or
unloadable source owns nothing.

If a provider moves to a new CDN, downloads from it will start failing here with
a clear message rather than mysteriously; add the new host in its source module.
"""

import sources


def is_valid_source_url(source: str, url: str | None) -> bool:
    """Does this URL genuinely belong to the source that claims it?"""
    registered = sources.get(source)
    url = (url or "").strip()
    return bool(registered and url and registered.owns_url(url))


def validate_source_url(source: str, url: str | None) -> str:
    """Return the URL if it belongs to the source, otherwise complain loudly.

    Raises ValueError, which callers at the HTTP boundary turn into a 400.
    """
    if not is_valid_source_url(source, url):
        registered = sources.get(source)
        expected = registered.expected_hosts if registered else "the source's own hosts"
        raise ValueError(
            f"source_url does not belong to {source or 'that source'} "
            f"(expected {expected})"
        )
    return (url or "").strip()
