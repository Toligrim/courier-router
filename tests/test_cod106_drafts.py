"""COD-106 offline contracts: synthetic XLSX, real draft/HTTP/storage/policy/solver."""
from __future__ import annotations

import csv
import io
import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

from courier_router import cli, drafts, route_edit, web, yandex_maps
from courier_router.config import Config
from courier_router.domain import GeoPoint
from courier_router.errors import GeocodingError
from courier_router.geocode import YandexMapsGeocoder


PRIVATE = "кв. 9876"
OWNER = "synthetic-owner"
OTHER = "synthetic-other"
PASSWORD = "synthetic-password"


def workbook(count=6, *, changed=False, district="Учебная зона"):
    book = Workbook()
    for i in range(1, count + 1):
        book.active.append(["Доставка", 960000 + i, "", district,
                            f"Санкт-Петербург, ул Учебная, д {i}, {PRIVATE}",
                            "", "", "Бесплатно", "Изменение" if changed else ""])
    stream = io.BytesIO()
    book.save(stream)
    book.close()
    return stream.getvalue()


class FakeGeocoder:
    def __init__(self):
        self.calls = []
        self.failures = {}
        self.dictionary_version = None

    def geocode(self, address, district=""):
        row = int(address.split("д ")[-1].split(",")[0])
        self.calls.append(row)
        failure = self.failures.get(row)
        if isinstance(failure, BaseException):
            raise failure
        status = "strong_mismatch" if failure == "rejected" else "review" if failure == "review" else "verified"
        raw = {"_resolver": {"status": status, "reasons": ["house_mismatch"] if failure == "rejected" else ["house_match"],
                             "candidates": [{"value": "Синтетическая карточка", "lat": 60.0 + row / 1000, "lon": 30.0}]}}
        if failure == "oversized":
            raw["_resolver"]["candidates"] = [{"value": "x" * (drafts.MAX_RESULT_BYTES + 1)}]
        return GeoPoint(60.0 + row / 1000, 30.0, "stub", address, "house",
                        .65 if failure == "review" else .95, raw=raw)


class FakeRouter:
    def __init__(self):
        self.calls = []
        self.failure = None

    def matrix(self, coords):
        self.calls.append(tuple(coords))
        if self.failure:
            raise self.failure
        n = len(coords)
        return ([[0 if i == j else 60 for j in range(n)] for i in range(n)],
                [[0 if i == j else 1000 for j in range(n)] for i in range(n)])

    def geometry(self, coords):
        return list(coords)


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("COD-106 must not access the network")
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
    monkeypatch.setattr(yandex_maps, "lookup_batch", forbidden)
    cfg = Config(db_path=str(tmp_path / "cache.sqlite"), geocoder="stub",
                 llm_provider="none", depot_lat="60.0", depot_lon="30.0",
                 depot_address="Синтетическая база", yandex_crosscheck=False,
                 address_dictionary_dir="", solver_time_limit_sec=1,
                 region_min_lat=58.2, region_max_lat=61.7,
                 region_min_lon=26.5, region_max_lon=36.5)
    geo, router = FakeGeocoder(), FakeRouter()
    monkeypatch.setattr(web, "Config", lambda: cfg)
    monkeypatch.setattr(cli, "get_geocoder", lambda c: geo)
    monkeypatch.setattr(cli, "get_router", lambda c: router)
    monkeypatch.setattr(cli, "render_map", lambda path, *a, **k: path.write_bytes(b"synthetic png"))
    monkeypatch.setattr(web, "RUNS_ROOT", tmp_path / "runs")
    monkeypatch.setattr(web, "USERS_PATH", tmp_path / "users.json")
    monkeypatch.setenv("WEB_DRAFTS_ENABLED", "1")
    monkeypatch.setenv("WEB_HTTPS_ONLY", "1")
    web._save_users({u: web._hash_password(PASSWORD) for u in (OWNER, OTHER)})
    return SimpleNamespace(cfg=cfg, geo=geo, router=router, payload=workbook(),
                           root=web._user_runs_root(OWNER))


def login(client, owner=OWNER):
    response = client.post("/login", data={"username": owner, "password": PASSWORD},
                           follow_redirects=False)
    assert response.status_code == 303


@pytest.fixture
def client(scenario):
    with TestClient(web.create_app("synthetic-secret"), base_url="https://testserver") as client:
        login(client)
        yield client


def upload(client, payload, *, suffix=".xlsx", day="2026-01-01", depart="10:00", end="open"):
    return client.post("/routes", data={"day": day, "depart": depart, "end": end},
                       files={"table": ("synthetic" + suffix, payload)}, follow_redirects=False)


def create(client, scenario, payload=None, **kwargs):
    response = upload(client, scenario.payload if payload is None else payload, **kwargs)
    assert response.status_code == 303, response.status_code
    location = response.headers["location"]
    assert location.startswith("/routes/") and location.endswith("/draft")
    run_id = location.split("/")[2]
    return scenario.root / run_id


def action(client, folder, operation, revision):
    return client.post(f"/routes/{folder.name}/draft/{operation}",
                       data={"revision": str(revision)}, follow_redirects=False)


def state(folder):
    return json.loads((folder / "draft.json").read_text(encoding="utf-8"))


def assert_not_published(folder):
    for name in ("route.json", "route.png", "itinerary.txt"):
        assert not (folder / name).exists()


def test_cod106_one_conflict_keeps_all_six_orders(scenario, client):
    s = scenario
    s.geo.failures[2] = "rejected"
    folder = create(client, s)
    parsed = state(folder)
    assert parsed["state"] == "parsed" and parsed["total"] == 6
    assert s.geo.calls == [] and s.router.calls == []
    assert (folder / "input.xlsx").read_bytes() == s.payload
    assert action(client, folder, "finalize", 0).status_code == 409
    assert action(client, folder, "geocode", 0).status_code == 303
    checked = state(folder)
    assert checked["state"] == "needs_review"
    assert checked["revision"] == 1
    assert checked["source"] == parsed["source"]
    assert checked["source_digest"] == parsed["source_digest"]
    assert [r["status"] for r in checked["rows"]] == ["accepted", "rejected"] + ["accepted"] * 4
    assert "strong_mismatch" in checked["rows"][1]["reason_codes"]
    assert checked["rows"][1]["geo"]["raw"]["_resolver"]["candidates"]
    assert s.geo.calls == [1, 2, 3, 4, 5, 6]
    assert action(client, folder, "finalize", 1).status_code == 409
    assert s.router.calls == []
    assert_not_published(folder)
    diagnostic = json.loads((folder / "geocoding-diagnostics.json").read_text())
    assert diagnostic["complete"] is True
    assert [r["source_row"] for r in diagnostic["stops"]] == list(range(1, 7))
    assert PRIVATE not in (folder / "geocoding-diagnostics.json").read_text()
    assert (folder / "draft.json").stat().st_mode & 0o777 == 0o600
    page = client.get(f"/routes/{folder.name}/draft")
    assert page.status_code == 200 and "Всего заказов: 6" in page.text
    assert "Не допущено: 1" in page.text
    assert "Рассчитать маршрут" not in page.text
    assert "Мои черновики" in client.get("/").text


def test_cod106_multiple_issues_continue_and_retry_only_search_failures(scenario, client):
    s = scenario
    s.geo.failures = {2: "review", 3: "rejected",
                      4: GeocodingError("timeout", PRIVATE),
                      5: GeocodingError("not_found", PRIVATE)}
    folder = create(client, s)
    assert action(client, folder, "geocode", 0).status_code == 303
    first = state(folder)
    assert [r["status"] for r in first["rows"]] == [
        "accepted", "review", "rejected", "technical_error", "not_found", "accepted"]
    assert "timeout" in first["rows"][3]["reason_codes"]
    assert "not_found" in first["rows"][4]["reason_codes"]
    assert first["rows"][1]["geo"]["raw"]["_resolver"]["candidates"]
    assert action(client, folder, "geocode", 0).status_code == 303
    assert s.geo.calls == list(range(1, 7))  # replay did not retry failures
    s.geo.failures.clear()
    assert action(client, folder, "geocode", 1).status_code == 303
    second = state(folder)
    assert s.geo.calls == list(range(1, 7)) + [4, 5]
    assert second["rows"][:3] == first["rows"][:3]
    assert second["rows"][5] == first["rows"][5]
    assert [r["status"] for r in second["rows"]] == [
        "accepted", "review", "rejected", "accepted", "accepted", "accepted"]
    assert second["state"] == "needs_review" and not second["retryable"]
    assert action(client, folder, "finalize", 2).status_code == 409
    assert s.router.calls == []


def test_cod106_partial_timeout_reload_routing_retry_and_idempotent_submit(scenario, client):
    s = scenario
    s.geo.failures[3] = GeocodingError("timeout", PRIVATE)
    folder = create(client, s)
    original = state(folder)["source"]
    duplicate = create(client, s)
    assert duplicate == folder and state(folder)["revision"] == 0
    assert action(client, folder, "geocode", 0).status_code == 303
    assert s.geo.calls == list(range(1, 7))
    assert state(folder)["state"] == "needs_review"
    s.geo.failures.clear()
    # New app/client, same persisted files; no session-only draft state.
    with TestClient(web.create_app("another-secret"), base_url="https://testserver") as reloaded:
        login(reloaded)
        page = reloaded.get(f"/routes/{folder.name}/draft")
        assert "Всего заказов: 6" in page.text and 'name="revision" value="1"' in page.text
        assert action(reloaded, folder, "geocode", 1).status_code == 303
        assert s.geo.calls == list(range(1, 7)) + [3]
        ready = state(folder)
        assert ready["state"] == "ready" and ready["source"] == original
        assert_not_published(folder)
        s.router.failure = httpx.ConnectError("synthetic timeout")
        assert action(reloaded, folder, "finalize", 2).status_code == 303
        failed = state(folder)
        assert failed["state"] == "failed" and failed["phase"] == "routing" and failed["retryable"]
        assert failed["rows"] == ready["rows"] and failed["source"] == original
        assert_not_published(folder)
        s.router.failure = None
        assert action(reloaded, folder, "finalize", 2).status_code == 303  # old revision replay
        assert len(s.router.calls) == 1
        result = action(reloaded, folder, "finalize", 3)
        assert result.status_code == 303 and result.headers["location"] == f"/routes/{folder.name}"
        completed = state(folder)
        assert completed["state"] == "completed" and completed["revision"] == 4
        assert completed["source"] == original and completed["rows"] == ready["rows"]
        route = json.loads((folder / "route.json").read_text())
        assert sorted(v["stop"]["order_no"] for v in route["visits"]) == list(range(960001, 960007))
        assert len(s.router.calls) == 2 and all(len(points) == 7 for points in s.router.calls)
        assert s.geo.calls == list(range(1, 7)) + [3]
        assert action(reloaded, folder, "finalize", 3).status_code == 303
        assert len(s.router.calls) == 2
        assert (folder / "route.png").is_file() and (folder / "itinerary.txt").is_file()
        assert reloaded.get(f"/routes/{folder.name}").status_code == 200
        assert create(reloaded, s) == folder
        assert state(folder)["revision"] == 4


def test_cod106_interrupted_geocode_resumes_from_row_checkpoints(scenario, client):
    s = scenario
    folder = create(client, s)
    class Interrupted(BaseException):
        pass
    s.geo.failures[3] = Interrupted()
    with pytest.raises(Interrupted):
        drafts.geocode_draft(s.cfg, folder, OWNER, 0)
    interrupted = state(folder)
    assert interrupted["state"] == "geocoding" and interrupted["revision"] == 1
    assert [r["status"] for r in interrupted["rows"]] == ["accepted", "accepted"] + ["pending"] * 4
    assert s.geo.calls == [1, 2, 3]
    s.geo.failures.clear()
    assert action(client, folder, "geocode", 1).status_code == 303
    assert state(folder)["state"] == "ready"
    assert s.geo.calls == [1, 2, 3, 3, 4, 5, 6]
    assert s.router.calls == []


def test_cod106_last_checkpoint_recovers_without_provider(scenario, client):
    folder = create(client, scenario)
    assert action(client, folder, "geocode", 0).status_code == 303
    saved = state(folder)
    saved["state"] = "geocoding"
    drafts._save(folder, saved)
    assert action(client, folder, "geocode", 1).status_code == 303
    assert state(folder)["state"] == "ready"
    assert scenario.geo.calls == list(range(1, 7))


def test_cod106_parallel_replayed_revision_executes_once(scenario, client):
    folder = create(client, scenario)
    barrier = threading.Barrier(2)
    def worker():
        barrier.wait(timeout=5)
        return drafts.geocode_draft(scenario.cfg, folder, OWNER, 0)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(worker), pool.submit(worker)
        assert a.result(timeout=15)["state"] == b.result(timeout=15)["state"] == "ready"
    assert scenario.geo.calls == list(range(1, 7))
    assert state(folder)["revision"] == 1


@pytest.mark.parametrize("failure", ["geometry", "render", "incomplete_solution", "duplicate_solution", "publish"])
def test_cod106_routing_failure_never_publishes_partial_route(scenario, client, monkeypatch, failure):
    folder = create(client, scenario)
    assert action(client, folder, "geocode", 0).status_code == 303
    ready = state(folder)
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic route failure")
    if failure == "geometry":
        monkeypatch.setattr(scenario.router, "geometry", fail)
    elif failure == "render":
        def partial(path, *args, **kwargs):
            path.write_bytes(b"partial image")
            fail()
        monkeypatch.setattr(cli, "render_map", partial)
    elif failure == "publish":
        replace_file = route_edit.os.replace
        def fail_publish(source, target):
            if Path(target) == folder / "route.json" and ".draft-route-" in str(source):
                fail()
            return replace_file(source, target)
        monkeypatch.setattr(route_edit.os, "replace", fail_publish)
    else:
        indices = [] if failure == "incomplete_solution" else [0, 0, 2, 3, 4, 5]
        monkeypatch.setattr(cli, "solve_single_vehicle",
                            lambda *a, **k: SimpleNamespace(feasible=True, visits=[
                                SimpleNamespace(stop_index=i) for i in indices]))
    assert action(client, folder, "finalize", 1).status_code == 303
    saved = state(folder)
    assert saved["state"] == "failed" and saved["phase"] == "routing"
    assert saved["rows"] == ready["rows"] and saved["source"] == ready["source"]
    assert_not_published(folder)
    assert not list(folder.glob(".draft-route-*"))
    assert not list(folder.glob(".edit-rollback-*"))


def test_cod106_cross_user_and_client_decision_injection_blocked(scenario, client):
    folder = create(client, scenario)
    before = (folder / "draft.json").read_bytes()
    response = client.post(f"/routes/{folder.name}/draft/finalize",
                           data={"revision": "0", "status": "accepted"})
    assert response.status_code == 400
    assert action(client, folder, "finalize", 0).status_code == 409
    assert action(client, folder, "geocode", 999).status_code == 409
    with TestClient(web.create_app("other-secret"), base_url="https://testserver") as other:
        login(other, OTHER)
        assert "Мои черновики" not in other.get("/").text
        assert other.get(f"/routes/{folder.name}/draft").status_code == 404
        assert action(other, folder, "geocode", 0).status_code == 404
        assert action(other, folder, "finalize", 0).status_code == 404
        assert other.get(f"/routes/{folder.name}").status_code == 404
        assert other.post(f"/routes/{folder.name}/delete", follow_redirects=False).status_code == 303
    assert (folder / "draft.json").read_bytes() == before
    assert scenario.geo.calls == [] and scenario.router.calls == []


def test_cod106_policy_changes_or_source_corruption_block_routing(scenario, client, monkeypatch):
    folder = create(client, scenario)
    assert action(client, folder, "geocode", 0).status_code == 303
    original = (folder / "draft.json").read_bytes()
    monkeypatch.setattr(web, "Config", lambda: replace(scenario.cfg, region_min_lat=59.9))
    assert action(client, folder, "finalize", 1).status_code == 409
    assert (folder / "draft.json").read_bytes() == original
    monkeypatch.setattr(web, "Config", lambda: scenario.cfg)
    corrupted = state(folder)
    corrupted["source"][0]["order_no"] += 1
    drafts._save(folder, corrupted)
    assert action(client, folder, "finalize", 1).status_code == 409
    assert scenario.router.calls == []
    assert_not_published(folder)


def test_cod106_expiry_cleanup_and_completed_retention(scenario, client):
    folder = create(client, scenario)
    expired = state(folder)
    expired["expires_at"] = time.time() - 1
    drafts._save(folder, expired)
    assert client.get(f"/routes/{folder.name}/draft").status_code == 410
    assert action(client, folder, "geocode", 0).status_code == 410
    new_folder = create(client, scenario)
    assert new_folder != folder and state(new_folder)["expires_at"] > time.time()
    assert not folder.exists()
    assert action(client, folder, "geocode", 0).status_code == 404
    folder = new_folder
    assert action(client, folder, "geocode", 0).status_code == 303
    assert action(client, folder, "finalize", 1).status_code == 303
    completed = state(folder)
    completed["expires_at"] = time.time() - 1
    drafts._save(folder, completed)
    other = create(client, scenario, workbook(changed=True))
    assert other != folder
    assert state(folder)["state"] == "completed"
    assert client.get(f"/routes/{folder.name}").status_code == 200


def test_cod106_quota_deduplicates_before_rejecting_new_upload(scenario, client, monkeypatch):
    monkeypatch.setattr(drafts, "MAX_ACTIVE_DRAFTS", 1)
    first = create(client, scenario)
    assert create(client, scenario) == first
    assert upload(client, workbook(changed=True)).status_code == 413
    assert len(list(scenario.root.glob("*/draft.json"))) == 1


@pytest.mark.parametrize("kind", ["bad_xlsx", "stop_limit", "pdf_failure"])
def test_cod106_import_failure_preserves_original_without_partial_rows(scenario, client, monkeypatch, kind):
    suffix = ".xlsx"
    if kind == "bad_xlsx":
        payload = b"not an xlsx"
    elif kind == "stop_limit":
        payload = scenario.payload
        monkeypatch.setattr(drafts, "MAX_STOPS", 5)
    else:
        suffix, payload = ".pdf", b"%PDF-synthetic"
        def fail(*args):
            raise ValueError(PRIVATE)
        monkeypatch.setattr(cli, "convert_pdf_to_xlsx", fail)
    folder = create(client, scenario, payload, suffix=suffix)
    saved = state(folder)
    assert saved["state"] == "failed" and saved["phase"] == "parse" and not saved["retryable"]
    assert saved["source"] == [] and saved["rows"] == []
    assert (folder / ("input" + suffix)).read_bytes() == payload
    page = client.get(f"/routes/{folder.name}/draft")
    assert "Число заказов не установлено" in page.text
    assert action(client, folder, "finalize", 0).status_code == 409
    assert scenario.geo.calls == [] and scenario.router.calls == []


def test_cod106_pdf_conversion_retains_both_files(scenario, client, monkeypatch):
    def convert(source, output):
        assert source.read_bytes() == b"%PDF-synthetic"
        output.write_bytes(scenario.payload)
        return output, []
    monkeypatch.setattr(cli, "convert_pdf_to_xlsx", convert)
    folder = create(client, scenario, b"%PDF-synthetic", suffix=".pdf")
    assert (folder / "input.pdf").read_bytes() == b"%PDF-synthetic"
    assert (folder / "input.xlsx").read_bytes() == scenario.payload
    assert state(folder)["total"] == 6


def test_cod106_oversized_provider_evidence_fails_closed(scenario, client):
    scenario.geo.failures[2] = "oversized"
    folder = create(client, scenario)
    assert action(client, folder, "geocode", 0).status_code == 303
    row = state(folder)["rows"][1]
    assert row["status"] == "technical_error" and row["reason_codes"] == ["extraction"]
    assert "geo" not in row
    assert action(client, folder, "finalize", 1).status_code == 409
    assert scenario.router.calls == []


def test_cod106_default_flag_keeps_legacy_upload_path(scenario, client, monkeypatch):
    monkeypatch.delenv("WEB_DRAFTS_ENABLED", raising=False)
    calls = []
    monkeypatch.setattr(web, "cmd_plan", lambda args: calls.append(args))
    response = upload(client, scenario.payload)
    assert response.status_code == 303 and not response.headers["location"].endswith("/draft")
    assert len(calls) == 1 and calls[0].alias_owner == OWNER
    assert not list(scenario.root.glob("*/draft.json"))
    assert client.get(response.headers["location"] + "/draft").status_code == 404


def test_cod106_database_open_failure_preserves_pending_rows(scenario, client, monkeypatch):
    folder = create(client, scenario)
    Path(scenario.cfg.db_path).write_bytes(b"invalid sqlite header")
    assert action(client, folder, "geocode", 0).status_code == 303
    saved = state(folder)
    assert saved["state"] == "failed" and saved["phase"] == "geocode" and saved["retryable"]
    assert all(r["status"] == "pending" for r in saved["rows"])
    assert scenario.geo.calls == []
    Path(scenario.cfg.db_path).unlink()
    assert action(client, folder, "geocode", 1).status_code == 303
    assert state(folder)["state"] == "ready"


@pytest.mark.parametrize("bad,reason", [(float("nan"), "invalid_coordinates"), (55.75, "outside_expected_area")])
def test_cod106_invalid_coordinate_never_reaches_matrix(scenario, client, monkeypatch, bad, reason):
    original = scenario.geo.geocode
    def geocode(address, district=""):
        point = original(address, district)
        if scenario.geo.calls[-1] == 2:
            point.lat = bad
        return point
    monkeypatch.setattr(scenario.geo, "geocode", geocode)
    folder = create(client, scenario)
    assert action(client, folder, "geocode", 0).status_code == 303
    saved = state(folder)
    assert saved["rows"][1]["status"] == "rejected"
    assert reason in saved["rows"][1]["reason_codes"]
    assert saved["rows"][5]["status"] == "accepted"
    assert action(client, folder, "finalize", 1).status_code == 409
    assert scenario.router.calls == []


def test_cod106_yandex_prefetch_error_does_not_abort_later_rows(scenario, client, monkeypatch):
    cfg = replace(scenario.cfg, geocoder="yandex")
    monkeypatch.setattr(web, "Config", lambda: cfg)
    monkeypatch.setattr(cli, "get_geocoder", lambda c: YandexMapsGeocoder())
    calls = []
    failing = {2}
    def lookup(jobs):
        result = {}
        for key, query, _ in jobs:
            assert PRIVATE not in query and "9876" not in query
            row = next(i for i in range(1, 7) if f"д {i}" in query)
            calls.append(row)
            if row in failing:
                # A batch-level failure before the legacy per-stop try block.
                raise GeocodingError("timeout", PRIVATE)
            result[key] = yandex_maps.YResult(
                60.0 + row / 1000, 30.0, f"Учебная улица, {row}", "Санкт-Петербург",
                "https://example.invalid/synthetic-card", True)
        return result
    monkeypatch.setattr(yandex_maps, "lookup_batch", lookup)
    folder = create(client, scenario, workbook(district=""))
    assert action(client, folder, "geocode", 0).status_code == 303
    checked = state(folder)
    assert checked["rows"][1]["status"] == "technical_error"
    assert "timeout" in checked["rows"][1]["reason_codes"]
    assert checked["rows"][5]["status"] == "accepted"
    assert calls == list(range(1, 7))
    failing.clear()
    assert action(client, folder, "geocode", 1).status_code == 303
    assert state(folder)["state"] == "ready"
    assert calls == list(range(1, 7)) + [2]


def test_cod106_dictionary_change_blocks_mixed_resolution_context(scenario, client):
    scenario.geo.dictionary_version = "synthetic-a"
    scenario.geo.failures[2] = GeocodingError("timeout", PRIVATE)
    folder = create(client, scenario)
    assert action(client, folder, "geocode", 0).status_code == 303
    original = state(folder)["rows"]
    scenario.geo.dictionary_version = "synthetic-b"
    scenario.geo.failures.clear()
    assert action(client, folder, "geocode", 1).status_code == 409
    saved = state(folder)
    assert saved["state"] == "failed" and not saved["retryable"]
    assert saved["rows"] == original
    assert saved["reason_codes"] == ["policy_stale_confirmation"]
    assert scenario.geo.calls == list(range(1, 7))
    assert action(client, folder, "finalize", 2).status_code == 409


def test_cod106_recovery_marker_blocks_read_and_retry(scenario, client):
    folder = create(client, scenario)
    assert action(client, folder, "geocode", 0).status_code == 303
    recovery = folder / ".edit-rollback-synthetic"
    recovery.mkdir()
    original = (folder / "draft.json").read_bytes()
    (recovery / "draft.json").write_bytes(original)
    assert client.get(f"/routes/{folder.name}/draft").status_code == 503
    assert action(client, folder, "finalize", 1).status_code == 503
    assert client.post(f"/routes/{folder.name}/delete", follow_redirects=False).status_code == 503
    assert (recovery / "draft.json").read_bytes() == original
    assert (folder / "draft.json").read_bytes() == original
    assert scenario.router.calls == []


def test_cod106_concurrent_upload_same_fingerprint_creates_one_run(scenario):
    barrier = threading.Barrier(2)
    def worker():
        barrier.wait(timeout=5)
        return drafts.create_draft(scenario.cfg, scenario.root, OWNER, scenario.payload,
                                   ".xlsx", "synthetic.xlsx", "2026-01-01", "10:00", "open")
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(worker), pool.submit(worker)
        assert a.result(timeout=15) == b.result(timeout=15)
    assert len(list(scenario.root.glob("*/draft.json"))) == 1


def test_cod106_identical_upload_by_other_account_is_private(scenario, client):
    folder = create(client, scenario)
    with TestClient(web.create_app("other-secret"), base_url="https://testserver") as other:
        login(other, OTHER)
        result = upload(other, scenario.payload)
        assert result.status_code == 303
        other_id = result.headers["location"].split("/")[2]
        assert other_id != folder.name
        assert other.get(f"/routes/{folder.name}/draft").status_code == 404
        assert client.get(f"/routes/{other_id}/draft").status_code == 404
        assert state(web._user_runs_root(OTHER) / other_id)["owner"] == OTHER
    assert state(folder)["owner"] == OWNER


@pytest.mark.parametrize("params", [{"day": "bad"}, {"depart": "25:00"}, {"end": "invalid"}])
def test_cod106_invalid_parameters_rejected_before_creation(scenario, client, params):
    assert upload(client, scenario.payload, **params).status_code == 400
    assert not list(scenario.root.glob("*/draft.json"))
    assert scenario.geo.calls == [] and scenario.router.calls == []


def test_cod106_upload_size_limit(scenario, client, monkeypatch):
    monkeypatch.setattr(drafts, "MAX_UPLOAD_BYTES", 1)
    assert upload(client, scenario.payload).status_code == 413
    assert not list(scenario.root.glob("*/draft.json"))


def test_cod106_csv_import_preserves_every_row(scenario, client):
    stream = io.StringIO()
    writer = csv.writer(stream, delimiter=";", quoting=csv.QUOTE_ALL)
    for i in range(1, 7):
        writer.writerow(["Доставка", 960000 + i, "", "", f"Санкт-Петербург, ул Учебная, д {i}, {PRIVATE}",
                         "", "", "Бесплатно", ""])
    payload = stream.getvalue().encode("utf-8")
    folder = create(client, scenario, payload, suffix=".csv")
    assert (folder / "input.csv").read_bytes() == payload
    assert state(folder)["total"] == 6
    assert action(client, folder, "geocode", 0).status_code == 303
    saved = state(folder)
    assert saved["state"] == "ready"
    assert [r["order_no"] for r in saved["source"]] == list(range(960001, 960007))
