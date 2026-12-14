"""COD-108: real HTTP, persistence, route policy and solver; synthetic providers only."""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from courier_router import draft_review, drafts, web
from courier_router.errors import GeocodingError
from courier_router.route_policy import RoutePolicy

from test_cod106_drafts import (OTHER, OWNER, PRIVATE, action, assert_not_published,
                                 client, create, login, scenario, state)
from test_cod107_review import Markup, preview, reviewed, url


def proposed(client, folder, row, **fields):
    response = preview(client, folder, row, **fields)
    assert response.status_code == 200
    markup = Markup(response.text)
    result = {"revision": fields["revision"], "action": fields["action"]}
    for name in ("token", "lat", "lon") if fields["action"] == "manual" else ("token", "address"):
        values = markup.find("input", name=name, type="hidden")
        assert len(values) == 1, (name, values)
        result[name] = values[0]["value"]
    assert markup.find("form", action=url(folder, row) + "/save", method="post")
    return result, response


def save(client, folder, row, fields):
    return client.post(url(folder, row) + "/save", data=fields, follow_redirects=False)


def manual(client, folder, row, revision, lat="60.11", lon="30.11"):
    return proposed(client, folder, row, revision=str(revision), action="manual", lat=lat, lon=lon)[0]


def corrected(client, folder, row, revision, house=12):
    return proposed(client, folder, row, revision=str(revision), action="address",
                    address=f"Санкт-Петербург, ул Учебная, д {house}, кв 54321, подъезд 3")


def alias_counts(cfg):
    with sqlite3.connect(cfg.db_path) as db:
        return tuple(db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
                     for table in ("address_aliases", "personal_address_aliases"))


def cache_snapshot(cfg):
    with sqlite3.connect(cfg.db_path) as db:
        return db.execute("SELECT * FROM geocode_cache ORDER BY cache_key").fetchall()


def test_cod108_xlsx_review_route_and_routing_retry(scenario, client):
    scenario.geo.failures = {2: "review", 3: "rejected"}
    folder = create(client, scenario)
    assert action(client, folder, "geocode", 0).status_code == 303
    initial = state(folder)
    original = (folder / "input.xlsx").read_bytes()
    assert action(client, folder, "finalize", 1).status_code == 409
    before = (folder / "draft.json").read_bytes()
    fields, response = corrected(client, folder, 2, 1)
    assert "54321" not in response.text and "подъезд 3" not in response.text
    assert (folder / "draft.json").read_bytes() == before
    assert scenario.geo.calls == list(range(1, 7))
    assert save(client, folder, 2, fields).status_code == 303
    first = state(folder)
    assert first["revision"] == 2 and first["rows"][1]["status"] == "accepted"
    row = first["rows"][1]
    assert row["review_original"] == initial["rows"][1]
    assert row["review_history"][0]["actor"] == OWNER
    assert row["review_history"][0]["scope"] == "run"
    assert row["review_history"][0]["reason"] == "corrected_address"
    assert row["report"]["raw"] == fields["address"]
    assert "54321" not in fields["address"]
    assert scenario.geo.calls == list(range(1, 7)) + [12]
    assert action(client, folder, "finalize", 2).status_code == 409
    assert save(client, folder, 2, fields).status_code == 303
    assert state(folder) == first
    point = manual(client, folder, 3, 2)
    assert save(client, folder, 3, point).status_code == 303
    ready = state(folder)
    assert ready["state"] == "ready" and ready["revision"] == 3
    assert ready["source"] == initial["source"]
    assert ready["source_digest"] == initial["source_digest"]
    assert ready["rows"][2]["review_original"] == initial["rows"][2]
    assert ready["rows"][2]["geo"]["provider"] == "manual"
    assert ready["rows"][2]["geo"]["precision"] == "unknown"
    assert ready["rows"][2]["geo"]["confidence"] == 0
    assert ready["rows"][2]["reason_codes"] == ["policy_manual_point"]
    assert alias_counts(scenario.cfg) == (0, 0)
    assert (folder / "input.xlsx").read_bytes() == original
    assert_not_published(folder)
    assert scenario.router.calls == []
    scenario.router.failure = httpx.ConnectError("synthetic routing outage")
    assert action(client, folder, "finalize", 3).status_code == 303
    failed = state(folder)
    assert failed["phase"] == "routing" and failed["state"] == "failed"
    assert failed["rows"] == ready["rows"]
    assert_not_published(folder)
    scenario.router.failure = None
    with TestClient(web.create_app("another-secret"), base_url="https://testserver") as reloaded:
        login(reloaded)
        assert action(reloaded, folder, "finalize", 4).status_code == 303
    completed = state(folder)
    assert completed["state"] == "completed" and completed["revision"] == 5
    assert completed["rows"] == ready["rows"] and completed["source"] == initial["source"]
    route = json.loads((folder / "route.json").read_text())
    by_row = {visit["stop"]["source_row"]: visit["stop"] for visit in route["visits"]}
    assert sorted(by_row) == list(range(1, 7))
    assert by_row[2]["address_raw"] == initial["source"][1]["address_raw"]
    assert by_row[2]["address_normalized"] == fields["address"]
    assert by_row[3]["geocoder"] == "manual"
    assert (by_row[3]["lat"], by_row[3]["lon"]) == (60.11, 30.11)
    assert draft_review.MANUAL_NOTE in by_row[3]["warnings"]
    assert len(scenario.router.calls) == 2
    assert all(len(points) == 7 for points in scenario.router.calls)
    assert all((60.11, 30.11) in points for points in scenario.router.calls)
    assert scenario.geo.calls == list(range(1, 7)) + [12]
    assert alias_counts(scenario.cfg) == (0, 0)
    assert save(client, folder, 3, point).status_code == 303
    assert state(folder) == completed


@pytest.mark.parametrize("row_id", [2, 3, 4, 5])
def test_cod108_manual_is_explicit_local_and_preserves_every_other_row(scenario, client, reviewed, row_id):
    before = state(reviewed)
    aliases_before = alias_counts(scenario.cfg)
    cache_before = cache_snapshot(scenario.cfg)
    fields = manual(client, reviewed, row_id, 1)
    assert state(reviewed) == before
    assert save(client, reviewed, row_id, fields).status_code == 303
    after = state(reviewed)
    row = after["rows"][row_id - 1]
    assert row["status"] == "accepted"
    assert row["review_original"] == before["rows"][row_id - 1]
    assert row["review_history"][0]["previous_status"] == before["rows"][row_id - 1]["status"]
    assert row["review_history"][0]["reason"] == "policy_manual_point"
    assert row["review_history"][0]["payload"] == {"lat": 60.11, "lon": 30.11}
    assert row["review_history"][0]["revision"] == 1
    assert row["review_history"][0]["at"] >= before["created_at"]
    assert after["source"] == before["source"] and after["total"] == 6
    assert all(a == b for i, (a, b) in enumerate(zip(after["rows"], before["rows"]), 1) if i != row_id)
    assert scenario.geo.calls == list(range(1, 7))
    assert alias_counts(scenario.cfg) == aliases_before
    assert cache_snapshot(scenario.cfg) == cache_before
    assert scenario.router.calls == []
    detail = client.get(url(reviewed, row_id))
    assert draft_review.MANUAL_NOTE in detail.text and "Первоначальный результат поиска" in detail.text
    assert not Markup(detail.text).find("form")
    assert action(client, reviewed, "finalize", 2).status_code == 409


@pytest.mark.parametrize("failure,expected", [("review", "review"), ("rejected", "rejected"),
                                            (GeocodingError("timeout", "synthetic"), "technical_error")])
def test_cod108_corrected_search_is_not_a_blanket_admission(scenario, client, reviewed, failure, expected):
    scenario.geo.failures[12] = failure
    before = state(reviewed)
    fields, _ = corrected(client, reviewed, 3, 1)
    assert save(client, reviewed, 3, fields).status_code == 303
    after = state(reviewed)
    assert after["state"] == "needs_review"
    assert after["rows"][2]["status"] == expected
    assert after["rows"][2]["review_original"] == before["rows"][2]
    assert after["source"] == before["source"]
    assert scenario.geo.calls == list(range(1, 7)) + [12]
    assert action(client, reviewed, "finalize", 2).status_code == 409
    assert scenario.router.calls == []


def test_cod108_retry_uses_corrected_query_and_preserves_audit(scenario, client):
    scenario.geo.failures = {3: "rejected", 12: GeocodingError("timeout", "synthetic")}
    folder = create(client, scenario)
    assert action(client, folder, "geocode", 0).status_code == 303
    fields, _ = corrected(client, folder, 3, 1)
    assert save(client, folder, 3, fields).status_code == 303
    failed = state(folder)
    assert failed["rows"][2]["status"] == "technical_error"
    assert save(client, folder, 3, fields).status_code == 303
    assert state(folder) == failed
    scenario.geo.failures.clear()
    assert action(client, folder, "geocode", 2).status_code == 303
    ready = state(folder)
    assert ready["state"] == "ready"
    assert ready["rows"][2]["report"]["raw"] == fields["address"]
    assert ready["rows"][2]["review_history"] == failed["rows"][2]["review_history"]
    assert ready["rows"][2]["review_original"] == failed["rows"][2]["review_original"]
    assert scenario.geo.calls == list(range(1, 7)) + [12, 12]
    assert ready["source"] == failed["source"]


def test_cod108_second_action_and_exact_old_replay(scenario, client, reviewed):
    scenario.geo.failures[12] = "rejected"
    fields, _ = corrected(client, reviewed, 3, 1)
    assert save(client, reviewed, 3, fields).status_code == 303
    after_address = state(reviewed)
    point = manual(client, reviewed, 3, 2)
    assert save(client, reviewed, 3, point).status_code == 303
    current = state(reviewed)
    assert len(current["rows"][2]["review_history"]) == 2
    assert current["rows"][2]["geo"]["normalized_address"] == fields["address"]
    assert current["rows"][2]["review_original"] == after_address["rows"][2]["review_original"]
    assert save(client, reviewed, 3, fields).status_code == 303
    assert save(client, reviewed, 3, point).status_code == 303
    assert state(reviewed) == current
    assert scenario.geo.calls == list(range(1, 7)) + [12]


def test_cod108_stale_other_action_rejected_without_mutation(client, reviewed):
    first = manual(client, reviewed, 3, 1)
    stale = manual(client, reviewed, 2, 1)
    other = manual(client, reviewed, 3, 1, lat="60.2")
    assert save(client, reviewed, 3, first).status_code == 303
    current = state(reviewed)
    assert save(client, reviewed, 2, stale).status_code == 409
    assert save(client, reviewed, 3, other).status_code == 409
    assert state(reviewed) == current


@pytest.mark.parametrize("change,status", [
    ({"lat": "60.2"}, 403), ({"lon": "99"}, 403), ({"revision": "2"}, 403),
    ({"token": "0" * 64}, 403), ({"action": "candidate"}, 422),
    ({"action": "confirm_details"}, 422), ({"pin_scope": "global"}, 422),
    ({"status": "accepted"}, 422), ({"lat": "nan"}, 403),
])
def test_cod108_tamper_and_legacy_bypass_fail_closed(scenario, client, reviewed, change, status):
    fields = manual(client, reviewed, 3, 1)
    before = (reviewed / "draft.json").read_bytes()
    assert save(client, reviewed, 3, dict(fields, **change)).status_code == status
    assert (reviewed / "draft.json").read_bytes() == before
    assert scenario.geo.calls == list(range(1, 7)) and scenario.router.calls == []


def test_cod108_preview_candidate_cannot_be_saved(client, reviewed):
    response = preview(client, reviewed, 3, revision="1", action="candidate", candidate="0")
    assert response.status_code == 200
    assert not Markup(response.text).find("input", name="token")
    assert save(client, reviewed, 3, {"revision": "1", "action": "candidate", "candidate": "0",
                                      "token": "0" * 64}).status_code == 422


def test_cod108_owner_row_run_and_expiry_binding(scenario, client, reviewed):
    fields = manual(client, reviewed, 3, 1)
    before = (reviewed / "draft.json").read_bytes()
    assert save(client, reviewed, 2, fields).status_code == 403
    second = create(client, scenario, day="2026-01-02")
    assert action(client, second, "geocode", 0).status_code == 303
    assert save(client, second, 3, fields).status_code == 403
    with TestClient(web.create_app("synthetic-secret"), base_url="https://testserver") as other:
        assert save(other, reviewed, 3, fields).status_code == 401
        login(other, OTHER)
        assert save(other, reviewed, 3, fields).status_code == 404
    assert (reviewed / "draft.json").read_bytes() == before
    expired = state(reviewed)
    expired["expires_at"] = time.time() - 1
    drafts._save(reviewed, expired)
    assert save(client, reviewed, 3, fields).status_code == 410
    assert state(reviewed) == expired


def test_cod108_policy_change_blocks_saved_proposal(scenario, client, reviewed, monkeypatch):
    fields = manual(client, reviewed, 3, 1)
    before = state(reviewed)
    monkeypatch.setattr(web, "Config", lambda: replace(scenario.cfg, region_max_lat=61.6))
    assert save(client, reviewed, 3, fields).status_code == 409
    assert state(reviewed) == before


def test_cod108_dictionary_change_blocks_corrected_search(scenario, client, reviewed):
    fields, _ = corrected(client, reviewed, 3, 1)
    before = state(reviewed)
    scenario.geo.dictionary_version = "20261206"
    assert save(client, reviewed, 3, fields).status_code == 409
    assert state(reviewed) == before
    assert scenario.geo.calls == list(range(1, 7))


@pytest.mark.parametrize("bad", ["geo", "actor", "source_digest", "original", "scope", "history"])
def test_cod108_corrupt_manual_evidence_cannot_reach_matrix(scenario, client, bad):
    scenario.geo.failures = {3: "rejected"}
    folder = create(client, scenario)
    assert action(client, folder, "geocode", 0).status_code == 303
    fields = manual(client, folder, 3, 1)
    assert save(client, folder, 3, fields).status_code == 303
    saved = state(folder)
    row = saved["rows"][2]
    if bad == "geo":
        row["geo"]["lat"] = 60.3
    elif bad == "original":
        row["review_original"]["attempts"] += 1
    elif bad == "history":
        del row["review_history"]
    else:
        row["review_history"][0][bad] = "forged"
    drafts._save(folder, saved)
    assert action(client, folder, "finalize", 2).status_code == 409
    assert scenario.router.calls == []
    assert_not_published(folder)


def test_cod108_corrupt_corrected_query_binding_blocks_route(scenario, client):
    scenario.geo.failures = {3: "rejected"}
    folder = create(client, scenario)
    assert action(client, folder, "geocode", 0).status_code == 303
    fields, _ = corrected(client, folder, 3, 1)
    assert save(client, folder, 3, fields).status_code == 303
    saved = state(folder)
    saved["rows"][2]["report"]["raw"] = "different address"
    drafts._save(folder, saved)
    assert action(client, folder, "finalize", 2).status_code == 409
    assert scenario.router.calls == []


@pytest.mark.parametrize("lat,lon", [("nan", "30"), ("inf", "30"), ("55", "30"), ("60", "99"), ("1e2", "30")])
def test_cod108_worker_revalidates_coordinates_even_without_http(scenario, client, reviewed, lat, lon):
    before = state(reviewed)
    with pytest.raises(ValueError):
        drafts.apply_review(scenario.cfg, reviewed, OWNER, 1, 3, "manual", {"lat": lat, "lon": lon})
    assert state(reviewed) == before
    assert scenario.router.calls == []


def test_cod108_preview_proof_is_not_policy_authority(scenario, client, reviewed):
    fields = {"lat": "55", "lon": "30"}
    token = draft_review.proof("synthetic-secret", OWNER, reviewed.name, 3, 1, "manual", fields)
    before = state(reviewed)
    assert save(client, reviewed, 3, {"revision": "1", "action": "manual", "token": token,
                                      **fields}).status_code == 422
    assert state(reviewed) == before


def test_cod108_canonical_address_is_round_trip_and_private():
    query = draft_review.canonical_address("Санкт-Петербург, ул Учебная, д 12, кв 54321, подъезд 3")
    assert "54321" not in query and "подъезд" not in query
    assert draft_review.payload("address", {"address": query}, RoutePolicy()) == {"address": query}


def test_cod108_parallel_exact_save_calls_provider_once(scenario, client, reviewed):
    fields, _ = corrected(client, reviewed, 3, 1)
    def commit():
        return drafts.apply_review(scenario.cfg, reviewed, OWNER, 1, 3, "address",
                                   {"address": fields["address"]})
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = list(pool.map(lambda _: commit(), range(2)))
    assert a == b == state(reviewed)
    assert a["revision"] == 2
    assert len(a["rows"][2]["review_history"]) == 1
    assert scenario.geo.calls == list(range(1, 7)) + [12]


@pytest.mark.parametrize("body,ctype", [
    ("revision=1&action=manual&lat=60&lat=61&lon=30&token=bad", "application/x-www-form-urlencoded"),
    ("x" * 8193, "application/x-www-form-urlencoded"),
    ('{"action":"manual"}', "application/json"),
])
def test_cod108_bounded_save_form(client, reviewed, body, ctype):
    before = (reviewed / "draft.json").read_bytes()
    response = client.post(url(reviewed, 3) + "/save", content=body,
                           headers={"content-type": ctype}, follow_redirects=False)
    assert response.status_code == 422
    assert (reviewed / "draft.json").read_bytes() == before


def test_cod108_corrected_address_is_not_bound_to_old_district():
    query = draft_review.canonical_address("Санкт-Петербург, ул Учебная, д 12")
    assert draft_review.payload("address", {"address": query}, RoutePolicy()) == {"address": query}
