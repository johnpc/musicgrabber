"""
MusicGrabber - Is this inside that?

The two questions every route that touches a user-supplied path has to ask,
answered once. Standard library only, so core.settings can lean on it without
an import loop.
"""

from pathlib import Path


def resolve_inside(path: Path | str, root: Path | str) -> tuple[Path, Path] | None:
    """Return the resolved path and root when the path is within the root.

    Return None if either resolution raises or the path lands outside the root.
    Paths that do not exist yet are permitted if they would land inside it.
    """
    try:
        resolved_path = Path(path).resolve()
        resolved_root = Path(root).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if resolved_path.is_relative_to(resolved_root):
        return resolved_path, resolved_root
    return None


def inside(path: Path | str, root: Path | str, *, allow_root: bool = True) -> bool:
    """Check resolved containment, including the root unless allow_root is False."""
    resolved = resolve_inside(path, root)
    return resolved is not None and (allow_root or resolved[0] != resolved[1])


def clean_relative(value: str | None, *, strict: bool = False) -> str:
    """A client-supplied subpath, tidied into "a/b/c", or ValueError.

    ".." and NUL are always refused, and the slashes at either end trimmed.
    Lenient mode (the folder pickers and settings) also trims whitespace, turns
    backslashes into slashes and quietly drops empty and "." segments, so
    " /Singles//./Rock/ " becomes "Singles/Rock". Strict mode (the player, which
    matches the result exactly against the index) changes nothing else and
    refuses empty and "." segments instead: a 400 beats a silent fix-up there.
    An empty result comes back as "" for the caller to judge.
    """
    raw = value or ""
    if "\x00" in raw:
        raise ValueError("NUL in path")
    if not strict:
        raw = raw.strip().replace("\\", "/")
    raw = raw.strip("/")
    if not raw:
        return ""
    segments = raw.split("/")
    if ".." in segments:
        raise ValueError("Path traversal not allowed")
    if strict:
        if "" in segments or "." in segments:
            raise ValueError("Empty or '.' segment in path")
        return raw
    return "/".join(segment for segment in segments if segment and segment != ".")
