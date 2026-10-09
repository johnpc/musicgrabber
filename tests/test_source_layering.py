"""The sources split, enforced rather than hoped for.

Monochrome moved house three times in a year, and each move touched a dozen
modules because knowledge about it had leaked everywhere. These tests stop the
leak coming back: sources only use toolkit and lookup code, core only reaches
sources through the registry, and a source that will not load is set aside
while everything else carries on.
"""

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _module_name(path: Path) -> str:
    """core/settings.py -> core.settings, app.py -> app."""
    return ".".join(path.relative_to(ROOT).with_suffix("").parts)


# Every project module by dotted name: the root files plus each package's modules.
PROJECT_FILES = sorted(ROOT.glob("*.py")) + sorted(
    p for p in ROOT.glob("*/*.py")
    if (p.parent / "__init__.py").exists() and p.parent.name != "tests"
)
PROJECT_MODULES = {_module_name(p) for p in PROJECT_FILES}
PROJECT_TOPS = {name.split(".")[0] for name in PROJECT_MODULES}

# What a source may lean on. Everything else in the project is core, and a
# source reaching into core is how a dead provider ends up taking core with it.
SOURCE_MAY_IMPORT = {"core.constants", "core.settings", "core.utils"}
SOURCE_MAY_IMPORT_PACKAGES = ("toolkit",)

# Toolkit and lookups sit underneath the sources, so they must not reach up.
UNDERNEATH_SOURCES = SOURCE_MAY_IMPORT | {"metadata", "coverart", "library.discovery"}
UNDERNEATH_SOURCES_PACKAGES = SOURCE_MAY_IMPORT_PACKAGES


def _in(name: str, modules: set[str], packages: tuple[str, ...]) -> bool:
    return name in modules or name.split(".")[0] in packages


def _imports(path: Path) -> set[str]:
    """Every project module a file imports, top-level and inside functions alike.

    `from core import settings` names the module core.settings, not the package,
    so a from-import of a package resolves to the submodules it pulls in.
    """
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            submodules = {f"{node.module}.{alias.name}" for alias in node.names}
            # The registry is itself a module (sources/__init__.py), so
            # `from sources import monochrome` still counts as naming a source.
            if node.module == "sources":
                names.add(node.module)
                names.update(submodules)
                continue
            found = submodules & PROJECT_MODULES
            names.update(found or {node.module})
    return {name for name in names if name.split(".")[0] in PROJECT_TOPS}


def _source_modules() -> list[Path]:
    return [p for p in (ROOT / "sources").glob("*.py") if p.stem not in ("__init__", "base")]


@pytest.mark.parametrize("path", _source_modules(), ids=lambda p: p.stem)
def test_a_source_uses_only_toolkit_and_lookups(path):
    own_prefix = f"sources.{path.stem}"
    for name in _imports(path):
        if name.split(".")[0] == "sources":
            # Its own helpers (sources.monochrome_*) and the contract only.
            assert name == "sources.base" or name.startswith(own_prefix), (
                f"{path.name} imports another source ({name})"
            )
        else:
            assert _in(name, SOURCE_MAY_IMPORT, SOURCE_MAY_IMPORT_PACKAGES), (
                f"{path.name} reaches into core ({name})"
            )


@pytest.mark.parametrize(
    "path", [p for p in PROJECT_FILES if p.parent.name != "sources"], ids=_module_name,
)
def test_core_reaches_sources_only_through_the_registry(path):
    module = _module_name(path)
    for name in _imports(path):
        if name.split(".")[0] != "sources":
            continue
        assert not _in(module, UNDERNEATH_SOURCES, UNDERNEATH_SOURCES_PACKAGES), (
            f"{module} sits underneath the sources and must not import them ({name})"
        )
        assert name in ("sources", "sources.base"), (
            f"{module} names a source directly ({name}); ask the registry instead"
        )


def test_the_layering_checks_can_see_the_packages():
    """If the module discovery goes blind, every check above passes vacuously."""
    assert {"core.settings", "toolkit.ytdlp", "search.engine", "sources.monochrome"} <= PROJECT_MODULES
    assert "core.settings" in _imports(ROOT / "toolkit" / "ytdlp.py")


def test_a_source_that_will_not_load_is_set_aside(monkeypatch):
    """A broken or deleted source module costs that source, not the application."""
    import sources

    monkeypatch.setattr(sources, "_MODULES", ("zvu4no", "deleted_last_tuesday", "jiosaavn"))
    monkeypatch.setattr(sources, "SOURCES", {})
    monkeypatch.setattr(sources, "UNAVAILABLE", {})

    sources._load()

    assert list(sources.SOURCES) == ["zvu4no", "jiosaavn"]
    assert "deleted_last_tuesday" in sources.UNAVAILABLE
    assert "ModuleNotFoundError" in sources.UNAVAILABLE["deleted_last_tuesday"]


def test_a_retired_source_is_unknown_everywhere_rather_than_fatal():
    """Old queue rows still say mp3phoenix and qbdlx; asking about them is normal."""
    import sources
    from search.source_urls import is_valid_source_url

    assert sources.get("mp3phoenix") is None
    assert sources.pipeline_of("qbdlx") is None
    assert sources.owner_of("https://mp3phoenix.example/track.mp3") is None
    assert not is_valid_source_url("mp3phoenix", "https://mp3phoenix.example/track.mp3")


def test_every_registered_source_keeps_the_contract():
    import sources
    from sources.base import PIPELINES

    assert set(sources.SOURCES) == {
        "youtube", "soundcloud", "zvu4no", "freemp3cloud", "jiosaavn", "soulseek", "monochrome",
    }
    assert not sources.UNAVAILABLE
    for source in sources.SOURCES.values():
        assert source.pipeline in PIPELINES
        if source.pipeline == "direct":
            assert source.download is not None
        assert callable(source.search) and callable(source.health)


def test_health_checks_cover_exactly_the_registered_sources():
    from search import servicecheck
    import sources

    assert set(servicecheck._CHECKS) == set(sources.SOURCES)


def test_undeclared_quality_still_ranks_in_the_long_standing_order():
    """Spread across seven source modules now, so pin the order in one place:
    direct MP3 sites first, opaque streaming formats last."""
    import sources

    order = sorted(sources.SOURCES.values(), key=lambda s: s.unknown_quality_rank, reverse=True)
    assert [s.id for s in order] == [
        "freemp3cloud", "jiosaavn", "zvu4no", "soulseek", "soundcloud", "youtube", "monochrome",
    ]
