"""A stand-in Source for tests that need one without a network behind it."""

import dataclasses

import sources
from sources.base import Source


def fake_source(source_id: str = "unit", search=lambda query, limit: [], **overrides) -> Source:
    """A minimal, always-healthy source. Override any Source field by keyword."""
    fields = dict(
        id=source_id,
        label=source_id.title(),
        badge="U",
        colour="#000000",
        pipeline="ytdlp",
        search=search,
        health=lambda: (True, ""),
        owns_url=lambda url: False,
        estimate_tier=lambda result: (0, False),
        max_per_search=4,
    )
    fields.update(overrides)
    return Source(**fields)


def like(source_id: str, **overrides) -> Source:
    """A registered source with some fields swapped, keeping its real caps and flags."""
    return dataclasses.replace(sources.get(source_id), **overrides)
