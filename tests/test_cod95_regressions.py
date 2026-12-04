"""COD-95: synthetic contract cases, no real provider requests or customer data."""
import csv
import json
import re
import socket
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

from courier_router import cli, web, yandex_maps as ym
from courier_router.domain import GeoPoint
from courier_router.geocode import YandexMapsGeocoder
from courier_router.parsing import read_table
from courier_router.pdf_converter import parse_ocr_text, write_xlsx
from courier_router.storage import Storage


CORPUS = json.loads(
    (Path(__file__).parent / "fixtures" / "cod95_yandex.json").read_text(encoding="utf-8")
)
CASES = CORPUS["cases"]


class KnownV1Gap(AssertionError):
    """Only raised for the precise, documented baseline divergence."""


def _case_param(case):
    gap = case.get("known_v1")
    marks = []
    if gap:
        marks.append(pytest.mark.xfail(
            strict=True, raises=KnownV1Gap,
            reason=f"{gap['issue']}: {gap['why']}",
        ))
    return pytest.param(case, id=case["id"], marks=marks)


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    """Fail on accidental Python networking; use OS network namespace as well."""
    def forbidden(*args, **kwargs):
        pytest.fail("COD-95 fixtures must not access the network")
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def guard(original):
        def connect(sock, *args, **kwargs):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                forbidden()
            return original(sock, *args, **kwargs)
        return connect

    monkeypatch.setattr(socket.socket, "connect", guard(original_connect))
    monkeypatch.setattr(socket.socket, "connect_ex", guard(original_connect_ex))
    monkeypatch.setattr(ym, "lookup_batch", forbidden)
    monkeypatch.setenv("COURIER_LOG_FILE", str(tmp_path / "synthetic.jsonl"))


@pytest.fixture
def store(tmp_path):
    db = Storage(str(tmp_path / "synthetic.sqlite"))
    try:
        yield db
    finally:
        db.con.close()


def _config():
    return SimpleNamespace(geocoder="yandex", llm_provider="none",
                           address_dictionary_dir="")


def _stop(address, district="Тестовый район"):
    return SimpleNamespace(source_row=2, order_no=950001, address_raw=address,
                           district=district, warnings=[], geo=None)


def test_corpus_schema():
    assert CORPUS["schema_version"] == 1
    assert len({c["id"] for c in CASES}) == len(CASES)
    for case in CASES:
        assert case["expected"]["reason"]
        assert case["expected"]["status"] in {"verified", "review", "strong_mismatch"}
        assert case["expected"]["outcome"] in {
            "accepted", "review", "blocked_mismatch", "blocked_outside",
        }
        assert isinstance(case["card"]["is_house"], bool)


@pytest.mark.parametrize("case", [_case_param(case) for case in CASES])
def test_yandex_contract(case, monkeypatch, store, record_property):
    address, district = case["address"], case["district"]
    card = ym.YResult(url="https://example.invalid/synthetic-card", **case["card"])
    calls = []

    def lookup(jobs):
        calls.extend(query for _, query, _ in jobs)
        return {key: card for key, _, _ in jobs}

    monkeypatch.setattr(ym, "lookup_batch", lookup)
    # Inspect the real resolver, then exercise the actual CLI acceptance/cache policy.
    geo = YandexMapsGeocoder().geocode(address, district)
    meta = geo.raw["_resolver"]
    status = meta["status"]
    assert geo.normalized_address == address
    assert (geo.lat, geo.lon) == (card.lat, card.lon)
    assert meta["query"] == calls[0]
    assert not re.search(r"\bкв(?:\.|\s|\d)", meta["query"], re.I)
    if "query_contains" in case:
        assert case["query_contains"] in meta["query"]

    stop = _stop(address, district)
    outside = not (58.2 <= card.lat <= 61.7 and 26.5 <= card.lon <= 36.5)
    if status == "strong_mismatch" or outside:
        message = "сильно расходится" if status == "strong_mismatch" else "вне СПб/Ленобласти"
        with pytest.raises(RuntimeError, match=message):
            cli.geocode_stops(_config(), [stop], store, allow_low_confidence=False)
        actual = "blocked_mismatch" if status == "strong_mismatch" else "blocked_outside"
        assert store.get_geocode(address, district) is None
    else:
        report, = cli.geocode_stops(_config(), [stop], store, allow_low_confidence=False)
        assert report["resolver_status"] == status
        assert report["raw"] == address
        assert report["normalized"] == address
        assert (report["lat"], report["lon"]) == (card.lat, card.lon)
        assert not report["outside_expected_area"]
        assert stop.geo.normalized_address == address
        assert store.get_geocode(address, district) is not None
        actual = "review" if report["requires_review"] else "accepted"
        assert (report["coord_status"] == "review") == (actual == "review")
    assert stop.address_raw == address
    record_property("case_id", case["id"])
    record_property("resolver_status", status)
    record_property("route_outcome", actual)
    expected = case["expected"]
    observed = (status, actual)
    target = (expected["status"], expected["outcome"])
    if observed != target:
        gap = case.get("known_v1")
        if gap and observed == (gap["status"], gap["outcome"]):
            raise KnownV1Gap(f"baseline {observed}; V2 target {target}")
        pytest.fail(f"{case['id']}: observed {observed}, expected {target}")


def test_exact_alias_priority_and_targeted_delete(monkeypatch, store):
    address = "Санкт-Петербург, ул Учебная, д 12, кв. 8"
    district = "Тестовая зона A"
    other_district = "Тестовая зона B"
    similar = address.replace("д 12", "д 13")
    calls = []

    def lookup(jobs):
        calls.extend(query for _, query, _ in jobs)
        return {key: ym.YResult(60.0, 30.0, "Учебная улица, 13" if "д 13" in query
                               else "Учебная улица, 12", "Санкт-Петербург",
                               "https://example.invalid/card", True)
                for key, query, _ in jobs}

    monkeypatch.setattr(ym, "lookup_batch", lookup)
    cli.geocode_stops(_config(), [_stop(address, district)], store)
    cached = store.get_geocode(address, district)
    store.put_alias(address, district, 60.01, 30.01)
    store.put_alias(similar, other_district, 60.02, 30.02)
    before = len(calls)
    stop = _stop(address, district)
    report, = cli.geocode_stops(_config(), [stop], store)
    assert report["source"] == "alias"
    assert (stop.geo.lat, stop.geo.lon) == (60.01, 30.01)
    assert len(calls) == before
    for raw, zone in [(address, other_district), (similar, district)]:
        other = _stop(raw, zone)
        report, = cli.geocode_stops(_config(), [other], store)
        assert report["source"] != "alias"
        assert (other.geo.lat, other.geo.lon) == (60.0, 30.0)
    assert store.delete_alias(address, district) == 1
    assert store.delete_alias(address, district) == 0
    assert store.get_alias(address, district) is None
    assert store.get_alias(similar, other_district).lat == 60.02
    assert store.get_geocode(address, district) == cached
    report, = cli.geocode_stops(_config(), [_stop(address, district)], store)
    assert report["source"] == "cache"


@pytest.mark.parametrize("extension, quoting", [
    pytest.param("csv", csv.QUOTE_MINIMAL, id="csv", marks=pytest.mark.xfail(
        strict=True, raises=KnownV1Gap,
        reason="COD-113: Sniffer misdetects single-row semicolon CSV with address commas",
    )),
    pytest.param("csv", csv.QUOTE_ALL, id="csv-quoted"),
    pytest.param("xlsx", None, id="xlsx"),
])
def test_synthetic_import_preserves_delivery_address(tmp_path, extension, quoting):
    address = "Ленинградская обл, г Тестоград, мкр Северный, ул Учебная, д 12 к 2, кв. 8"
    row = ["Доставка", 950001, "", "Тестовая зона", address, "", "", "Бесплатно"]
    path = tmp_path / f"synthetic.{extension}"
    if extension == "csv":
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            csv.writer(stream, delimiter=";", quoting=quoting).writerow(row)
    else:
        book = Workbook()
        book.active.append(row)
        book.save(path)
        book.close()
    try:
        stop, = read_table(path)
    except ValueError as exc:
        # Only the observed delimiter/operation failure qualifies as a known gap.
        # Other errors (including malformed quoted CSV) must remain failures.
        if extension == "csv" and quoting == csv.QUOTE_MINIMAL:
            text = path.read_text(encoding="utf-8-sig")
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=";,\t")
            first = next(csv.reader(text.splitlines(), dialect))[0]
            if (
                dialect.delimiter == ","
                and first.startswith("Доставка;950001;")
                and str(exc).startswith(f"Строка 1, колонка A: Неизвестный тип операции: {first!r}.")
            ):
                raise KnownV1Gap("valid semicolon CSV rejected after comma detection") from exc
        raise
    assert stop.address_raw == address
    assert stop.order_no == 950001
    assert stop.phone == ""
    assert stop.payment.amount_rub == 0


def test_synthetic_ocr_to_xlsx(tmp_path):
    # The PDF parser requires a phone-shaped field; all-zero subscriber/city code
    # is intentionally non-dialable. This is generated OCR text, not a real sheet.
    text = (
        "Маршрутный лист — Тестовый курьер — всего 1 выездов\n"
        "# Тип Заказ Адрес Район Телефон Сумма Оплата Время Комментарий Отметка\n"
        "1 Доставка #950001 г Санкт-Петербург, ул Учебная, д Зк2, кв. "
        "Невский 8 (000) 000-00-00 — 17:00-20:30\n"
        "8\n"
    )
    address = "г Санкт-Петербург, ул Учебная, д 3 к 2, кв. 8"
    rows = parse_ocr_text(text)
    assert len(rows) == 1 and rows[0].address == address
    stop, = read_table(write_xlsx(rows, tmp_path / "synthetic.xlsx"))
    assert stop.address_raw == address
    assert stop.order_no == 950001


class _Router:
    def matrix(self, coords):
        size = len(coords)
        return ([[0 if i == j else 300 for j in range(size)] for i in range(size)],
                [[0 if i == j else 1000 for j in range(size)] for i in range(size)])

    def geometry(self, coords):
        return list(coords)


@pytest.fixture
def edit_fixture(monkeypatch, tmp_path):
    cfg = SimpleNamespace(db_path=str(tmp_path / "edit.sqlite"), default_service_min=10,
                          tile_url="https://example.invalid/{z}/{x}/{y}",
                          tile_user_agent="cod95-test")
    monkeypatch.setattr(web, "Config", lambda: cfg)
    monkeypatch.setattr(cli, "get_router", lambda c: _Router())
    monkeypatch.setattr(cli, "get_geocoder", lambda c: None)
    monkeypatch.setattr(cli, "depot", lambda c, g: GeoPoint(
        60.0, 30.0, "synthetic", "Учебная база", "verified", 1.0))
    monkeypatch.setattr(cli, "render_map", lambda *args, **kwargs: None)
    monkeypatch.setattr(web, "RUNS_ROOT", tmp_path / "runs")
    monkeypatch.setattr(web, "USERS_PATH", tmp_path / "users.json")
    monkeypatch.setenv("WEB_HTTPS_ONLY", "1")
    user, password = "cod95-test", "synthetic-test-password"
    web._save_users({user: web._hash_password(password)})
    run_id = "abcdef950001"
    folder = web._user_runs_root(user) / run_id
    folder.mkdir(parents=True)
    (folder / "meta.json").write_text(json.dumps({
        "date": "2026-01-01", "depart": "10:00", "end": "depot", "uploaded_by": user,
    }), encoding="utf-8")
    raw = "Санкт-Петербург, ул Учебная, д 12, кв. 8"
    district = "Тестовая зона"
    stop = {"source_row": 1, "operation": "delivery", "order_no": 950001,
            "address_raw": raw, "address_normalized": raw, "district": district,
            "lat": 60.0, "lon": 30.0, "geocoder": "synthetic",
            "geocode_precision": "house", "geocode_confidence": 0.95}
    route = {"visits": [{"stop": stop}], "geometry": [], "warnings": []}
    (folder / "route.json").write_text(json.dumps(route), encoding="utf-8")
    return SimpleNamespace(cfg=cfg, folder=folder, run_id=run_id, user=user,
                           password=password, raw=raw, district=district)


@pytest.mark.xfail(strict=True, raises=KnownV1Gap,
                   reason="COD-104: V1 SQLite connection crosses web worker thread")
def test_web_manual_coordinate_real_sqlite(edit_fixture, monkeypatch, record_property):
    f = edit_fixture
    original = (f.folder / "route.json").read_bytes()
    errors = []

    def capture(event, **fields):
        if event == "route.edit.failed":
            errors.append(sys.exc_info()[1])

    monkeypatch.setattr(web, "log_event", capture)
    with TestClient(web.create_app("synthetic-secret"), base_url="https://testserver") as client:
        login = client.post("/login", data={"username": f.user, "password": f.password},
                            follow_redirects=False)
        assert login.status_code == 303
        response = client.post(f"/routes/{f.run_id}/edit",
                               json={"order": [1], "deleted": [], "coords": {"1": [60.01, 30.01]}})
    record_property("http_status", response.status_code)
    db = Storage(f.cfg.db_path)
    try:
        alias = db.get_alias(f.raw, f.district)
        if response.status_code == 400 and len(errors) == 1 and isinstance(errors[0], sqlite3.ProgrammingError):
            assert "same thread" in str(errors[0]).lower()
            assert alias is None
            assert (f.folder / "route.json").read_bytes() == original
            raise KnownV1Gap("actual web coordinate edit failed in SQLite worker")
        assert response.status_code == 200 and response.json() == {"ok": True}
        assert alias is not None and (alias.lat, alias.lon) == (60.01, 30.01)
        route = json.loads((f.folder / "route.json").read_text())
        assert route["manually_edited"] is True
        assert route["visits"][0]["stop"]["lat"] == 60.01
        assert (f.folder / "route.original.json").read_bytes() == original
    finally:
        db.con.close()


@pytest.mark.xfail(strict=True, raises=KnownV1Gap,
                   reason="COD-105: V1 alias write precedes failed recomputation")
def test_failed_manual_recompute_is_atomic(edit_fixture, monkeypatch):
    f = edit_fixture
    original = (f.folder / "route.json").read_bytes()

    class FailedRouter:
        def matrix(self, coords):
            raise RuntimeError("synthetic routing failure")

    monkeypatch.setattr(cli, "get_router", lambda c: FailedRouter())
    db = Storage(f.cfg.db_path)
    control = "Санкт-Петербург, ул Контрольная, д 99"
    try:
        db.put_alias(control, f.district, 60.02, 30.02)
        with pytest.raises(RuntimeError, match="synthetic routing failure"):
            cli.recompute_route(f.cfg, f.folder, [1], set(), {1: (60.01, 30.01)}, db)
        assert (f.folder / "route.json").read_bytes() == original
        assert not (f.folder / "route.original.json").exists()
        assert db.get_alias(control, f.district).lat == 60.02
        alias = db.get_alias(f.raw, f.district)
        if alias is not None and (alias.lat, alias.lon) == (60.01, 30.01):
            raise KnownV1Gap("failed recompute persisted new alias")
        assert alias is None
    finally:
        db.con.close()
