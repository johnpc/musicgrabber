"""Amazon Music is a road into Zarz, not a source of its own: one switch, one
chip, one health light, and picking Zarz anywhere picks both roads."""

import dataclasses

import sources
from ingest import acquisition
from search import engine, servicecheck
from sources import base


def test_amazon_is_a_route_of_zarz():
    assert sources.get("amazon").route_of == "zarz"
    assert sources.get("zarz").route_of == ""


def test_the_zarz_switch_turns_both_roads_off(monkeypatch):
    asked = []

    def setting(key, default, user_id=None):
        asked.append(key)
        return key != "source_zarz_enabled"

    monkeypatch.setattr(base, "get_setting_bool", setting)
    assert not sources.get("amazon").enabled()
    assert asked == ["source_zarz_enabled"]


def test_picking_zarz_picks_its_amazon_road():
    assert sources.with_routes({"zarz", "youtube"}) == {"zarz", "amazon", "youtube"}
    assert sources.with_routes({"youtube"}) == {"youtube"}
    assert sources.with_routes(None) is None


def test_stored_allowlists_carry_the_route():
    assert acquisition.parse_allowed_sources("zarz") == {"zarz", "amazon"}
    assert acquisition.parse_allowed_sources("all") is None
    # An older row that named Amazon on its own still works.
    assert acquisition.parse_allowed_sources("amazon") == {"amazon"}


def test_preferring_zarz_prefers_an_amazon_result():
    def preferred(result, priority):
        return acquisition.automatic_candidate_sort_key(result, priority_source=priority)

    amazon = {"source": "amazon", "quality_tier": 5}
    assert preferred(amazon, "zarz") > preferred(amazon, "youtube")


def test_the_frontend_is_told_which_sources_are_routes():
    listed = {s["id"]: s for s in engine.get_available_sources()}
    assert listed["amazon"]["route_of"] == "zarz"
    assert listed["zarz"]["route_of"] == ""


def _entry(sid, healthy, reason=""):
    return {"id": sid, "label": sources.get(sid).label, "healthy": healthy, "reason": reason,
            "checked_at": 0, "retry_at": 0, "available": healthy, "enabled": True}


def test_one_health_light_for_both_roads():
    snap = servicecheck._fold_routes([_entry("zarz", False, "HTTP 428"), _entry("amazon", True)])
    assert [e["id"] for e in snap] == ["zarz"]
    assert snap[0]["healthy"] is True  # Amazon still delivers, so Zarz is up


def test_a_down_road_is_named_on_the_chip():
    snap = servicecheck._fold_routes([_entry("zarz", True), _entry("amazon", False, "rate limited")])
    assert snap[0]["healthy"] is True
    assert "rate limited" in snap[0]["reason"]
    assert sources.get("amazon").label in snap[0]["reason"]


def test_both_roads_down_is_down():
    snap = servicecheck._fold_routes([_entry("zarz", False, "HTTP 428"), _entry("amazon", False, "HTTP 503")])
    assert snap[0]["healthy"] is False
    assert "HTTP 428" in snap[0]["reason"] and "HTTP 503" in snap[0]["reason"]


def test_a_rate_limited_road_is_folded_into_the_chip_with_both_routes():
    zarz, amazon = _entry("zarz", True), _entry("amazon", True)
    zarz["rate_limited"], amazon["rate_limited"] = {"zarz": 1234.0}, {}
    snap = servicecheck._fold_routes([zarz, amazon])
    assert snap[0]["rate_limited"] == {"zarz": 1234.0}
    assert snap[0]["routes"] == ["zarz", "amazon"]


def _with_status(monkeypatch, status):
    zarz = sources.get("zarz")
    patched = dataclasses.replace(zarz, verification=dataclasses.replace(zarz.verification, status=status))
    monkeypatch.setitem(sources.SOURCES, "zarz", patched)


def test_the_registry_reads_a_rate_limit_from_the_session(monkeypatch):
    _with_status(monkeypatch, lambda: {"rate_limited_until": 99.0})
    assert sources.rate_limited_until("zarz") == 99.0
    assert sources.rate_limited_until("youtube") == 0.0  # no session, nothing to say


def test_an_unreadable_status_paints_nothing_amber(monkeypatch):
    _with_status(monkeypatch, lambda: 1 / 0)
    assert sources.rate_limited_until("zarz") == 0.0
