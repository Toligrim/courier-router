"""COD-102: bounded offline selection, no network, no route policy."""
from dataclasses import asdict, replace
import json
from pathlib import Path

import pytest

from courier_router.address_components import parse_address
from courier_router.address_validation import ProviderCard
from courier_router.candidate_search import (
    MAX_OPENS, MAX_SEARCHES, MAX_SNIPPETS, SearchBatch, Snippet,
    build_queries, select_candidate,
)
from courier_router.diagnostics import REASON_CODES, safe_fields
from courier_router.errors import GeocodingError
from courier_router.geocode import search_yandex_candidates
from courier_router.yandex_candidate_backend import YandexCandidateBackend, _object_url
from courier_router import yandex_maps as ym

ADDRESS = "Санкт-Петербург, ул Учебная, д 12"
REGIONAL = "Ленинградская обл, г Тестоград, ул Учебная, д 12"
AREA = "Санкт-Петербург, мкр Северный, ул Учебная, д 12 к 2"
BASE = "https://yandex.ru/maps/2/test-city/"


def house(key="a", title="Учебная улица, 12", subtitle="Санкт-Петербург", lat=60.0):
    return ProviderCard(title, subtitle, True, lat, 30.0, BASE + "house/" + key, "house")


def snippet(card):
    return Snippet(card.title, card.subtitle, card.provider_ref, card.is_house)


class FakeBackend:
    def __init__(self, batches, cards=()):
        self.batches = iter(batches)
        self.cards = {c.provider_ref: c for c in cards}
        self.queries = []
        self.opens = []

    def search(self, query):
        self.queries.append(query)
        batch = next(self.batches)
        if isinstance(batch, Exception):
            raise batch
        return batch

    def open_candidate(self, item):
        self.opens.append(item.token)
        card = self.cards[item.token]
        if isinstance(card, Exception):
            raise card
        return card


def run(address, backend, **kwargs):
    result = select_candidate(parse_address(address, "PRIVATE COURIER ZONE"), backend, **kwargs)
    assert result.search_count == len(backend.queries) <= MAX_SEARCHES
    assert result.open_count == len(backend.opens) <= MAX_OPENS
    assert result.elapsed_ms >= 0
    assert set(result.reason_codes) <= REASON_CODES
    for event in result.trace:
        assert set(event.reason_codes) <= REASON_CODES
        assert event.elapsed_ms >= 0
    assert (result.selected is not None) == (result.status == "verified")
    return result


@pytest.mark.parametrize("address", [
    ADDRESS + ", кв 8, подъезд 3, этаж 2, комментарий: PRIVATE",
    ADDRESS + ", офис 7",
    AREA + ", кв 99",
    REGIONAL + ", кв 10",
])
def test_query_excludes_delivery_and_zone(address):
    parts = parse_address(address, "PRIVATE ZONE")
    queries = build_queries(parts)
    assert queries and queries[0].kind == "primary"
    assert all(not any(word in q.text for word in ("кв", "офис", "подъезд", "этаж", "PRIVATE"))
               for q in queries)


def test_fallback_preserves_all_other_components_and_original():
    parts = parse_address("Ленинградская обл, г Тестоград, мкр Северный, тер Садовая, "
                          "СНТ Весна, ул Учебная, д 12/3 к 2 стр 1 литера А, кв 8")
    primary, fallback = build_queries(parts)
    assert fallback.kind == "fallback" and primary.kind == "primary"
    assert "мкр северный" in primary.text and "мкр" not in fallback.text
    for text in ("тер садовая", "СНТ весна", "г тестоград", "д 12/3", "к 2", "стр 1", "литера а"):
        assert text in fallback.text
    assert fallback.excluded_context == parts.areas[0].evidence
    assert parts.areas[0].value.name == "северный"


@pytest.mark.parametrize("address", [
    "ул Учебная, д 12",
    "Санкт-Петербург, мкр Северный, д 12",
    "Санкт-Петербург, ул Учебная",
    ADDRESS + ", PRIVATE UNKNOWN",
    ADDRESS + ", кв 8, офис 7",
    ADDRESS + ", мкр Северный, мкр Южный",
    "Ленинградская обл, тер Садовая, ул Учебная, д 12",
])
def test_unsafe_input_does_not_search(address):
    result = run(address, FakeBackend([]))
    assert result.status == "review"
    assert result.search_count == 0
    assert result.reason_codes == ("v2_search_unsafe_query",)


def test_conflicting_input_rejected_without_search():
    result = run("Санкт-Петербург, Ленинградская обл, ул Учебная, д 12", FakeBackend([]))
    assert result.status == "rejected" and not result.search_count


def test_snt_not_removed():
    parts = parse_address("Санкт-Петербург, СНТ Весна, ул Учебная, д 12")
    queries = build_queries(parts)
    assert len(queries) == 1 and "СНТ весна" in queries[0].text


def test_ranking_wrong_first_correct_second(record_property):
    wrong = house("wrong", subtitle="Московская область, г Тестоград")
    right = house("right")
    backend = FakeBackend([SearchBatch((snippet(wrong), snippet(right)))], [wrong, right])
    result = run(ADDRESS, backend)
    assert backend.opens == [right.provider_ref, wrong.provider_ref]
    assert result.status == "verified" and result.selected.card == right
    assert [c.verdict.status for c in result.candidates] == ["verified", "rejected"]
    record_property("case_id", "wrong-first-correct-second")
    record_property("status", result.status)
    record_property("opens", result.open_count)
    record_property("elapsed_ms", result.elapsed_ms)


def test_opened_card_revalidated_not_snippet():
    first = house("first", title="Другая улица, 12")
    second = house("second")
    snippets = (Snippet("Учебная улица, 12", "Санкт-Петербург", first.provider_ref, True),
                Snippet("", "", second.provider_ref))
    result = run(ADDRESS, FakeBackend([SearchBatch(snippets)], [first, second]))
    assert result.status == "verified" and result.selected.card == second
    assert result.candidates[0].verdict.status == "rejected"


@pytest.mark.parametrize("reverse", [False, True])
def test_distinct_matching_cards_are_ambiguous(reverse):
    cards = [house("a"), house("b", lat=60.1)]
    if reverse:
        cards.reverse()
    result = run(ADDRESS, FakeBackend([SearchBatch(tuple(map(snippet, cards)))], cards))
    assert result.status == "review" and result.reason_codes == ("v2_search_ambiguous",)
    assert len(result.candidates) == 2


def test_exact_duplicate_card_is_one_alternative():
    card = house()
    result = run(ADDRESS, FakeBackend([SearchBatch((snippet(card), snippet(card)))], [card]))
    assert result.status == "verified" and len(result.candidates) == 1


def test_same_reference_different_coordinates_not_deduplicated():
    a, b = house(), house(lat=60.1)
    backend = FakeBackend([SearchBatch((snippet(a), snippet(a)))])
    opened = iter([a, b])

    def open_card(item):
        backend.opens.append(item.token)
        return next(opened)

    backend.open_candidate = open_card
    result = run(ADDRESS, backend)
    assert result.status == "review" and len(result.candidates) == 2


@pytest.mark.parametrize("kind,expected", [("organization", "verified"), ("street", "verified"),
                                           ("unknown", "review")])
def test_house_vs_nonhouse_or_unknown(kind, expected):
    good = house("good")
    other = ProviderCard(good.title, good.subtitle, False, 60.0, 30.0,
                         BASE + "org/other", kind)
    result = run(ADDRESS, FakeBackend([SearchBatch((snippet(other), snippet(good)))], [good, other]))
    assert result.status == expected
    assert next(c for c in result.candidates if c.card == other).verdict.status == "review"


def test_compound_house_not_matching_prefix():
    wrong, right = house("wrong", "Учебная улица, 12"), house("right", "Учебная улица, 12/3")
    result = run(ADDRESS + "/3", FakeBackend([SearchBatch((snippet(wrong), snippet(right)))], [wrong, right]))
    assert result.selected.card == right


@pytest.mark.parametrize("card,expected", [
    (house(), "verified"),
    (house(title="Другая улица, 12"), "rejected"),
    (house(subtitle=""), "review"),
    (house(title="Учебная улица"), "review"),
])
def test_direct_card_same_validation(card, expected):
    result = run(ADDRESS, FakeBackend([SearchBatch(direct=card)]))
    assert result.status == expected and result.open_count == 0


def test_fallback_only_after_complete_primary_and_checks_original_area():
    omitted = house(title="Учебная улица, 12к2")
    backend = FakeBackend([SearchBatch(), SearchBatch(direct=omitted)])
    result = run(AREA, backend)
    assert result.status == "review" and result.search_count == 2
    assert "v2_microdistrict_missing_candidate" in result.candidates[0].verdict.reason_codes


def test_fallback_conflicting_area_rejected():
    wrong = house(title="Учебная улица, 12к2", subtitle="мкр Южный, Санкт-Петербург")
    result = run(AREA, FakeBackend([SearchBatch(), SearchBatch(direct=wrong)]))
    assert result.status == "rejected" and result.search_count == 2


def test_verified_primary_no_fallback():
    right = house(title="Учебная улица, 12к2", subtitle="мкр Северный, Санкт-Петербург")
    result = run(AREA, FakeBackend([SearchBatch(direct=right)]))
    assert result.status == "verified" and result.search_count == 1


@pytest.mark.parametrize("count", [5, 12, 14])
def test_unopened_candidates_force_review(count):
    cards = [house(str(i)) for i in range(count)]
    result = run(ADDRESS, FakeBackend([SearchBatch(tuple(map(snippet, cards)))], cards))
    assert result.status == "review" and result.incomplete and result.open_count == 4
    assert len([e for e in result.trace if e.phase == "rank"]) <= MAX_SNIPPETS


def test_incomplete_empty_is_not_not_found():
    result = run(AREA, FakeBackend([SearchBatch(complete=False)]))
    assert result.status == "review" and result.search_count == 1


def test_global_budget_primary_four_fallback_two():
    wrong = [house(str(i), title="Другая улица, 12к2") for i in range(4)]
    rest = [house(str(i + 4), title="Учебная улица, 12к2") for i in range(3)]
    result = run(AREA, FakeBackend([SearchBatch(tuple(map(snippet, wrong))),
                                   SearchBatch(tuple(map(snippet, rest)))], wrong + rest))
    assert result.search_count == 2 and result.open_count == 6
    assert result.status == "review" and result.incomplete


@pytest.mark.parametrize("error,reason", [
    (GeocodingError("blocked", "PRIVATE"), "blocked"),
    (GeocodingError("not_found", "PRIVATE"), "extraction"),
    (TimeoutError("PRIVATE"), "timeout"),
    (RuntimeError("PRIVATE"), "unavailable"),
])
def test_failed_search_never_fallback_or_not_found(error, reason):
    result = run(AREA, FakeBackend([error]))
    assert result.status == "technical_error" and reason in result.reason_codes
    assert result.search_count == 1 and result.incomplete
    assert "PRIVATE" not in repr(result.trace)


def test_failed_open_after_verified_does_not_accept():
    good = house("good")
    later = Snippet("", "", BASE + "house/missing")
    backend = FakeBackend([SearchBatch((snippet(good), later))], [good])
    backend.cards[later.token] = GeocodingError("timeout", "PRIVATE")
    result = run(ADDRESS, backend)
    assert result.status == "technical_error" and len(result.candidates) == 1
    assert result.open_count == 2


def test_complete_empty_is_not_found():
    result = run(ADDRESS, FakeBackend([SearchBatch()]))
    assert result.status == "not_found" and not result.incomplete


def test_trace_safe_and_schema_parity():
    good = house()
    result = run(ADDRESS, FakeBackend([SearchBatch((snippet(good),))], [good]))
    trace = json.dumps([asdict(e) for e in result.trace], ensure_ascii=False)
    assert "Учебная" not in trace and "https://" not in trace and "60.0" not in trace
    schema = json.loads((Path(__file__).parents[1] / "docs/geocoding-diagnostics.schema.json")
                        .read_text(encoding="utf-8"))
    assert set(schema["properties"]["stops"]["items"]["properties"]["reason_codes"]["items"]["enum"]) == REASON_CODES
    payload = safe_fields({"resolver_status": result.status, "reason_codes": list(result.reason_codes),
                           "trace": result.trace, "candidate": result.selected})
    assert payload["reason_codes"] == list(result.reason_codes)
    assert payload["redacted"] == "[REDACTED]"
    assert "Учебная" not in repr(payload)


@pytest.mark.parametrize("raw,expected", [
    (BASE + "house/a?foo=bar#test", BASE + "house/a"),
    ("/maps/geo/a", "https://yandex.ru/maps/geo/a"),
    ("https://evil.invalid/maps/house/a", None),
    ("https://yandex.ru@evil.invalid/maps/house/a", None),
    ("https://evil.invalid@yandex.ru/maps/house/a", None),
    ("http://yandex.ru/maps/house/a", None),
    ("/maps/house/%2e%2e/a", None),
    ("/maps/?text=address", None),
])
def test_safe_object_links(raw, expected):
    assert _object_url(raw) == expected


class Element:
    def __init__(self, text="", href=None, links=()):
        self.text, self.href, self.links = text, href, links

    def inner_text(self, **kwargs):
        return self.text

    def is_visible(self):
        return True

    def get_attribute(self, name):
        return self.href

    def query_selector_all(self, selector):
        return list(self.links)


class FakePage:
    def __init__(self, *, url=None, title=None, subtitle=None, elements=(), timeout=False,
                 body="", coords=(60.0, 30.0)):
        self.target_url = url
        self.title, self.subtitle = title, subtitle
        self.elements, self.timeout, self.body, self.coords = elements, timeout, body, coords
        self.closed = False
        self.url = "about:blank"
        self.gotos = []

    def goto(self, url, **kwargs):
        self.gotos.append(url)
        self.url = self.target_url or url

    def wait_for_selector(self, selector, **kwargs):
        if self.timeout:
            raise TimeoutError("synthetic")
        return Element()

    def query_selector_all(self, selector):
        assert selector == ym._SNIPPET_SEL
        return list(self.elements)

    def query_selector(self, selector):
        value = self.title if selector == ym._TITLE_SEL else self.subtitle
        return Element(value) if value is not None else None

    def locator(self, name):
        return Element(self.body)

    def close(self):
        self.closed = True


class FakeContext:
    def __init__(self, *pages):
        self.pages = list(pages)
        self.used = []

    def new_page(self):
        page = self.pages[len(self.used)]
        self.used.append(page)
        return page


@pytest.fixture
def fake_coords(monkeypatch):
    monkeypatch.setattr(ym, "_coords_from_card", lambda page: page.coords)


def test_fresh_browser_pages_real_adapter(fake_coords):
    wrong, good = BASE + "house/wrong", BASE + "house/good"
    search = FakePage(elements=[Element("Учебная улица, 12\nСанкт-Петербург", wrong),
                                Element("", good)])
    first = FakePage(url=wrong, title="Другая улица, 12", subtitle="Санкт-Петербург")
    second = FakePage(url=good, title="Учебная улица, 12", subtitle="Санкт-Петербург")
    context = FakeContext(search, first, second)
    result = search_yandex_candidates(ADDRESS, context)
    assert result.status == "verified" and result.selected.card.provider_ref == good
    assert all(p.closed for p in (search, first, second))
    assert first.gotos == [wrong] and second.gotos == [good]


def test_browser_direct_geo_is_not_proven_house(fake_coords):
    page = FakePage(url=BASE + "geo/a", title="Учебная улица, 12", subtitle="Санкт-Петербург")
    result = search_yandex_candidates(ADDRESS, FakeContext(page))
    assert result.status == "review" and not result.candidates[0].card.is_house
    assert page.closed


def test_browser_direct_house_verified(fake_coords):
    page = FakePage(url=BASE + "house/a", title="Учебная улица, 12", subtitle="Санкт-Петербург")
    result = search_yandex_candidates(ADDRESS, FakeContext(page))
    assert result.status == "verified" and page.closed


def test_browser_no_snippet_text_substitution(fake_coords):
    ref = BASE + "house/a"
    search = FakePage(elements=[Element("Учебная улица, 12\nСанкт-Петербург", ref)])
    opened = FakePage(url=ref, title=None, subtitle="Санкт-Петербург")
    result = search_yandex_candidates(ADDRESS, FakeContext(search, opened))
    assert result.status == "technical_error" and not result.candidates
    assert search.closed and opened.closed


def test_browser_card_redirect_identity_fails_closed(fake_coords):
    ref = BASE + "house/a"
    search = FakePage(elements=[Element("Учебная улица, 12\nСанкт-Петербург", ref)])
    opened = FakePage(url=BASE + "house/b", title="Учебная улица, 12", subtitle="Санкт-Петербург")
    result = search_yandex_candidates(ADDRESS, FakeContext(search, opened))
    assert result.status == "technical_error" and opened.closed


def test_browser_missing_link_no_arbitrary_navigation(fake_coords):
    search = FakePage(elements=[Element("Учебная улица, 12", "https://evil.invalid/maps/house/a")])
    context = FakeContext(search)
    result = search_yandex_candidates(ADDRESS, context)
    assert result.status == "technical_error" and context.used == [search]
    assert search.closed


@pytest.mark.parametrize("url,timeout,body,status,reason", [
    ("https://yandex.ru/showcaptcha", False, "", "technical_error", "blocked"),
    (None, True, "По вашему запросу ничего не найдено", "not_found", "not_found"),
    (None, True, "не удалось найти", "technical_error", "timeout"),
])
def test_browser_search_failure_vs_empty(fake_coords, url, timeout, body, status, reason):
    page = FakePage(url=url, timeout=timeout, body=body)
    result = search_yandex_candidates(ADDRESS, FakeContext(page))
    assert result.status == status and reason in result.reason_codes and page.closed


def test_fallback_territory_only_when_core_complete():
    parts = parse_address("Ленинградская обл, г Тестоград, тер Садовая, ул Учебная, д 12")
    primary, fallback = build_queries(parts)
    assert "тер садовая" in primary.text and "тер " not in fallback.text
    assert "г тестоград" in fallback.text and "д 12" in fallback.text
    assert fallback.excluded_context == parts.areas[0].evidence


def test_incomplete_primary_card_can_be_disambiguated_only_by_full_match():
    missing = house("missing", title="Учебная улица, 12к2")
    complete = house("complete", title="Учебная улица, 12к2",
                     subtitle="мкр Северный, Санкт-Петербург")
    result = run(AREA, FakeBackend([SearchBatch(direct=missing), SearchBatch(direct=complete)]))
    # A distinct incomplete house still competes; do not silently choose.
    assert result.status == "review" and result.search_count == 2
    assert result.reason_codes == ("v2_search_ambiguous",)


def test_same_ref_different_text_remains_two_candidates():
    a, b = house(), house(subtitle="мкр Северный, Санкт-Петербург")
    backend = FakeBackend([SearchBatch((snippet(a), snippet(a)))])
    opened = iter([a, b])

    def open_card(item):
        backend.opens.append(item.token)
        return next(opened)

    backend.open_candidate = open_card
    result = run(ADDRESS, backend)
    assert result.status == "review" and len(result.candidates) == 2


def test_bad_object_type_is_technical_not_verified():
    card = replace(house(), object_kind="organization")
    result = run(ADDRESS, FakeBackend([SearchBatch(direct=card)]))
    assert result.status == "technical_error" and not result.candidates


def test_late_provider_result_never_selected(monkeypatch):
    from courier_router import candidate_search as search
    now = [0.0]
    monkeypatch.setattr(search, "monotonic", lambda: now[0])
    backend = FakeBackend([])

    def slow_search(query):
        backend.queries.append(query)
        now[0] = search.MAX_SELECTION_SECONDS + 1
        return SearchBatch(direct=house())

    backend.search = slow_search
    result = run(ADDRESS, backend)
    assert result.status == "technical_error" and "timeout" in result.reason_codes
    assert result.search_count == 1 and not result.candidates
    assert result.elapsed_ms == 61000


def test_unsupported_schema_never_sends_query():
    parts = replace(parse_address(ADDRESS), schema_version=99)
    backend = FakeBackend([])
    assert select_candidate(parts, backend).status == "review"
    assert not backend.queries


@pytest.mark.parametrize("case_id", [
    "direct", "wrong-first", "equal", "missing-subtitle", "empty",
    "fallback", "truncated", "blocked", "timeout",
])
def test_selection_metrics_matrix(case_id, record_property):
    good = house("good")
    wrong = house("wrong", title="Другая улица, 12")
    address = ADDRESS
    if case_id == "direct":
        backend, expected = FakeBackend([SearchBatch(direct=good)]), ("verified", 1, 0)
    elif case_id == "wrong-first":
        backend = FakeBackend([SearchBatch((snippet(wrong), snippet(good)))], [wrong, good])
        expected = ("verified", 1, 2)
    elif case_id == "equal":
        other = house("other")
        backend = FakeBackend([SearchBatch((snippet(good), snippet(other)))], [good, other])
        expected = ("review", 1, 2)
    elif case_id == "missing-subtitle":
        backend, expected = FakeBackend([SearchBatch(direct=house(subtitle=""))]), ("review", 1, 0)
    elif case_id == "empty":
        backend, expected = FakeBackend([SearchBatch()]), ("not_found", 1, 0)
    elif case_id == "fallback":
        address = AREA
        backend = FakeBackend([SearchBatch(), SearchBatch(direct=house(title="Учебная улица, 12к2"))])
        expected = ("review", 2, 0)
    elif case_id == "truncated":
        cards = [house(str(i)) for i in range(5)]
        backend = FakeBackend([SearchBatch(tuple(map(snippet, cards)))], cards)
        expected = ("review", 1, 4)
    elif case_id == "blocked":
        backend, expected = FakeBackend([GeocodingError("blocked", "synthetic")]), ("technical_error", 1, 0)
    else:
        backend, expected = FakeBackend([TimeoutError("synthetic")]), ("technical_error", 1, 0)
    result = run(address, backend)
    assert (result.status, result.search_count, result.open_count) == expected
    for key, value in {
        "case_id": case_id, "status": result.status, "expected_status": expected[0],
        "search_count": result.search_count, "open_count": result.open_count,
        "elapsed_ms": result.elapsed_ms, "incomplete": result.incomplete,
        "selected": result.selected is not None, "trace_count": len(result.trace),
    }.items():
        record_property(key, value)
