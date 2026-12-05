"""COD-95: synthetic contract cases, no real provider requests or customer data."""
import csv
import json
import re
import socket
import sqlite3
import sys
import threading
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

from courier_router import cli, web, route_edit, yandex_maps as ym
from courier_router.domain import GeoPoint
from courier_router.geocode import YandexMapsGeocoder
from courier_router.parsing import read_table
from courier_router.pdf_converter import parse_ocr_text, write_xlsx
from courier_router.storage import Storage
from courier_router.routing import ORSRouter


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
    def __init__(self):
        self.matrix_threads = []

    def matrix(self, coords):
        self.matrix_threads.append(threading.get_ident())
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
    router = _Router()
    monkeypatch.setattr(cli, "get_router", lambda c: router)
    monkeypatch.setattr(cli, "get_geocoder", lambda c: None)
    monkeypatch.setattr(cli, "depot", lambda c, g: GeoPoint(
        60.0, 30.0, "synthetic", "Учебная база", "verified", 1.0))
    monkeypatch.setattr(cli, "render_map", lambda path, *args, **kwargs: path.write_bytes(b"synthetic png"))
    monkeypatch.setattr(web, "RUNS_ROOT", tmp_path / "runs")
    monkeypatch.setattr(web, "USERS_PATH", tmp_path / "users.json")
    monkeypatch.setenv("WEB_HTTPS_ONLY", "1")
    user, password = "cod95-test", "synthetic-test-password"
    monkeypatch.setenv("WEB_ALIAS_ADMINS", user)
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
                           password=password, raw=raw, district=district, router=router)


@pytest.fixture
def edit_connections(edit_fixture, monkeypatch):
    """Observe actual SQLite connections without relaxing the thread guard."""
    original_connect = sqlite3.connect
    test_thread = threading.get_ident()
    tracking = SimpleNamespace(connections=[], timeout=None)

    class TrackedConnection(sqlite3.Connection):
        def close(self):
            self.transaction_at_close = self.in_transaction
            super().close()
            self.close_threads.append(threading.get_ident())

    def connect(path, *args, **kwargs):
        if Path(path) != Path(edit_fixture.cfg.db_path) or threading.get_ident() == test_thread:
            return original_connect(path, *args, **kwargs)
        kwargs["factory"] = TrackedConnection
        if tracking.timeout is not None:
            kwargs["timeout"] = tracking.timeout
        con = original_connect(path, *args, **kwargs)
        con.created_thread = threading.get_ident()
        con.close_threads = []
        tracking.connections.append(con)
        return con

    monkeypatch.setattr(sqlite3, "connect", connect)
    return tracking


@pytest.fixture
def edit_errors(monkeypatch):
    errors = []

    def capture(event, **fields):
        if event == "route.edit.failed":
            errors.append(sys.exc_info()[1])

    monkeypatch.setattr(web, "log_event", capture)
    return errors


@pytest.fixture
def edit_client(edit_fixture):
    f = edit_fixture
    with TestClient(web.create_app("synthetic-secret"), base_url="https://testserver") as client:
        login = client.post("/login", data={"username": f.user, "password": f.password},
                            follow_redirects=False)
        assert login.status_code == 303
        yield client


def _post_edit(client, f, lat=60.01, lon=30.01, *, scope="global", version=None):
    if version is None:
        version = json.loads((f.folder / "route.json").read_text()).get("edit_version", 0)
    return client.post(f"/routes/{f.run_id}/edit",
                       json={"order": [1], "deleted": [], "coords": {"1": [lat, lon]},
                             "version": version, "pin_scope": scope})


def _assert_worker_connections(tracking, expected_count):
    assert len(tracking.connections) == expected_count
    for con in tracking.connections:
        assert con.close_threads == [con.created_thread]
        assert con.transaction_at_close is False


def test_web_manual_coordinate_real_sqlite(edit_fixture, edit_client, edit_connections,
                                           edit_errors, record_property):
    """Former strict COD-104 XFAIL: run real recompute and SQLite through HTTP twice."""
    f = edit_fixture
    original = (f.folder / "route.json").read_bytes()
    for lat, lon in [(60.01, 30.01), (60.02, 30.02)]:
        response = _post_edit(edit_client, f, lat, lon)
        assert response.status_code == 200 and response.json() == {"ok": True}
        db = Storage(f.cfg.db_path)
        try:
            alias = db.get_alias(f.raw, f.district)
            assert alias is not None and (alias.lat, alias.lon) == (lat, lon)
        finally:
            db.con.close()
        route = json.loads((f.folder / "route.json").read_text())
        assert route["manually_edited"] is True
        stop = route["visits"][0]["stop"]
        assert (stop["lat"], stop["lon"]) == (lat, lon)
        assert (f.folder / "route.original.json").read_bytes() == original
    record_property("http_status", response.status_code)
    assert edit_errors == []
    _assert_worker_connections(edit_connections, 2)
    assert f.router.matrix_threads == [con.created_thread for con in edit_connections.connections]
    assert edit_connections.connections[0] is not edit_connections.connections[1]


def test_web_manual_coordinate_ors_failure_closes_and_can_retry(
        edit_fixture, edit_client, edit_connections, edit_errors, monkeypatch):
    f = edit_fixture
    original = (f.folder / "route.json").read_bytes()
    requests = []

    def fail(request):
        requests.append(request)
        return httpx.Response(503, json={"error": "synthetic unavailable"})

    # Exercise the actual ORS adapter with an offline HTTP transport.
    router = ORSRouter("synthetic-key")
    router.client.close()
    with httpx.Client(transport=httpx.MockTransport(fail)) as transport_client:
        router.client = transport_client
        monkeypatch.setattr(cli, "get_router", lambda c: router)
        response = _post_edit(edit_client, f)
    assert response.status_code == 400
    assert len(requests) == 3 and all("/matrix/" in req.url.path for req in requests)
    assert len(edit_errors) == 1 and isinstance(edit_errors[0], httpx.HTTPStatusError)
    assert edit_errors[0].response.status_code == 503
    assert (f.folder / "route.json").read_bytes() == original
    assert not (f.folder / "route.original.json").exists()
    _assert_worker_connections(edit_connections, 1)
    with closing(Storage(f.cfg.db_path).con) as con:
        assert con.execute("SELECT COUNT(*) FROM address_aliases").fetchone() == (0,)
    monkeypatch.setattr(cli, "get_router", lambda c: f.router)
    assert _post_edit(edit_client, f, 60.03, 30.03).status_code == 200
    _assert_worker_connections(edit_connections, 2)
    assert len(edit_errors) == 1


def test_web_manual_coordinate_busy_closes_and_can_retry(
        edit_fixture, edit_client, edit_connections, edit_errors):
    f = edit_fixture
    original = (f.folder / "route.json").read_bytes()
    db = Storage(f.cfg.db_path)
    db.con.close()
    # Real SQLite contention. Shorten only the test connection's busy timeout.
    edit_connections.timeout = 0.05
    with closing(sqlite3.connect(f.cfg.db_path)) as blocker:
        blocker.execute("BEGIN IMMEDIATE")
        try:
            response = _post_edit(edit_client, f)
            assert response.status_code == 400
            assert len(edit_errors) == 1
            error = edit_errors[0]
            assert isinstance(error, sqlite3.OperationalError)
            assert error.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
            assert (f.folder / "route.json").read_bytes() == original
            assert blocker.execute("SELECT COUNT(*) FROM address_aliases").fetchone() == (0,)
            _assert_worker_connections(edit_connections, 1)
        finally:
            blocker.rollback()
    assert _post_edit(edit_client, f).status_code == 200
    _assert_worker_connections(edit_connections, 2)
    assert len(edit_errors) == 1


def test_web_manual_coordinate_pending_transaction_rolled_back(
        edit_fixture, edit_client, edit_connections, edit_errors):
    f = edit_fixture
    original = (f.folder / "route.json").read_bytes()
    db = Storage(f.cfg.db_path)
    try:
        # RAISE(FAIL) deliberately leaves the preceding trigger write pending.
        db.con.executescript("""
            CREATE TABLE rollback_probe (value INTEGER);
            CREATE TRIGGER synthetic_alias_failure BEFORE INSERT ON address_aliases
            BEGIN
                INSERT INTO rollback_probe VALUES (1);
                SELECT RAISE(FAIL, 'synthetic write failure');
            END;
        """)
    finally:
        db.con.close()
    response = _post_edit(edit_client, f)
    assert response.status_code == 400
    assert len(edit_errors) == 1 and isinstance(edit_errors[0], sqlite3.IntegrityError)
    assert (f.folder / "route.json").read_bytes() == original
    _assert_worker_connections(edit_connections, 1)
    with closing(sqlite3.connect(f.cfg.db_path)) as con:
        assert con.execute("SELECT COUNT(*) FROM rollback_probe").fetchone() == (0,)
        assert con.execute("SELECT COUNT(*) FROM address_aliases").fetchone() == (0,)


def test_web_manual_coordinate_schema_failure_closes(
        edit_fixture, edit_client, edit_connections, edit_errors):
    f = edit_fixture
    original = (f.folder / "route.json").read_bytes()
    Path(f.cfg.db_path).write_bytes(b"synthetic invalid sqlite header")
    response = _post_edit(edit_client, f)
    assert response.status_code == 400
    assert len(edit_errors) == 1 and isinstance(edit_errors[0], sqlite3.DatabaseError)
    _assert_worker_connections(edit_connections, 1)
    assert (f.folder / "route.json").read_bytes() == original


def test_web_manual_coordinate_requires_owner_before_opening_sqlite(
        edit_fixture, edit_client, edit_connections, edit_errors):
    f = edit_fixture
    original = (f.folder / "route.json").read_bytes()
    edit_client.get("/logout")
    assert _post_edit(edit_client, f).status_code == 401
    users = web._load_users()
    users["cod104-other"] = web._hash_password("synthetic-other-password")
    web._save_users(users)
    login = edit_client.post("/login", data={"username": "cod104-other",
                                            "password": "synthetic-other-password"},
                             follow_redirects=False)
    assert login.status_code == 303
    assert _post_edit(edit_client, f).status_code == 404
    assert edit_errors == []
    _assert_worker_connections(edit_connections, 0)
    assert not Path(f.cfg.db_path).exists()
    assert (f.folder / "route.json").read_bytes() == original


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
            cli.recompute_route(f.cfg, f.folder, [1], set(), {1: (60.01, 30.01)}, db,
                                pin_scope="global")
        assert (f.folder / "route.json").read_bytes() == original
        assert not (f.folder / "route.original.json").exists()
        assert db.get_alias(control, f.district).lat == 60.02
        alias = db.get_alias(f.raw, f.district)
        assert alias is None
    finally:
        db.con.close()


def _run_bytes(folder):
    assert not list(folder.glob(".edit-*"))
    return {path.name: path.read_bytes() for path in folder.iterdir() if path.is_file()}


def _add_second_stop(f):
    route = json.loads((f.folder / "route.json").read_text())
    stop = dict(route["visits"][0]["stop"], source_row=2, order_no=950002,
                address_raw="Учебная улица, д 14", address_normalized="Учебная улица, д 14")
    route["visits"].append({"stop": stop})
    (f.folder / "route.json").write_text(json.dumps(route), encoding="utf-8")
    (f.folder / "itinerary.txt").write_text("original itinerary", encoding="utf-8")
    (f.folder / "route.png").write_bytes(b"original image")


def test_cod105_default_edit_does_not_open_db(edit_fixture, edit_client):
    f = edit_fixture
    response = edit_client.post(f"/routes/{f.run_id}/edit", json={
        "order": [1], "deleted": [], "coords": {"1": [60.01, 30.01]}, "version": 0,
    })
    assert response.status_code == 200
    assert not Path(f.cfg.db_path).exists()
    route = json.loads((f.folder / "route.json").read_text())
    assert route["visits"][0]["stop"]["lat"] == 60.01
    assert route["edit_version"] == 1


def test_cod105_personal_pins_do_not_leak_into_global_cache(edit_fixture, edit_client, monkeypatch):
    f = edit_fixture
    monkeypatch.delenv("WEB_ALIAS_ADMINS", raising=False)
    with closing(Storage(f.cfg.db_path).con) as con:
        # Seed shared provider data and a trusted global alias for the same key.
        key = Storage.key(f.raw, f.district)
        con.execute("INSERT INTO geocode_cache(cache_key,provider,lat,lon,normalized_address,precision,confidence,raw_json) "
                    "VALUES(?,?,?,?,?,?,?,?)", (key, "synthetic", 60.04, 30.04, f.raw, "house", .95, "{}"))
        con.execute("INSERT INTO address_aliases(alias,lat,lon,normalized_address,note) VALUES(?,?,?,?,?)",
                    (key, 60.05, 30.05, f.raw, "control"))
        con.commit()
    assert _post_edit(edit_client, f, scope="personal").status_code == 200
    assert _post_edit(edit_client, f, scope="global").status_code == 403
    db = Storage(f.cfg.db_path)
    try:
        # Exercise the actual planning geocoder path, not only direct SQL.
        class NoProvider:
            def geocode(self, *args):
                pytest.fail("personal or global pin must win before provider")
        config = SimpleNamespace(geocoder="synthetic", llm_provider="none")
        db.alias_owner = f.user
        first = cli.geocode_stops(config, [_stop(f.raw, f.district)], db, geocoder=NoProvider())
        assert first[0]["lat"] == 60.01 and first[0]["source"] == "alias"
        db.alias_owner = "other-user"
        second = cli.geocode_stops(config, [_stop(f.raw, f.district)], db, geocoder=NoProvider())
        assert second[0]["lat"] == 60.05 and second[0]["source"] == "alias"
        db.alias_owner = None
        assert db.get_alias(f.raw, f.district).lat == 60.05
        assert db.get_geocode(f.raw, f.district).lat == 60.04
        assert db.con.execute("SELECT COUNT(*) FROM personal_address_aliases").fetchone() == (1,)
    finally:
        db.con.close()
    # Reset is not revocation of a separate explicit personal pin.
    assert edit_client.post(f"/routes/{f.run_id}/reset", data={"version": "1"},
                            follow_redirects=False).status_code == 303
    db = Storage(f.cfg.db_path)
    try:
        db.alias_owner = f.user
        assert db.get_alias(f.raw, f.district).lat == 60.01
    finally:
        db.con.close()


@pytest.mark.parametrize("changes", [
    {"order": [1, 1]}, {"order": [1, 99]}, {"order": [99]},
    {"deleted": [99]}, {"deleted": [1]}, {"deleted": [2, 2]},
    {"coords": {"99": [60.01, 30.01]}}, {"coords": {"01": [60.01, 30.01]}},
    {"coords": {"1": [60.01, 30.01], "01": [60.02, 30.02]}},
    {"order": [True]}, {"order": [1.0]}, {"order": ["1"]},
    {"version": True}, {"version": None}, {"pin_scope": "unknown"},
    {"pin_scope": "global", "coords": {}}, {"owner": "other-user"},
])
def test_cod105_invalid_edit_rejected_without_side_effects(edit_fixture, edit_client, monkeypatch, changes):
    f = edit_fixture
    before = _run_bytes(f.folder)
    monkeypatch.setattr(cli, "get_router", lambda c: pytest.fail("invalid edit reached router"))
    payload = {"order": [1], "deleted": [], "coords": {}, "version": 0}
    payload.update(changes)
    assert edit_client.post(f"/routes/{f.run_id}/edit", json=payload).status_code == 400
    assert _run_bytes(f.folder) == before
    assert not Path(f.cfg.db_path).exists()


def test_cod105_stale_edit_and_reset_rejected(edit_fixture, edit_client):
    f = edit_fixture
    assert _post_edit(edit_client, f, scope="route", version=0).status_code == 200
    before = _run_bytes(f.folder)
    assert _post_edit(edit_client, f, scope="route", version=0).status_code == 409
    assert edit_client.post(f"/routes/{f.run_id}/reset", data={"version": "0"}).status_code == 409
    assert _run_bytes(f.folder) == before


@pytest.mark.parametrize("failure", ["geometry", "render", "publish", "commit"])
def test_cod105_failure_preserves_every_artifact_and_existing_pin(
        edit_fixture, edit_client, monkeypatch, failure):
    f = edit_fixture
    _add_second_stop(f)
    db = Storage(f.cfg.db_path)
    try:
        db.put_alias(f.raw, f.district, 60.03, 30.03)
    finally:
        db.con.close()
    before = _run_bytes(f.folder)

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic failure")

    if failure == "geometry":
        monkeypatch.setattr(f.router, "geometry", fail)
    elif failure == "render":
        def partial(path, *args, **kwargs):
            path.write_bytes(b"partial image")
            fail()
        monkeypatch.setattr(cli, "render_map", partial)
    elif failure == "publish":
        replace = route_edit.os.replace
        def fail_once(source, target):
            if Path(target) == f.folder / "route.json" and ".edit-stage-" in str(source):
                fail()
            return replace(source, target)
        monkeypatch.setattr(route_edit.os, "replace", fail_once)
    else:
        connect = sqlite3.connect
        class FailedCommit(sqlite3.Connection):
            def commit(self):
                raise sqlite3.OperationalError("synthetic commit failure")
        def failing_connect(path, *args, **kwargs):
            if Path(path) == Path(f.cfg.db_path):
                kwargs["factory"] = FailedCommit
            return connect(path, *args, **kwargs)
        monkeypatch.setattr(sqlite3, "connect", failing_connect)

    response = edit_client.post(f"/routes/{f.run_id}/edit", json={
        "order": [2, 1], "deleted": [], "coords": {"1": [60.01, 30.01]},
        "version": 0, "pin_scope": "global",
    })
    assert response.status_code == 400
    assert _run_bytes(f.folder) == before
    with closing(sqlite3.connect(f.cfg.db_path)) as con:
        assert con.execute("SELECT lat,lon FROM address_aliases").fetchall() == [(60.03, 30.03)]


def test_cod105_reset_preserves_done_even_for_removed_stop(edit_fixture, edit_client):
    f = edit_fixture
    _add_second_stop(f)
    assert edit_client.post(f"/routes/{f.run_id}/done", json={"row": 1, "done": True}).status_code == 200
    assert edit_client.post(f"/routes/{f.run_id}/edit", json={
        "order": [2], "deleted": [1], "coords": {}, "version": 0,
    }).status_code == 200
    assert edit_client.post(f"/routes/{f.run_id}/done", json={"row": 2, "done": True}).status_code == 200
    assert edit_client.post(f"/routes/{f.run_id}/reset", data={"version": "1"},
                            follow_redirects=False).status_code == 303
    restored = json.loads((f.folder / "route.json").read_text())
    assert restored["edit_version"] == 2 and not restored.get("manually_edited")
    assert [v["stop"]["source_row"] for v in restored["visits"]] == [1, 2]
    assert all(v["stop"]["done"] for v in restored["visits"])
    assert (f.folder / "itinerary.txt").read_text() == "original itinerary"
    assert (f.folder / "route.png").read_bytes() == b"original image"
    assert not list(f.folder.glob("*.original.*"))


def test_cod105_concurrent_edit_done_and_stale_edit(edit_fixture, monkeypatch):
    f = edit_fixture
    _add_second_stop(f)
    entered, release, done_started = threading.Event(), threading.Event(), threading.Event()
    matrix = f.router.matrix

    def blocked_matrix(coords):
        entered.set()
        assert release.wait(5)
        return matrix(coords)

    def set_done():
        done_started.set()
        return route_edit.mark_done(f.folder, 1, True)

    monkeypatch.setattr(f.router, "matrix", blocked_matrix)
    with ThreadPoolExecutor(max_workers=3) as pool:
        edit = pool.submit(cli.recompute_route, f.cfg, f.folder, [2, 1], set(), {},
                           expected_version=0)
        try:
            assert entered.wait(5)
            done = pool.submit(set_done)
            assert done_started.wait(5)
            stale = pool.submit(cli.recompute_route, f.cfg, f.folder, [1, 2], set(), {},
                                expected_version=0)
        finally:
            release.set()
        assert edit.result(timeout=5)["edit_version"] == 1
        assert done.result(timeout=5) is True
        with pytest.raises(route_edit.StaleRoute):
            stale.result(timeout=5)
    route = json.loads((f.folder / "route.json").read_text())
    assert route["edit_version"] == 1
    assert [v["stop"]["source_row"] for v in route["visits"]] == [2, 1]
    assert route["visits"][1]["stop"]["done"] is True


def test_cod105_two_users_have_independent_personal_pins(edit_fixture, edit_client, monkeypatch):
    f = edit_fixture
    monkeypatch.delenv("WEB_ALIAS_ADMINS", raising=False)
    other = "cod105-other"
    users = web._load_users()
    users[other] = web._hash_password("synthetic-other-password")
    web._save_users(users)
    other_folder = web._user_runs_root(other) / f.run_id
    other_folder.mkdir(parents=True)
    (other_folder / "meta.json").write_text(json.dumps({
        "uploaded_by": other, "depart": "10:00", "end": "depot",
    }), encoding="utf-8")
    (other_folder / "route.json").write_bytes((f.folder / "route.json").read_bytes())
    original_other = (other_folder / "route.json").read_bytes()
    assert _post_edit(edit_client, f, scope="personal").status_code == 200
    assert (other_folder / "route.json").read_bytes() == original_other
    with TestClient(web.create_app("synthetic-secret"), base_url="https://testserver") as client:
        assert client.post("/login", data={"username": other, "password": "synthetic-other-password"},
                           follow_redirects=False).status_code == 303
        assert client.post(f"/routes/{f.run_id}/edit", json={
            "order": [1], "deleted": [], "coords": {"1": [60.02, 30.02]},
            "version": 0, "pin_scope": "personal",
        }).status_code == 200
    db = Storage(f.cfg.db_path)
    try:
        assert db.get_alias(f.raw, f.district) is None
        db.alias_owner = f.user
        assert db.get_alias(f.raw, f.district).lat == 60.01
        db.alias_owner = other
        assert db.get_alias(f.raw, f.district).lat == 60.02
        assert db.get_geocode(f.raw, f.district) is None
        assert db.con.execute("SELECT COUNT(*) FROM address_aliases").fetchone() == (0,)
    finally:
        db.con.close()
    assert json.loads((f.folder / "route.json").read_text())["visits"][0]["stop"]["lat"] == 60.01
    assert json.loads((other_folder / "route.json").read_text())["visits"][0]["stop"]["lat"] == 60.02


def test_cod105_duplicate_json_key_rejected(edit_fixture, edit_client):
    f = edit_fixture
    before = _run_bytes(f.folder)
    response = edit_client.post(f"/routes/{f.run_id}/edit", content=(
        '{"order":[1],"deleted":[],"coords":{"1":[60.01,30.01],"1":[60.02,30.02]},"version":0}'
    ), headers={"Content-Type": "application/json"})
    assert response.status_code == 400
    assert _run_bytes(f.folder) == before


def test_cod105_interrupted_publication_fails_closed(edit_fixture, edit_client):
    f = edit_fixture
    recovery = f.folder / ".edit-rollback-synthetic"
    recovery.mkdir()
    original = (f.folder / "route.json").read_bytes()
    (recovery / "route.json").write_bytes(original)
    assert edit_client.get(f"/routes/{f.run_id}").status_code == 503
    assert edit_client.get(f"/routes/{f.run_id}/itinerary").status_code == 503
    assert _post_edit(edit_client, f, scope="route").status_code == 503
    assert edit_client.post(f"/routes/{f.run_id}/done", json={"row": 1, "done": True}).status_code == 503
    assert edit_client.post(f"/routes/{f.run_id}/reset", data={"version": "0"}).status_code == 503
    assert edit_client.post(f"/routes/{f.run_id}/delete").status_code == 503
    assert (recovery / "route.json").read_bytes() == original
    assert (f.folder / "route.json").read_bytes() == original


def test_cod105_reset_publish_failure_preserves_edited_route(edit_fixture, edit_client, monkeypatch):
    f = edit_fixture
    _add_second_stop(f)
    assert edit_client.post(f"/routes/{f.run_id}/edit", json={
        "order": [2, 1], "deleted": [], "coords": {}, "version": 0,
    }).status_code == 200
    before = _run_bytes(f.folder)
    replace = route_edit.os.replace
    def fail(source, target):
        if Path(target) == f.folder / "route.json" and ".edit-stage-" in str(source):
            raise OSError("synthetic reset failure")
        return replace(source, target)
    monkeypatch.setattr(route_edit.os, "replace", fail)
    assert edit_client.post(f"/routes/{f.run_id}/reset", data={"version": "1"}).status_code == 400
    assert _run_bytes(f.folder) == before
