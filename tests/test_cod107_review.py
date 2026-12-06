"""COD-107: real authenticated draft pages; synthetic evidence and local tiles only."""
from __future__ import annotations

import base64
import io
import math
import time
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from courier_router import drafts, review_map, review_ui, web
from courier_router.errors import GeocodingError
from courier_router.route_policy import RoutePolicy

from test_cod106_drafts import (OTHER, PRIVATE, action, client, create, login,
                                 scenario, state)  # noqa: F401


class Markup(HTMLParser):
    def __init__(self, value):
        super().__init__(convert_charrefs=True)
        self.tags = []
        self.feed(value)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def find(self, tag, **attrs):
        return [a for name, a in self.tags if name == tag and all(a.get(k) == v for k, v in attrs.items())]


def url(folder, row=None):
    base = f"/routes/{folder.name}/draft"
    return base if row is None else f"{base}/review/{row}"


def preview(client, folder, row, **fields):
    return client.post(url(folder, row) + "/preview", data=fields, follow_redirects=False)


@pytest.fixture
def reviewed(scenario, client, monkeypatch):
    monkeypatch.delenv("WEB_REVIEW_TILE_DIR", raising=False)
    scenario.geo.failures = {
        2: "review", 3: "rejected", 4: GeocodingError("not_found", PRIVATE),
        5: GeocodingError("timeout", PRIVATE),
    }
    folder = create(client, scenario)
    assert action(client, folder, "geocode", 0).status_code == 303
    return folder


def test_cod107_dashboard_shows_all_rows_counts_and_distinct_reasons(scenario, client, reviewed):
    page = client.get(url(reviewed))
    assert page.status_code == 200
    assert "Всего заказов: 6. Допущено: 2. Не допущено: 4." in page.text
    markup = Markup(page.text)
    ids = [int(attrs["data-source-row"]) for tag, attrs in markup.tags
           if tag == "li" and "data-source-row" in attrs]
    assert sorted(ids) == [1, 2, 3, 4, 5, 6]
    for row_id in ids:
        assert markup.find("a", href=url(reviewed, row_id))
    for label in ("Нужно подтверждение", "Адрес отклонён", "Не найден",
                  "Ошибка поиска", "не ответил вовремя", "Не совпадает дом"):
        assert label in page.text
    assert "Рассчитать маршрут" not in page.text
    assert "Отдельные заказы здесь не удаляются" in page.text
    assert markup.find("input", name="delete_all", type="checkbox")
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["referrer-policy"] == "no-referrer"
    assert scenario.geo.calls == [1, 2, 3, 4, 5, 6]
    assert scenario.router.calls == []


@pytest.mark.parametrize("row_id,label", [(2, "Неподтверждённая точка (не используется)"),
                                            (3, "Отклонённая точка (не используется)")])
def test_cod107_saved_card_and_coordinate_grid_are_not_confirmed(scenario, client, reviewed, row_id, label):
    response = client.get(url(reviewed, row_id))
    assert response.status_code == 200
    assert "Исходный адрес" in response.text and PRIVATE in response.text
    assert "Синтетическая карточка" in response.text
    assert "не полный список проверенных домов" in response.text
    assert label in response.text
    assert "Схема координат без улиц" in response.text
    assert "Локальная карта." not in response.text
    markup = Markup(response.text)
    assert markup.find("svg", **{"data-pick": "no", "aria-label": label})
    assert not markup.find("image")
    if row_id == 2:
        assert 'type="button" disabled>Подтвердить найденный адрес' in response.text
    else:
        assert "Подтвердить найденный адрес" not in response.text
    assert scenario.router.calls == []


@pytest.mark.parametrize("row_id,label", [(4, "объект не найден"), (5, "не ответил вовремя")])
def test_cod107_no_point_does_not_invent_coordinates(scenario, client, reviewed, row_id, label):
    page = client.get(url(reviewed, row_id))
    assert page.status_code == 200 and label in page.text
    assert "Карта недоступна" in page.text and "Сохранённых вариантов нет" in page.text
    assert not Markup(page.text).find("svg")
    assert "Повторить поиск неудачных адресов" in page.text
    assert Markup(page.text).find("input", name="lat", value="")
    assert scenario.router.calls == []


def test_cod107_accepted_row_is_read_only(client, reviewed):
    response = client.get(url(reviewed, 1))
    assert "Допущен" in response.text and "Допущенная точка" in response.text
    assert "Подготовить исправление" not in response.text
    assert not Markup(response.text).find("form")
    assert preview(client, reviewed, 1, revision="1", action="manual", lat="60", lon="30").status_code == 422


def test_cod107_address_preview_is_private_and_does_not_change_source(scenario, client, reviewed):
    before = (reviewed / "draft.json").read_bytes()
    result = preview(client, reviewed, 3, revision="1", action="address",
                     address="Санкт-Петербург, ул Учебная, д 12, кв 54321, подъезд 3")
    assert result.status_code == 200
    assert "Предпросмотр — не сохранено" in result.text
    assert "Предлагаемый адрес дома:" in result.text
    assert "54321" not in result.text and "подъезд 3" not in result.text
    assert "Статус заказа не изменён" in result.text
    assert (reviewed / "draft.json").read_bytes() == before
    assert "Предпросмотр — не сохранено" not in client.get(url(reviewed, 3)).text
    assert scenario.geo.calls == list(range(1, 7))
    assert scenario.router.calls == []


@pytest.mark.parametrize("address", ["", "ул Учебная, д 12", "Санкт-Петербург, ул Учебная",
                                    "Санкт-Петербург, Ленинградская обл, ул Учебная, д 12",
                                    "x" * 513, "Санкт-Петербург, ул Учебная, д 12\nPRIVATE"])
def test_cod107_invalid_address_preview_never_calls_provider(scenario, client, reviewed, address):
    before = (reviewed / "draft.json").read_bytes()
    response = preview(client, reviewed, 3, revision="1", action="address", address=address)
    assert response.status_code == 422
    assert 'role="alert"' in response.text
    assert (reviewed / "draft.json").read_bytes() == before
    assert scenario.geo.calls == list(range(1, 7))
    assert scenario.router.calls == []


@pytest.mark.parametrize("lat,lon", [("60.1", "30.1"), ("60,1", "30,1")])
def test_cod107_manual_preview_validates_region_without_admitting_point(scenario, client, reviewed, lat, lon):
    before = (reviewed / "draft.json").read_bytes()
    response = preview(client, reviewed, 3, revision="1", action="manual", lat=lat, lon=lon)
    assert response.status_code == 200
    assert "Точка в разрешённой зоне; адрес не проверен" in response.text
    assert "Предложенная точка (не сохранена)" in response.text
    assert "Адрес отклонён" in response.text
    assert (reviewed / "draft.json").read_bytes() == before
    assert action(client, reviewed, "finalize", 1).status_code == 409
    assert scenario.router.calls == []


@pytest.mark.parametrize("lat,lon", [("nan", "30"), ("inf", "30"), ("55.75", "30"), ("60", "100"),
                                    ("90.1", "30"), ("1e2", "30"), ("", "30"), ("60", "30 31")])
def test_cod107_invalid_manual_preview_fails_closed(scenario, client, reviewed, lat, lon):
    before = (reviewed / "draft.json").read_bytes()
    response = preview(client, reviewed, 3, revision="1", action="manual", lat=lat, lon=lon)
    assert response.status_code == 422
    assert 'role="alert"' in response.text
    assert (reviewed / "draft.json").read_bytes() == before
    assert scenario.router.calls == []


def test_cod107_candidate_preview_never_reuses_top_point_for_alternative(scenario, client, reviewed):
    saved = state(reviewed)
    row = saved["rows"][2]
    raw = row["geo"]["raw"]["_resolver"]
    raw["yandex_title"] = "Найденная улица, 99"
    raw["yandex_subtitle"] = "Санкт-Петербург"
    raw["candidates"].append({"value": "Второй вариант", "lat": 61.123456, "lon": 35.123456,
                              "reasons": ["house_mismatch"], "strong_mismatch": True})
    drafts._save(reviewed, saved)
    before = (reviewed / "draft.json").read_bytes()
    page = client.get(url(reviewed, 3))
    assert "Найденная улица, 99" in page.text and "Второй вариант" in page.text
    assert "В ответе указан конфликт" in page.text
    response = preview(client, reviewed, 3, revision="1", action="candidate", candidate="1")
    assert response.status_code == 200
    assert "Выбран для просмотра: Второй вариант" in response.text
    assert "Принадлежность координат этому варианту не подтверждена" in response.text
    assert "61.123456" not in response.text and "35.123456" not in response.text
    assert "Отклонённая точка (не используется)" in response.text
    assert "Маркер относится к исходному ответу, а не к выбранному варианту." in response.text
    assert (reviewed / "draft.json").read_bytes() == before
    assert scenario.router.calls == []


@pytest.mark.parametrize("fields", [
    {"action": "candidate", "candidate": "9"},
    {"action": "candidate", "candidate": "-1"},
    {"action": "confirm_details", "candidate": "0"},
    {"action": "manual", "lat": "60", "lon": "30", "status": "accepted"},
    {"action": "manual", "lat": "60", "lon": "30", "pin_scope": "global"},
    {"action": "delete"},
])
def test_cod107_no_approval_pin_or_delete_through_preview(scenario, client, reviewed, fields):
    before = (reviewed / "draft.json").read_bytes()
    assert preview(client, reviewed, 3, revision="1", **fields).status_code == 422
    assert (reviewed / "draft.json").read_bytes() == before
    assert scenario.router.calls == []


def test_cod107_retry_only_failed_addresses_and_reject_stale_preview(scenario, client, reviewed):
    previous = state(reviewed)
    scenario.geo.failures.clear()
    response = client.post(url(reviewed) + "/geocode", data={"revision": "1"}, follow_redirects=False)
    assert response.status_code == 303
    current = state(reviewed)
    assert scenario.geo.calls == list(range(1, 7)) + [4, 5]
    assert current["rows"][:3] == previous["rows"][:3]
    assert current["rows"][5] == previous["rows"][5]
    assert current["total"] == 6 and current["state"] == "needs_review"
    response = preview(client, reviewed, 3, revision="1", action="manual", lat="60", lon="30")
    assert response.status_code == 409 and "Черновик изменился" in response.text
    assert state(reviewed) == current


def test_cod107_owner_expiry_missing_rows_and_flag(scenario, client, reviewed, monkeypatch):
    before = (reviewed / "draft.json").read_bytes()
    with TestClient(web.create_app("other-secret"), base_url="https://testserver") as other:
        login(other, OTHER)
        assert other.get(url(reviewed, 3)).status_code == 404
        assert preview(other, reviewed, 3, revision="1", action="manual", lat="60", lon="30").status_code == 404
    with TestClient(web.create_app("anon-secret"), base_url="https://testserver") as anon:
        assert anon.get(url(reviewed, 3), follow_redirects=False).status_code == 303
        assert preview(anon, reviewed, 3, revision="1", action="manual", lat="60", lon="30").status_code == 401
    assert client.get(url(reviewed, 999)).status_code == 404
    assert client.get(url(reviewed, -1)).status_code == 404
    assert (reviewed / "draft.json").read_bytes() == before
    saved = state(reviewed)
    saved["expires_at"] = time.time() - 1
    drafts._save(reviewed, saved)
    assert client.get(url(reviewed, 3)).status_code == 410
    assert preview(client, reviewed, 3, revision="1", action="manual", lat="60", lon="30").status_code == 410
    monkeypatch.setenv("WEB_DRAFTS_ENABLED", "0")
    assert client.get(url(reviewed, 3)).status_code == 404


@pytest.mark.parametrize("body,ctype", [
    ("revision=1&action=manual&lat=60&lat=61&lon=30", "application/x-www-form-urlencoded"),
    ("revision=1&action=address&address=%FF", "application/x-www-form-urlencoded"),
    ("x" * 8193, "application/x-www-form-urlencoded"),
    ('{"revision":"1","action":"manual"}', "application/json"),
])
def test_cod107_bounded_preview_form(client, reviewed, body, ctype):
    before = (reviewed / "draft.json").read_bytes()
    response = client.post(url(reviewed, 3) + "/preview", content=body,
                           headers={"content-type": ctype})
    assert response.status_code == 422
    assert (reviewed / "draft.json").read_bytes() == before


def test_cod107_untrusted_evidence_escaped_and_no_external_assets(client, reviewed):
    saved = state(reviewed)
    poison = '<img src="https://example.invalid/leak" onerror="alert(1)">'
    row = saved["rows"][2]
    row["geo"]["raw"]["_resolver"]["yandex_title"] = poison
    row["geo"]["raw"]["_resolver"]["candidates"] = [{"value": poison,
        "subtitle": '</script><script>alert(2)</script>', "reasons": [PRIVATE]}]
    drafts._save(reviewed, saved)
    response = client.get(url(reviewed, 3))
    assert response.status_code == 200 and poison not in response.text
    assert "&lt;img" in response.text and "&lt;/script&gt;" in response.text
    markup = Markup(response.text)
    assert not markup.find("img")
    assert all("src" not in attrs for attrs in markup.find("script"))
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    policy = response.headers["content-security-policy"]
    assert "connect-src 'none'" in policy and "img-src data:" in policy
    assert "form-action 'self'" in policy and "frame-ancestors 'none'" in policy
    for script in markup.find("script"):
        assert f"'nonce-{script['nonce']}'" in policy


def write_tiles(root, lat, lon):
    view = review_map.build_review_map(RoutePolicy(), lat, lon)
    assert view is not None
    paths = []
    for x in range(math.floor(view.left / review_map.TILE), math.floor((view.left + review_map.WIDTH - 1) / review_map.TILE) + 1):
        for y in range(math.floor(view.top / review_map.TILE), math.floor((view.top + review_map.HEIGHT - 1) / review_map.TILE) + 1):
            path = root / str(review_map.ZOOM) / str(x) / (str(y) + ".png")
            path.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (256, 256), (220, 230, 240)).save(path)
            paths.append(path)
    return paths


def test_cod107_local_tiles_map_is_embedded_and_picker_enabled(scenario, client, reviewed, tmp_path, monkeypatch):
    root = tmp_path / "local-public-tiles"
    geo = state(reviewed)["rows"][2]["geo"]
    write_tiles(root, geo["lat"], geo["lon"])
    monkeypatch.setenv("WEB_REVIEW_TILE_DIR", str(root))
    result = client.get(url(reviewed, 3))
    assert result.status_code == 200 and "Локальная карта." in result.text
    markup = Markup(result.text)
    assert markup.find("svg", **{"data-pick": "yes"})
    encoded = markup.find("image")[0]["href"]
    assert encoded.startswith("data:image/png;base64,")
    with Image.open(io.BytesIO(base64.b64decode(encoded.split(",", 1)[1]))) as image:
        assert image.size == (review_map.WIDTH, review_map.HEIGHT)
    assert scenario.router.calls == []


@pytest.mark.parametrize("damage", ["missing", "corrupt", "oversize", "wrong_size", "symlink"])
def test_cod107_bad_local_tiles_fall_back_without_network(tmp_path, damage):
    root = tmp_path / "tiles"
    paths = write_tiles(root, 60.0, 30.0)
    path = paths[0]
    if damage == "missing":
        path.unlink()
    elif damage == "corrupt":
        path.write_bytes(b"not PNG")
    elif damage == "oversize":
        path.write_bytes(b"x" * (review_map.MAX_TILE_BYTES + 1))
    elif damage == "wrong_size":
        Image.new("RGB", (1024, 1024)).save(path)
    else:
        outside = tmp_path / "outside.png"
        path.rename(outside)
        path.symlink_to(outside)
    view = review_map.build_review_map(RoutePolicy(), 60.0, 30.0, str(root))
    assert view is not None and not view.has_streets and view.png is None


@pytest.mark.parametrize("lat,lon", [(None, None), (float("nan"), 30), (55.0, 30), (60, 90), (True, 30)])
def test_cod107_no_map_for_invalid_or_outside_point(lat, lon):
    assert review_map.build_review_map(RoutePolicy(), lat, lon) is None


def test_cod107_missing_or_malformed_candidates_not_made_verified():
    row = {"geo": {"raw": {"_resolver": {"candidates": [None, {"value": ""}, {"value": "Saved"}]}}}}
    cards, count = review_ui.candidate_cards(row)
    assert count == 3 and len(cards) == 1 and cards[0]["index"] == 2
    assert "lat" not in cards[0] and "lon" not in cards[0]


def test_cod107_structured_reason_translation_and_unknown_text_filtered():
    reasons = review_ui.explanations("review", ["v2_house_missing_candidate", "v2_microdistrict_conflict", PRIVATE])
    assert "В найденном адресе отсутствует: дом." in reasons
    assert "Не совпадает: микрорайон." in reasons
    assert all(PRIVATE not in value for value in reasons)


def test_cod107_completed_draft_review_not_editable(scenario, client):
    folder = create(client, scenario)
    assert action(client, folder, "geocode", 0).status_code == 303
    assert action(client, folder, "finalize", 1).status_code == 303
    assert client.get(url(folder, 1)).status_code == 409
    assert preview(client, folder, 1, revision="2", action="manual", lat="60", lon="30").status_code == 409


def test_cod107_delete_requires_explicit_current_revision_and_whole_draft(client, reviewed):
    target = f"/routes/{reviewed.name}/delete"
    before = (reviewed / "draft.json").read_bytes()
    for fields in ({}, {"delete_all": "yes", "revision": "0"},
                   {"revision": "1"}, {"delete_all": "yes", "revision": "1", "row": "3"}):
        assert client.post(target, data=fields, follow_redirects=False).status_code == 409
        assert (reviewed / "draft.json").read_bytes() == before
    assert client.post(target, data={"delete_all": "yes", "revision": "1"},
                       follow_redirects=False).status_code == 303
    assert not reviewed.exists()


def test_cod107_stale_draft_delete_cannot_remove_completed_route(scenario, client):
    folder = create(client, scenario)
    assert action(client, folder, "geocode", 0).status_code == 303
    assert action(client, folder, "finalize", 1).status_code == 303
    target = f"/routes/{folder.name}/delete"
    before = (folder / "route.json").read_bytes()
    assert client.post(target, data={"delete_all": "yes", "revision": "1"},
                       follow_redirects=False).status_code == 409
    assert (folder / "route.json").read_bytes() == before
    assert client.post(target, follow_redirects=False).status_code == 303
    assert not folder.exists()


def test_cod107_routing_error_preserves_admitted_count_and_offers_only_routing_retry(scenario, client):
    folder = create(client, scenario)
    assert action(client, folder, "geocode", 0).status_code == 303
    scenario.router.failure = RuntimeError("synthetic matrix failure")
    assert action(client, folder, "finalize", 1).status_code == 303
    response = client.get(url(folder))
    assert "Всего заказов: 6. Допущено: 6. Не допущено: 0." in response.text
    assert "Расчёт маршрута не завершён. Проверенные адреса сохранены." in response.text
    assert "Рассчитать маршрут" in response.text
    assert "Проверить непроверенные адреса" not in response.text
    assert scenario.geo.calls == list(range(1, 7))
