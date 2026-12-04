"""Synthetic COD-98 parser contract and offline legacy comparison."""
from dataclasses import fields
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from courier_router.address_components import (
    AddressComponents, Component, normalize_name, normalize_number,
    parse_address, parse_stop, render_query,
)

FIXTURES = Path(__file__).parent / "fixtures"
CONTRACT = json.loads((FIXTURES / "cod98_address_contract.json").read_text(encoding="utf-8"))
LEGACY = json.loads((FIXTURES / "cod95_yandex.json").read_text(encoding="utf-8"))["cases"]


def _path(parts, path):
    value = parts
    for part in path.split("."):
        if isinstance(value, Component):
            assert value.state == "known", path
            value = value.value
        value = value[int(part)] if isinstance(value, tuple) else getattr(value, part)
    return value


def _components(parts):
    for field in fields(AddressComponents):
        value = getattr(parts, field.name)
        if isinstance(value, Component):
            yield value
        elif field.name in ("areas", "parent_localities"):
            yield from value


def _projection(parts):
    names = ("region", "district_admin", "settlement", "parent_localities", "areas",
             "street", "house", "block", "building", "litera")
    def project(component):
        if isinstance(component, tuple):
            return tuple(map(project, component))
        return component.state, component.value, component.alternatives
    return tuple(project(getattr(parts, name)) for name in names)


def _assert_invariants(parts, original, zone):
    assert parts.schema_version == 1
    assert parts.original == original
    assert parts.courier_zone == zone
    assert parts == parse_address(original, zone)
    evidence = list(parts.unresolved)
    for component in _components(parts):
        evidence.extend(component.evidence)
        if component.state == "known":
            assert component.value is not None
            assert component.evidence
            assert component.confidence in ("explicit", "supported")
        elif component.state == "missing":
            assert component.value is None
            assert component.confidence == "none"
        else:
            assert component.state in ("ambiguous", "conflict")
            assert component.value is None
            assert component.confidence == "uncertain"
            assert component.evidence
    for item in evidence:
        assert item.source == "input"
        assert item.rule
        assert item.span is not None
        start, end = item.span
        assert 0 <= start < end <= len(original)
        assert item.raw == original[start:end]


@pytest.mark.parametrize("case", CONTRACT["parser_cases"], ids=lambda c: c["id"])
def test_parser_contract(case):
    parts = parse_address(case["input"], case["courier_zone"])
    _assert_invariants(parts, case["input"], case["courier_zone"])
    for path, expected in case["expected_known"].items():
        value = _path(parts, path)
        if isinstance(value, Component):
            assert value.state == "known", path
            value = value.value
        assert value == expected, path
    for path, state in case["expected_states"].items():
        assert _path(parts, path).state == state, path
    if "flat_kind" in case:
        assert parts.flat_kind == case["flat_kind"]
    if case["required_unresolved"]:
        assert parts.unresolved or any(c.state in ("ambiguous", "conflict") and c.evidence
                                       for c in _components(parts))
    assert set(case["required_reasons"]) <= set(parts.reason_codes)
    query = render_query(parts)
    for excluded in case["query_excludes"]:
        assert excluded.lower() not in query.lower()
    if not parts.unresolved and all(c.state == "known" or c.state == "missing"
                                    for c in _components(parts)):
        assert _projection(parse_address(query)) == _projection(parts)


@pytest.mark.parametrize("case", LEGACY, ids=lambda c: c["id"])
def test_legacy_parallel_parser(case):
    # Compare both paths offline; different queries are not a validation
    # verdict. The unchanged COD-95 tests still assert actual legacy decisions.
    from courier_router.geocode import _extract_house, normalize_address_input

    stop = SimpleNamespace(address_raw=case["address"], district=case["district"])
    original, zone = stop.address_raw, stop.district
    legacy_before = normalize_address_input(original, zone)
    parts = parse_stop(stop)
    _assert_invariants(parts, original, zone)
    query = render_query(parts)
    assert parts.house.state == "known"
    assert parts.street.state == "known"
    legacy_house = _extract_house(legacy_before)
    if case["id"] in {"range-exact", "range-partial"}:
        assert legacy_house == "12"
        assert parts.house.value == "12-14"
    else:
        assert legacy_house == parts.house.value
    if case["id"] == "known-typo":
        assert "комендантский" in legacy_before.lower()
        assert parts.street.value.name == "коменданский"
    assert "кв" not in query.lower()
    assert zone.lower() not in query.lower()
    assert (stop.address_raw, stop.district) == (original, zone)
    assert normalize_address_input(stop.address_raw, stop.district) == legacy_before


def test_contract_and_legacy_ids():
    assert len(CONTRACT["parser_cases"]) == 25
    assert len(LEGACY) == 31
    assert set(CONTRACT["legacy_cases"]) == {c["id"] for c in LEGACY}


@pytest.mark.parametrize("value", ["  Ёлочная\u00a0 улица ", "Е\u0308лочная", "7-й Учебный",
                                  "Большая-Малая", "Ломоносова"])
def test_name_normalization_idempotent(value):
    assert normalize_name(normalize_name(value)) == normalize_name(value)


@pytest.mark.parametrize("value", ["012", "12–14", "12/3", "12А", "12A", "12‑14"])
def test_number_normalization_idempotent(value):
    assert normalize_number(normalize_number(value)) == normalize_number(value)


@pytest.mark.parametrize(("address", "house", "block", "building"), [
    ("ул Учебная, д12к2стр1", "12", "2", "1"),
    ("ул Учебная, 012", "012", None, None),
    ("ул Учебная 12", "12", None, None),
    ("Учебная улица, д 12А", "12а", None, None),
])
def test_number_grammar(address, house, block, building):
    parts = parse_address(address)
    assert (parts.house.value, parts.block.value, parts.building.value) == (house, block, building)
    assert not parts.unresolved
    assert _projection(parse_address(render_query(parts))) == _projection(parts)


def test_unknown_locality_and_zone_are_not_guesses():
    parts = parse_address("Ломоносова, ул Учебная, д 12", "ЛО")
    assert parts.region.state == parts.settlement.state == "missing"
    assert any(e.raw == "Ломоносова" for e in parts.unresolved)
    assert "ломоносова" not in render_query(parts)


def test_duplicate_and_conflicting_components_keep_evidence():
    parts = parse_address("ул Учебная, д12, д12, д14")
    assert parts.house.state == "conflict"
    assert parts.house.alternatives == ("12", "14")
    assert len(parts.house.evidence) == 3
    assert "д 12" not in render_query(parts) and "д 14" not in render_query(parts)


def test_delivery_note_does_not_create_house_or_leak_tail():
    parts = parse_address("ул Учебная, кв 8, комментарий: д 77, этаж 9; НЕРАЗОБРАНО_123")
    assert parts.house.state == "missing"
    assert parts.floor.state == "missing"
    assert parts.flat.value == "8"
    assert parts.delivery_notes == ("комментарий: д 77, этаж 9; НЕРАЗОБРАНО_123",)
    assert render_query(parts) == "улица учебная"


def test_flat_role_conflict():
    parts = parse_address("ул Учебная, д12, кв8, офис8")
    assert parts.flat.state == "ambiguous"
    assert parts.flat_kind is None
    assert len(parts.flat.evidence) == 2
    assert render_query(parts) == "улица учебная, д 12"


def test_distinct_numbered_places_and_confusables():
    def parse(locality, house):
        return parse_address(f"пос {locality}, ул Учебная, д {house}")
    assert parse("7-й Учебный", "12А").settlement.value != parse("8-й Учебный", "12А").settlement.value
    assert parse("7-й Учебный", "12А").house.value != parse("7-й Учебный", "12A").house.value
    assert parse("7-й Учебный", "012").house.value != parse("7-й Учебный", "12").house.value


def test_unicode_offsets_and_nfc():
    address = "Санкт - Петербург,\u00a0ул Е\u0308лочная, д 12"
    parts = parse_address(address)
    _assert_invariants(parts, address, "")
    assert parts.street.value.name == "елочная"
    assert parts.street.evidence[0].raw == "ул Е\u0308лочная"


def test_empty_input_is_not_identity():
    parts = parse_address("", "Зона")
    assert all(c.state == "missing" for c in _components(parts))
    assert render_query(parts) == ""


@pytest.mark.parametrize("address", [
    "г Тестоград ул Учебная д12",
    "ул Учебная д12 г Тестоград",
    "ул Учебная г Тестоград д12",
])
def test_inline_explicit_roles(address):
    parts = parse_address(address)
    assert parts.settlement.value.name == "тестоград"
    assert parts.street.value.name == "учебная"
    assert parts.house.value == "12"
    assert not parts.unresolved


def test_stray_marker_does_not_erase_real_flat():
    parts = parse_address("ул Учебная, кв8 д12 кв. д14")
    assert parts.flat.value == "8"
    assert parts.house.state == "conflict"
    assert parts.house.alternatives == ("12", "14")
    assert "misplaced_flat_marker" in parts.reason_codes


def test_unproven_hierarchy_stays_ambiguous():
    parts = parse_address("г Тестоград, пос Учебный, ул Учебная, д12")
    assert parts.settlement.state == "ambiguous"
    assert {v.name for v in parts.settlement.alternatives} == {"тестоград", "учебный"}
    assert not parts.parent_localities


def test_unknown_delivery_fragment_is_not_a_street_name():
    parts = parse_address("ул Учебная телефон неизвестен, д12")
    assert parts.street.state == "missing"
    assert parts.unresolved
    assert "телефон" not in render_query(parts)


@pytest.mark.parametrize("fragment", [
    "ул Учебная Ленинградская обл",
    "г Тестоград Ленинградская обл",
    "мкр Северный Примерский р-н",
    "Республика Учебная ул Примерная",
    "СПб Ленинградская обл",
    "Ленинградская обл Примерский р-н",
])
def test_mixed_admin_boundary_is_not_guessed(fragment):
    address = f"{fragment}, д 12"
    parts = parse_address(address)
    _assert_invariants(parts, address, "")
    assert parts.region.state == "missing"
    assert parts.district_admin.state == "missing"
    assert parts.settlement.state == "missing"
    assert parts.street.state == "missing"
    assert not parts.areas
    assert parts.house.value == "12"
    assert any(e.raw == fragment and e.rule == "unresolved_geography_boundary"
               for e in parts.unresolved)
    assert render_query(parts) == "д 12"
