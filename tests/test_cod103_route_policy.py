"""COD-103 offline route admission and regression guards; synthetic inputs only."""
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from courier_router import cli
from courier_router.address_components import parse_address
from courier_router.address_validation import ProviderCard, compare_address, parse_candidate
from courier_router.candidate_search import Candidate, SearchBatch, SelectionResult, Snippet, select_candidate
from courier_router.domain import GeoPoint
from courier_router.errors import GeocodingError
from courier_router.route_policy import (
    Confirmation, DecisionContext, RoutePolicy, decide_route, legacy_decision, manual_decision,
)

ADDRESS = "Санкт-Петербург, ул Учебная, д 12"
POLICY = RoutePolicy()


def card(title="Учебная улица, 12", subtitle="Санкт-Петербург", lat=60.0, lon=30.0, key="a"):
    return ProviderCard(title, subtitle, True, lat, lon, "https://example.invalid/" + key, "house")


class Backend:
    def __init__(self, cards, complete=True):
        self.cards = cards
        self.complete = complete

    def search(self, query):
        return SearchBatch(tuple(Snippet(c.title, c.subtitle, c.provider_ref, c.is_house)
                                 for c in self.cards), complete=self.complete)

    def open_candidate(self, snippet):
        return next(c for c in self.cards if c.provider_ref == snippet.token)


def context(cards, address=ADDRESS, complete=True):
    request = parse_address(address)
    return DecisionContext(2, request, select_candidate(request, Backend(cards, complete)))


@pytest.mark.parametrize("lat,lon,reason", [
    (None, 30, "invalid_coordinates"), (60, None, "invalid_coordinates"),
    (float("nan"), 30, "invalid_coordinates"), (60, float("inf"), "invalid_coordinates"),
    (True, 30, "invalid_coordinates"), ("60", 30, "invalid_coordinates"),
    (91, 30, "invalid_coordinates"), (60, -181, "invalid_coordinates"),
    (10**1000, 30, "invalid_coordinates"),
    (55.75, 37.62, "outside_expected_area"), (58.19, 30, "outside_expected_area"),
    (60, 36.51, "outside_expected_area"),
])
def test_same_coordinate_gate(lat, lon, reason):
    assert manual_decision(POLICY, lat, lon).reason_codes == (reason,)
    geo = GeoPoint(lat, lon, "alias", ADDRESS, "verified", 1)
    assert legacy_decision(POLICY, geo, explicit_manual=True).reason_codes == (reason,)
    ctx = context([card(lat=lat, lon=lon)])
    assert not decide_route(ctx).allowed


@pytest.mark.parametrize("lat,lon", [(58.2, 26.5), (61.7, 36.5), (60, 30)])
def test_inclusive_bounds(lat, lon):
    assert manual_decision(POLICY, lat, lon).mode == "manual"


def test_invalid_config_and_custom_bounds():
    with pytest.raises(ValueError):
        RoutePolicy(min_lat=62)
    with pytest.raises(ValueError):
        RoutePolicy(min_lon=float("nan"))
    config = SimpleNamespace(region_min_lat=59.9, region_max_lat=60.1)
    assert RoutePolicy.from_config(config).coordinate_reason(59.8, 30) == "outside_expected_area"


def test_verified_requires_coordinate_permission():
    ctx = context([card()])
    assert ctx.selection.status == "verified"
    assert decide_route(ctx).mode == "automatic"
    bad = context([card(lat=55.75)])
    assert bad.selection.status == "verified"
    assert not decide_route(bad).allowed


@pytest.mark.parametrize("title,subtitle", [
    ("Учебная улица, 13", "Санкт-Петербург"),
    ("Учебная улица, 12", "Ленинградская обл, г Тестоград"),
    ("Другая улица, 12", "Санкт-Петербург"),
])
def test_conflicting_card_never_selectable(title, subtitle):
    ctx = context([card(title, subtitle)])
    assert not decide_route(ctx).allowed
    for action in ("confirm_details", "select_candidate"):
        assert not decide_route(ctx, Confirmation(action, ctx, 0)).allowed


def test_explicit_alternative_and_stale_binding():
    ctx = context([card(), card(lat=60.01, key="b")])
    assert ctx.selection.status == "review"
    assert not decide_route(ctx).allowed
    confirm = Confirmation("select_candidate", ctx, 1)
    assert decide_route(ctx, confirm).mode == "candidate_selected"
    assert decide_route(replace(ctx, source_row=3), confirm).status == "rejected"
    assert decide_route(replace(ctx, request=parse_address(ADDRESS + ", кв 8")), confirm).status == "rejected"
    assert decide_route(replace(ctx, policy=RoutePolicy(min_lat=59)), confirm).status == "rejected"
    assert decide_route(replace(ctx, policy_version=0), confirm).status == "rejected"
    assert not decide_route(ctx, replace(confirm, candidate_index=-1)).allowed
    assert not decide_route(ctx, replace(confirm, action="confirm_details")).allowed


def test_confirm_missing_additional_detail_only():
    ctx = context([card()], "Санкт-Петербург, мкр Северный, ул Учебная, д 12")
    assert ctx.selection.status == "review"
    assert not decide_route(ctx).allowed
    assert decide_route(ctx, Confirmation("confirm_details", ctx, 0)).mode == "details_confirmed"
    assert not decide_route(ctx, Confirmation("select_candidate", ctx, 0)).allowed


@pytest.mark.parametrize("address", [ADDRESS + " к 2", ADDRESS + " стр 1", ADDRESS + " литера А"])
def test_missing_building_part_cannot_be_confirmed(address):
    ctx = context([card()], address)
    assert not decide_route(ctx).allowed
    assert not decide_route(ctx, Confirmation("confirm_details", ctx, 0)).allowed


def test_incomplete_search_cannot_be_confirmed():
    ctx = context([card()], complete=False)
    assert ctx.selection.incomplete
    assert not decide_route(ctx).allowed
    assert not decide_route(ctx, Confirmation("select_candidate", ctx, 0)).allowed


@pytest.mark.parametrize("reason", ["city_mismatch", "region_mismatch", "house_mismatch", "block_mismatch"])
def test_legacy_conflict_independent_of_confidence(reason):
    geo = GeoPoint(60, 30, "dadata_suggest", ADDRESS, "house", 0.99,
                   raw={"_resolver": {"status": "resolved", "reasons": [reason]}})
    assert legacy_decision(POLICY, geo).status == "rejected"


@pytest.mark.parametrize("status,precision,confidence", [
    ("review", "house", 0.99), ("verified", "street", 0.99),
    ("verified", "house", 0.65),
])
def test_legacy_review_is_not_route_admission(status, precision, confidence):
    geo = GeoPoint(60, 30, "stub", ADDRESS, precision, confidence,
                   raw={"_resolver": {"status": status}})
    assert legacy_decision(POLICY, geo).status == "review"
    with pytest.raises(GeocodingError, match="Строка 2"):
        cli._require_route_geo(SimpleNamespace(), geo, row=2)


@pytest.mark.parametrize("lat,lon", [("nan", "30"), ("60", ""), ("55.75", "37.62")])
def test_configured_depot_invalid(lat, lon):
    c = SimpleNamespace(depot_lat=lat, depot_lon=lon, depot_address=ADDRESS)
    with pytest.raises(GeocodingError):
        cli.depot(c, object())


def test_unconfirmed_provider_depot():
    c = SimpleNamespace(depot_lat="", depot_lon="", depot_address=ADDRESS)
    geo = GeoPoint(60, 30, "stub", ADDRESS, "street", 0.99)
    with pytest.raises(GeocodingError):
        cli.depot(c, SimpleNamespace(geocode=lambda *a: geo))


@pytest.mark.parametrize("confidence", [float("nan"), float("inf"), None, -1, 2, True])
def test_invalid_confidence_blocks_before_cache(confidence):
    geo = GeoPoint(60, 30, "stub", ADDRESS, "house", confidence)
    assert legacy_decision(POLICY, geo).reason_codes == ("policy_invalid_confidence",)


@pytest.mark.parametrize("override", [False, True])
@pytest.mark.parametrize("kind", ["cache_conflict", "cache_outside", "alias_outside"])
def test_warm_cache_and_alias_revalidated(tmp_path, override, kind):
    from courier_router.storage import Storage

    db = Storage(str(tmp_path / "test.sqlite"))
    try:
        if kind == "alias_outside":
            db.put_alias(ADDRESS, "", 55.75, 37.62)
        else:
            geo = GeoPoint(55.75 if kind == "cache_outside" else 60, 30, "dadata_suggest",
                           ADDRESS, "house", 0.99,
                           raw={"_resolver": {"version": cli.RESOLVER_VERSION,
                                             "status": "resolved",
                                             "reasons": ["house_mismatch"] if kind == "cache_conflict" else []}})
            db.put_geocode(ADDRESS, "", geo)
        cfg = SimpleNamespace(geocoder="dadata", llm_provider="none")
        stop = SimpleNamespace(address_raw=ADDRESS, district="", source_row=2, order_no=2,
                               warnings=[], geo=None, coord_status="ok")
        class NoProvider:
            def geocode(self, *args):
                pytest.fail("warm result must be checked without provider")
        rows = {}
        with pytest.raises(RuntimeError):
            cli.geocode_stops(cfg, [stop], db, allow_low_confidence=override,
                              geocoder=NoProvider(), diagnostic_rows=rows)
        assert rows[2]["outcome"] == "rejected"
        assert "override_allowed" not in rows[2]["reason_codes"]
    finally:
        db.con.close()


@pytest.mark.parametrize("override", [False, True])
def test_legacy_review_cache_remains_review(tmp_path, override):
    from courier_router.storage import Storage

    db = Storage(str(tmp_path / "test.sqlite"))
    try:
        geo = GeoPoint(60, 30, "dadata_suggest", ADDRESS, "house", 0.99,
                       raw={"_resolver": {"version": cli.RESOLVER_VERSION, "status": "review"}})
        db.put_geocode(ADDRESS, "", geo)
        cfg = SimpleNamespace(geocoder="dadata", llm_provider="none")
        stop = SimpleNamespace(address_raw=ADDRESS, district="", source_row=2, order_no=2,
                               warnings=[], geo=None, coord_status="ok")
        report, = cli.geocode_stops(cfg, [stop], db, allow_low_confidence=override, geocoder=object())
        assert report["source"] == "cache" and report["requires_review"]
        with pytest.raises(GeocodingError, match="Строка 2"):
            cli._require_route_geo(cfg, stop.geo, requires_review=True, row=2)
    finally:
        db.con.close()


def test_malformed_current_cache_metadata_is_not_verified():
    geo = GeoPoint(60, 30, "dadata_suggest", ADDRESS, "house", 0.99,
                   raw={"_resolver": {"version": cli.RESOLVER_VERSION}})
    assert legacy_decision(POLICY, geo).status == "review"


CORPUS = json.loads((Path(__file__).parent / "fixtures/cod95_yandex.json").read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", CORPUS, ids=[c["id"] for c in CORPUS])
def test_v2_route_permission_matrix(case, record_property):
    # Isolate coordinate admission from the browser and search-coverage contract.
    # This is an already-opened synthetic card, not live provider proof.
    request = parse_address(case["address"], case["district"])
    value = ProviderCard(**case["card"], provider_ref="https://example.invalid/synthetic-card")
    verdict = compare_address(request, parse_candidate(value))
    candidate = Candidate(value, verdict, "primary", None)
    selected = candidate if verdict.status == "verified" else None
    selection = SelectionResult(verdict.status, verdict.reason_codes, (candidate,), selected)
    ctx = DecisionContext(2, request, selection)
    decision = decide_route(ctx)
    expected = case["expected"]["outcome"]
    actual = ("accepted" if decision.allowed else "review" if decision.status == "review" else
              "blocked_outside" if "outside_expected_area" in decision.reason_codes else "blocked_mismatch")
    assert actual == expected
    assert decision.allowed == (expected == "accepted")
    if expected in ("blocked_mismatch", "blocked_outside"):
        for action in ("confirm_details", "select_candidate"):
            assert not decide_route(ctx, Confirmation(action, ctx, 0)).allowed
    record_property("case_id", case["id"])
    record_property("expected_route_outcome", expected)
    record_property("route_outcome", actual)
    record_property("text_status", verdict.status)
    record_property("decision_mode", decision.mode or "none")
    record_property("policy_reason_codes", ",".join(decision.reason_codes))
