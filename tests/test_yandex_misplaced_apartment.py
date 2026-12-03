"""Regression coverage for a misplaced apartment marker (synthetic fixtures)."""
from types import SimpleNamespace

import pytest

from courier_router import cli, yandex_maps as ym
from courier_router.address_dictionary import NORMALIZER_VERSION
from courier_router.domain import GeoPoint
from courier_router.geocode import (
    RESOLVER_VERSION,
    YandexMapsGeocoder,
    apartment_of,
    normalize_address_input,
    strip_apartment,
)


ADDRESS = (
    "г Тестоград, поселок Тестопосёлок, тер Тестовый, "
    "ул Примерная, кв. д 21 к 4 кв88"
)
QUERY = (
    "Тестоград, поселок Тестопосёлок, тер Тестовый, "
    "ул Примерная, д 21 к 4"
)
SUBTITLE = "территория Тестовый, посёлок Тестопосёлок, Тестоград"
# Synthetic coordinates inside the application's permitted region.
LAT, LON = 60.0, 30.0


@pytest.mark.parametrize("suffix,expected", [
    ("кв. д 21 к 4 кв88", "ул Примерная, д 21 к 4"),
    ("КВ дом 21 к 4, кв. 88", "ул Примерная, дом 21 к 4"),
    ("кв.д.21 к 4 кв88", "ул Примерная, д.21 к 4"),
    # The existing cleanup leaves a space before a comma; normalization removes it.
    ("кв 88, д 21 к 4", "ул Примерная , д 21 к 4"),
    ("д 21 к 4, кв. 88", "ул Примерная, д 21 к 4"),
    ("кв. д 21/3 стр 4 литера А кв88", "ул Примерная, д 21/3 стр 4 литера А"),
    ("кв. д 21-23 к 4 кв88", "ул Примерная, д 21-23 к 4"),
    ("кв. д 21а кв88", "ул Примерная, д 21а"),
])
def test_apartment_cleanup_keeps_house_suffixes_and_real_flat(suffix, expected):
    address = "ул Примерная, " + suffix
    assert strip_apartment(address) == expected
    assert apartment_of(address) == "88"



def test_normalization_removes_flat_before_house_and_cleans_comma():
    assert normalize_address_input("ул Примерная, кв 88, д 21 к 4") == (
        "ул Примерная, д 21 к 4"
    )


@pytest.mark.parametrize("address", [
    "ул Образцовая, д 21 к 4",
    "ул Примерная, кв. дежурного",
    "ул Примерная, кв. домофона",
])
def test_only_a_stray_marker_before_an_explicit_numeric_house_is_removed(address):
    assert strip_apartment(address) == address


@pytest.mark.parametrize("title,subtitle,status", [
    ("Примерная улица, 21к4", SUBTITLE, "verified"),
    ("Примерная улица, 21к5", SUBTITLE, "strong_mismatch"),
    ("Примерная улица, 23к4", SUBTITLE, "strong_mismatch"),
    ("Примерная улица, 21к4", SUBTITLE.replace("Тестоград", "Другоград"), "strong_mismatch"),
    ("Другая улица, 21к4", SUBTITLE, "strong_mismatch"),
])
def test_clean_query_preserves_delivery_address_and_rejects_conflicting_cards(
    monkeypatch, title, subtitle, status
):
    def lookup(jobs):
        assert jobs == [(QUERY, QUERY, None)]
        return {QUERY: ym.YResult(LAT, LON, title, subtitle, "example", True)}

    monkeypatch.setattr(ym, "lookup_batch", lookup)
    result = YandexMapsGeocoder().geocode(ADDRESS, "Тестовый район")
    assert result.raw["_resolver"]["status"] == status
    assert result.raw["_resolver"]["version"] == RESOLVER_VERSION
    assert result.normalized_address == ADDRESS


def test_legacy_final_cache_does_not_reuse_malformed_query(monkeypatch, tmp_path):
    config = SimpleNamespace(geocoder="yandex", llm_provider="none")
    stop = SimpleNamespace(source_row=10, order_no=1, address_raw=ADDRESS,
                           district="Тестовый район", warnings=[], geo=None)
    store = cli.Storage(str(tmp_path / "cache.db"))
    try:
        # Keep every other version current so only the resolver version causes refresh.
        store.put_geocode(ADDRESS, stop.district, GeoPoint(
            LAT, LON, "yandex_maps", ADDRESS, "house", 0.65,
            raw={"_resolver": {"primary": True, "version": 6,
                               "normalizer_version": NORMALIZER_VERSION,
                               "dictionary_version": None,
                               "status": "strong_mismatch"}},
        ))

        def lookup(jobs):
            assert jobs == [(QUERY, QUERY, None)]
            return {QUERY: ym.YResult(LAT, LON, "Примерная улица, 21к4",
                                     SUBTITLE, "example", True)}

        monkeypatch.setattr(ym, "lookup_batch", lookup)
        report = cli.geocode_stops(config, [stop], store)
        assert report[0]["resolver_status"] == "verified"
        assert report[0]["resolver_version"] == RESOLVER_VERSION
        assert report[0]["source"] == "yandex:cache-refresh"
        assert stop.address_raw == ADDRESS
        assert stop.geo.normalized_address == ADDRESS

        def no_network(_jobs):
            pytest.fail("A newly validated result should be reused")

        monkeypatch.setattr(ym, "lookup_batch", no_network)
        assert cli.geocode_stops(config, [stop], store)[0]["source"] == "cache"
    finally:
        store.con.close()
