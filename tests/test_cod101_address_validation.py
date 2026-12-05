"""COD-101: V2 verdict contract, independent of live routing and the V1 XFAILs."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path

import pytest

from courier_router.address_components import Component, Evidence, NamedPlace, parse_address
from courier_router.address_validation import (
    ProviderCard, STRUCTURED_RESOLVER_VERSION, compare_address, parse_candidate,
)
from courier_router.diagnostics import REASON_CODES, safe_fields
from courier_router.errors import GeocodingError
from courier_router.gar_enrichment import GarAncestor, GarSnapshot, GarStreet, enrich_address
from courier_router.geocode import RESOLVER_VERSION, validate_yandex_candidate
from courier_router.yandex_maps import YResult


CORPUS = json.loads((Path(__file__).parent / "fixtures/cod95_yandex.json").read_text(encoding="utf-8"))
CASES = CORPUS["cases"]


def card(title, subtitle="Санкт-Петербург", is_house=True):
    return YResult(60.0, 30.0, title, subtitle, "https://example.invalid/synthetic-card", is_house)


def relation(result, field):
    return next(c.relation for c in result.components if c.field == field)


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_v2_address_contract(case, record_property):
    value = YResult(url="https://example.invalid/synthetic-card", **case["card"])
    result = validate_yandex_candidate(case["address"], value, courier_zone=case["district"])
    expected = case["expected"]["status"]
    assert result.legacy_status == expected
    assert result.resolver_version == STRUCTURED_RESOLVER_VERSION == 8
    assert result.parser_version == 2
    assert result.status == ("rejected" if expected == "strong_mismatch" else expected)
    assert result.reason_codes and set(result.reason_codes) <= REASON_CODES
    if result.status == "verified":
        assert not result.ambiguous
        assert all(c.relation in ("match", "not_applicable") for c in result.components)
    if result.status == "rejected":
        assert any(c.relation == "conflict" for c in result.components)
    record_property("case_id", case["id"])
    record_property("expected_status", expected)
    record_property("v2_status", result.status)
    record_property("legacy_bridge", result.legacy_status)
    # out-of-area is a text-only verified verdict; COD-103 owns coordinate policy.
    record_property("expected_route_outcome_not_executed", case["expected"]["outcome"])


SPB = "Санкт-Петербург, ул Учебная, д "
LO = "Ленинградская обл, г Тестоград, ул Учебная, д "
CASES_EXTRA = [
    ("missing-region", LO + "12", "Учебная улица, 12", "г Тестоград", "review", "region", "missing_candidate"),
    ("missing-city", LO + "12", "Учебная улица, 12", "Ленинградская область", "review", "settlement", "missing_candidate"),
    ("missing-request-city", "Ленинградская обл, ул Учебная, д 12", "Учебная улица, 12",
     "Тестоград, Ленинградская область", "review", "settlement", "missing_request"),
    ("missing-subtitle", SPB + "12", "Учебная улица, 12", "", "review", "region", "missing_candidate"),
    ("missing-request-region", "г Тестоград, ул Учебная, д 12", "Учебная улица, 12",
     "Тестоград, Ленинградская область", "review", "region", "missing_request"),
    ("zone-not-geography", "ул Учебная, д 12", "Учебная улица, 12", "Санкт-Петербург",
     "review", "region", "missing_request"),
    ("partial-fraction", SPB + "12", "Учебная улица, 12/3", "Санкт-Петербург", "rejected", "house", "conflict"),
    ("partial-letter", SPB + "12а", "Учебная улица, 12", "Санкт-Петербург", "rejected", "house", "conflict"),
    ("letter-conflict", SPB + "12а", "Учебная улица, 12б", "Санкт-Петербург", "rejected", "house", "conflict"),
    ("extra-block", SPB + "12", "Учебная улица, 12к2", "Санкт-Петербург", "review", "block", "missing_request"),
    ("extra-litera", SPB + "12", "Учебная улица, 12 литера А", "Санкт-Петербург",
     "review", "litera", "missing_request"),
    ("block-vs-building", SPB + "12 к 2", "Учебная улица, 12 стр 2", "Санкт-Петербург",
     "review", "block", "missing_candidate"),
    ("street-subset", "Санкт-Петербург, ул Длинная Учебная, д 12", "Учебная улица, 12",
     "Санкт-Петербург", "rejected", "street", "conflict"),
    ("street-type", SPB + "12", "Учебный проспект, 12", "Санкт-Петербург", "rejected", "street", "conflict"),
    ("protected-name", "Санкт-Петербург, ул Малая Морская, д 12", "Большая Морская улица, 12",
     "Санкт-Петербург", "rejected", "street", "conflict"),
    ("locality-type", LO + "12", "Учебная улица, 12", "деревня Тестоград, Ленинградская область",
     "rejected", "settlement", "conflict"),
    ("numbered-locality", "Ленинградская обл, пос 7-й Учебный, ул Учебная, д 12",
     "Учебная улица, 12", "пос 8-й Учебный, Ленинградская область", "rejected", "settlement", "conflict"),
    ("untyped-village", "Ленинградская обл, дер Тестовая, ул Учебная, д 12", "Учебная улица, 12",
     "Тестовая, Ленинградская область", "review", "settlement", "ambiguous"),
    ("area-role", "Ленинградская обл, г Тестоград, мкр Северный, ул Учебная, д 12", "Учебная улица, 12",
     "тер Северный, Тестоград, Ленинградская область", "review", "microdistrict", "missing_candidate"),
    ("candidate-region-conflict", SPB + "12", "Санкт-Петербург, Учебная улица, 12",
     "Ленинградская область", "rejected", "region", "conflict"),
    ("candidate-house-conflict", SPB + "12", "Учебная улица, 12",
     "Санкт-Петербург, д 14", "rejected", "house", "conflict"),
    ("candidate-area-conflict", "Санкт-Петербург, мкр Северный, ул Учебная, д 12",
     "мкр Северный, Учебная улица, 12", "мкр Южный, Санкт-Петербург",
     "rejected", "areas", "conflict"),
    ("request-conflict", "Ленинградская обл, Московская область, г Тестоград, ул Учебная, д 12",
     "Учебная улица, 12", "Тестоград, Ленинградская область", "rejected", "region", "conflict"),
    ("ambiguous-area", "Санкт-Петербург, мкр Северный, мкр Южный, ул Учебная, д 12",
     "Учебная улица, 12", "мкр Северный, Санкт-Петербург", "review", "microdistrict", "ambiguous"),
    ("federal-inner-city", "Санкт-Петербург, г Пушкин, ул Учебная, д 12", "г Пушкин, Учебная улица, 12",
     "Санкт-Петербург", "verified", "settlement", "match"),
    ("line-alias", "Санкт-Петербург, 15-я линия В.О., д 12",
     "15-я линия Васильевского острова, 12", "Санкт-Петербург", "verified", "street", "match"),
    ("line-number", "Санкт-Петербург, 15-я линия В.О., д 12",
     "16-я линия Васильевского острова, 12", "Санкт-Петербург", "rejected", "street", "conflict"),
]


@pytest.mark.parametrize(("case_id", "address", "title", "subtitle", "expected", "field", "expected_relation"),
                         CASES_EXTRA, ids=[c[0] for c in CASES_EXTRA])
def test_extra_negative_and_positive_cases(case_id, address, title, subtitle, expected, field,
                                           expected_relation, record_property):
    result = validate_yandex_candidate(address, card(title, subtitle), courier_zone="Санкт-Петербург")
    assert result.status == expected
    assert relation(result, field) == expected_relation
    assert set(result.reason_codes) <= REASON_CODES
    record_property("case_id", case_id)
    record_property("v2_status", result.status)
    record_property("field", field)
    record_property("relation", expected_relation)


@pytest.mark.parametrize("title", ["Учебная улица, 12к2", "Учебная улица 12к2",
                                  "Учебная улица, 12 к 2", "Учебная улица, д 12 к 2"])
def test_provider_house_slot_and_evidence_offsets(title):
    original = ProviderCard(title, "Тестоград, Ленинградская область", True)
    parsed = parse_candidate(original)
    assert parsed.components.house.value == "12"
    assert parsed.components.block.value == "2"
    assert parsed.card == original
    assert parsed.title_parts.original == original.title
    assert parsed.subtitle_parts.original == original.subtitle
    for component in (parsed.components.street, parsed.components.house, parsed.components.block,
                      parsed.components.settlement, parsed.components.region):
        assert component.state == "known"
        for e in component.evidence:
            assert e.source == "provider"
            assert e.ref in ("title", "subtitle")
            raw = getattr(original, e.ref)
            assert raw[slice(*e.span)] == e.raw


@pytest.mark.parametrize("code", ["timeout", "blocked", "unavailable", "extraction", "unexpected_private_text"])
def test_technical_error_distinct_from_empty_lookup(code):
    result = validate_yandex_candidate(SPB + "12", GeocodingError(code, "PRIVATE synthetic detail"))
    assert result.status == "technical_error"
    assert not result.components
    assert "technical_error" in result.reason_codes
    assert "PRIVATE" not in repr(result)
    assert set(result.reason_codes) <= REASON_CODES


def test_empty_result_not_found_not_ambiguous():
    for value in (None, GeocodingError("not_found", "synthetic")):
        result = validate_yandex_candidate(SPB + "12", value)
        assert result.status == "not_found"
        assert not result.ambiguous and not result.components
    ambiguous = validate_yandex_candidate(SPB + "12", card("Учебная улица, 12", "неизвестный фрагмент"))
    assert ambiguous.status == "review"
    assert ambiguous.ambiguous


def test_coarse_and_unknown_never_verified_even_with_matching_text():
    coarse = validate_yandex_candidate(SPB + "12", card("Учебная улица, 12", is_house=False))
    assert coarse.status == "review"
    assert "candidate_not_house" in coarse.reason_codes
    unresolved = validate_yandex_candidate(SPB + "12, неизвестное", card("Учебная улица, 12"))
    assert unresolved.status == "review" and unresolved.ambiguous
    long_card = validate_yandex_candidate(SPB + "12", card("Учебная улица, 12," + "а" * 1100))
    assert long_card.status == "review" and long_card.ambiguous


def test_coordinates_are_not_address_evidence():
    good = card("Учебная улица, 12")
    for lat, lon in ((55.0, 37.0), (float("nan"), 30.0), (60.0, float("inf"))):
        observed = validate_yandex_candidate(SPB + "12", replace(good, lat=lat, lon=lon))
        assert observed == validate_yandex_candidate(SPB + "12", good)
    # Coordinate safety and permission to route are separate COD-103 decisions.
    assert validate_yandex_candidate(SPB + "12", good).status == "verified"


def test_unique_gar_correction_uses_original_and_keeps_private_evidence():
    request = parse_address("Санкт-Петербург, ул Горохвая, д 12, кв 8")
    snapshot = GarSnapshot("20261020", 1, (
        GarStreet(100, "Гороховая", "улица", "78", (GarAncestor(10, 1, "г", "Санкт-Петербург"),)),
    ))
    enrichment = enrich_address(request, snapshot)
    assert enrichment.status == "corrected"
    candidate = parse_candidate(ProviderCard("Гороховая улица, 12", "Санкт-Петербург", True))
    result = compare_address(request, candidate, enrichment)
    assert result.status == "verified"
    assert "v2_supported_street_correction" in result.reason_codes
    assert request.street.value == NamedPlace("улица", "горохвая")
    street = next(c for c in result.components if c.field == "street")
    assert any(e.source == "gar" for e in street.request_evidence)
    assert compare_address(request, candidate).status == "rejected"
    other_request = replace(request, original="other synthetic request")
    assert compare_address(other_request, candidate, enrichment).status == "rejected"


def test_uncertain_gar_scope_and_uncertain_component_do_not_verify():
    parts = parse_address(SPB + "12")
    candidate = parse_candidate(ProviderCard("Учебная улица, 12", "Санкт-Петербург", True))
    snapshot = GarSnapshot("20261020", 1, ())
    enriched = replace(enrich_address(parts, snapshot), status="ambiguous_context")
    assert compare_address(parts, candidate, enriched).status == "review"
    uncertain = replace(parts, house=replace(parts.house, confidence="uncertain"))
    result = compare_address(uncertain, candidate)
    assert result.status == "review" and relation(result, "house") == "ambiguous"


def test_known_typo_not_global_fuzzy_alias():
    result = validate_yandex_candidate("Ленинградская обл, г Тестоград, пр Коменданский, д 12",
                                      card("Комендантский проспект, 12", "Тестоград, Ленинградская область"))
    assert result.status == "rejected"
    assert "v2_supported_street_correction" not in result.reason_codes


def test_diagnostics_schema_and_allowlist_keep_evidence_private():
    schema = json.loads((Path(__file__).parents[1] / "docs/geocoding-diagnostics.schema.json")
                        .read_text(encoding="utf-8"))
    enums = schema["properties"]["stops"]["items"]["properties"]
    assert set(enums["reason_codes"]["items"]["enum"]) == REASON_CODES
    assert {"verified", "review", "rejected", "not_found", "technical_error"} <= set(enums["resolver_status"]["enum"])
    result = validate_yandex_candidate(SPB + "12, кв 9876", card("Другая улица, 12"))
    payload = safe_fields({"resolver_version": result.resolver_version, "resolver_status": result.status,
                           "reason_codes": [*result.reason_codes, "SECRET_TEST_TEXT"],
                           "candidate_text": "SECRET_TEST_TEXT", "evidence": result.components})
    assert payload["resolver_version"] == 8
    assert payload["resolver_status"] == "rejected"
    assert payload["reason_codes"] == list(result.reason_codes)
    assert payload["redacted"] == "[REDACTED]"
    assert "SECRET_TEST_TEXT" not in repr(payload)
    assert "9876" not in repr(payload)


def test_legacy_cache_version_remains_separate():
    assert RESOLVER_VERSION == 7
    assert STRUCTURED_RESOLVER_VERSION == 8

def test_malformed_provider_card_and_transport_error():
    malformed = replace(card("Учебная улица, 12"), subtitle=None)
    result = validate_yandex_candidate(SPB + "12", malformed)
    assert result.status == "technical_error" and result.reason_codes == ("technical_error", "extraction")
    timeout = validate_yandex_candidate(SPB + "12", TimeoutError("PRIVATE synthetic detail"))
    assert timeout.status == "technical_error" and timeout.reason_codes == ("technical_error", "timeout")
    assert "PRIVATE" not in repr(timeout)


def test_line_alias_parser_preserves_original_and_offsets():
    raw = "Санкт-Петербург, 15-я линия В.О., д 12"
    parts = parse_address(raw)
    assert parts.original == raw
    assert parts.street.value == NamedPlace("линия", "15-я в.о.")
    e = parts.street.evidence[0]
    assert raw[slice(*e.span)] == e.raw == "15-я линия В.О."
    assert not parts.unresolved


def test_v2_contract_summary(record_property):
    counts = {"verified": 0, "review": 0, "rejected": 0}
    repairs = {}
    for case in CASES:
        value = YResult(url="https://example.invalid/synthetic-card", **case["card"])
        result = validate_yandex_candidate(case["address"], value, courier_zone=case["district"])
        counts[result.status] += 1
        assert result.legacy_status == case["expected"]["status"]
        if "known_v1" in case:
            repairs[case["id"]] = {"v1_baseline": case["known_v1"]["status"],
                                   "v2": result.status}
    assert counts == {"verified": 11, "review": 6, "rejected": 14}
    assert repairs == {
        "micro-omitted": {"v1_baseline": "strong_mismatch", "v2": "review"},
        "territory-conflict": {"v1_baseline": "review", "v2": "rejected"},
        "numbered-settlement-conflict": {"v1_baseline": "verified", "v2": "rejected"},
        "wrong-region": {"v1_baseline": "review", "v2": "rejected"},
    }
    record_property("v2_contract_status_counts", json.dumps(counts, sort_keys=True))
    record_property("v2_known_gap_repairs", json.dumps(repairs, sort_keys=True))


def test_unsupported_schema_is_technical_error():
    request = replace(parse_address(SPB + "12"), schema_version=99)
    candidate = parse_candidate(ProviderCard("Учебная улица, 12", "Санкт-Петербург", True))
    assert compare_address(request, candidate).status == "technical_error"
