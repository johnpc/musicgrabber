"""Routes that can match the same request live in the same router.

FastAPI tries routes in the order they were added, so GET /api/jobs/downloadable
only works because it is added before GET /api/jobs/{job_id}. Inside one router
that order is the file's order and plain to see. Across routers it would be the
order app.py happens to include them in, which nobody reading routes/jobs.py
would think to check. Keeping every such pair in one router means an area can be
added to app.py, or dropped from it, without changing what any other URL means.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest


def _segments(path):
    return path.strip("/").split("/")


def _can_match_the_same_request(a, b):
    if not set(a.methods) & set(b.methods):
        return False
    sa, sb = _segments(a.path), _segments(b.path)
    if len(sa) != len(sb):
        return False
    return all(x == y or x.startswith("{") or y.startswith("{") for x, y in zip(sa, sb))


@pytest.fixture(scope="module")
def api_routes():
    pytest.importorskip("fastapi")
    from fastapi.routing import APIRoute
    import app

    # Newer FastAPI includes a router lazily, as one wrapper holding the router's
    # routes; older versions copied them straight into app.routes. Either way the
    # list comes out in include order, which is the order that matters.
    routes = []
    for entry in app.app.routes:
        inner = getattr(entry, "original_router", None)
        if inner is not None:
            assert not entry.include_context.prefix, "app.py includes routers with no prefix; so does this test"
        routes.extend(r for r in (inner.routes if inner is not None else [entry]) if isinstance(r, APIRoute))
    return routes


def test_overlapping_routes_share_a_router(api_routes):
    for i, a in enumerate(api_routes):
        for b in api_routes[i + 1:]:
            if _can_match_the_same_request(a, b):
                assert a.endpoint.__module__ == b.endpoint.__module__, (
                    f"{sorted(a.methods)} {a.path} ({a.endpoint.__module__}) and "
                    f"{sorted(b.methods)} {b.path} ({b.endpoint.__module__}) can match the "
                    "same request, so their order matters; put them in one router"
                )


def test_the_check_can_see_an_overlap(api_routes):
    """Guard against the test above passing because it never finds a pair."""
    by_path = {(r.path, m) for r in api_routes for m in r.methods}
    assert ("/api/jobs/downloadable", "GET") in by_path
    assert ("/api/jobs/{job_id}", "GET") in by_path
    downloadable = next(r for r in api_routes if r.path == "/api/jobs/downloadable")
    by_id = next(r for r in api_routes if r.path == "/api/jobs/{job_id}" and "GET" in r.methods)
    assert _can_match_the_same_request(downloadable, by_id)
