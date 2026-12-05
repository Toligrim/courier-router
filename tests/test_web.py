import json
from pathlib import Path

import pytest

from courier_router import web


def test_password_hash_roundtrip():
    encoded = web._hash_password("correct horse battery staple")
    assert encoded.startswith("scrypt$")
    assert web._verify_password("correct horse battery staple", encoded)
    assert not web._verify_password("wrong password", encoded)


def test_web_app_can_be_created_with_explicit_secret():
    app = web.create_app("test-secret")
    assert app.title == "Courier Router Web"


def _write_run(folder, owner: str, day: str = "2026-09-08", review: bool = False):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "meta.json").write_text(
        json.dumps({"date": day, "depart": "10:00", "uploaded_by": owner}),
        encoding="utf-8",
    )
    (folder / "route.json").write_text(
        json.dumps({
            "summary": {"total_distance_m": 12345},
            "visits": [{
                "sequence": 1,
                "stop": {"source_row": 1, "coord_status": "review" if review else "ok"},
            }],
        }),
        encoding="utf-8",
    )
    (folder / "itinerary.txt").write_text("route", encoding="utf-8")


def test_route_history_is_isolated_per_user(monkeypatch, tmp_path):
    monkeypatch.setattr(web, "RUNS_ROOT", tmp_path / "runs")

    tolya = web._user_runs_root("tolya") / "tolya001"
    partner = web._user_runs_root("partner") / "partn001"
    _write_run(tolya, "tolya")
    _write_run(partner, "partner")

    assert [run["id"] for run in web._list_runs("tolya")] == ["tolya001"]
    assert [run["id"] for run in web._list_runs("partner")] == ["partn001"]
    assert web._find_run_folder("tolya", "partn001") is None
    assert web._find_run_folder("partner", "tolya001") is None
    assert web._find_run_folder("tolya", "tolya001") == tolya


def test_route_history_counts_coordinate_reviews(monkeypatch, tmp_path):
    monkeypatch.setattr(web, "RUNS_ROOT", tmp_path / "runs")
    folder = web._user_runs_root("tolya") / "review001"
    _write_run(folder, "tolya", review=True)

    runs = web._list_runs("tolya")
    assert runs[0]["review_count"] == 1


def test_legacy_v1_route_is_visible_only_to_recorded_owner(monkeypatch, tmp_path):
    monkeypatch.setattr(web, "RUNS_ROOT", tmp_path / "runs")

    legacy = web.RUNS_ROOT / "legacy001"
    _write_run(legacy, "tolya")

    assert [run["id"] for run in web._list_runs("tolya")] == ["legacy001"]
    assert web._list_runs("partner") == []
    assert web._find_run_folder("tolya", "legacy001") == legacy
    assert web._find_run_folder("partner", "legacy001") is None


def _client_logged_in(monkeypatch, tmp_path, username="tolya"):
    from fastapi.testclient import TestClient
    monkeypatch.setattr(web, "RUNS_ROOT", tmp_path / "runs")
    monkeypatch.setattr(web, "USERS_PATH", tmp_path / "users.json")
    web._save_users({username: web._hash_password("pw12345678")})
    monkeypatch.setenv("WEB_HTTPS_ONLY", "0")
    client = TestClient(web.create_app("test-secret"))
    r = client.post("/login", data={"username": username, "password": "pw12345678"},
                    follow_redirects=False)
    assert r.status_code == 303
    return client


def test_delete_own_route(monkeypatch, tmp_path):
    client = _client_logged_in(monkeypatch, tmp_path)
    folder = web._user_runs_root("tolya") / "abc123def456"
    _write_run(folder, "tolya")
    assert folder.exists()

    r = client.post("/routes/abc123def456/delete", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert not folder.exists()


def test_cannot_delete_another_users_route(monkeypatch, tmp_path):
    client = _client_logged_in(monkeypatch, tmp_path, "tolya")
    victim = web._user_runs_root("partner") / "partn0000001"
    _write_run(victim, "partner")

    r = client.post("/routes/partn0000001/delete", follow_redirects=False)
    assert r.status_code == 303
    assert victim.exists()          # чужой маршрут не тронут


def test_delete_unknown_route_is_noop(monkeypatch, tmp_path):
    client = _client_logged_in(monkeypatch, tmp_path)
    r = client.post("/routes/doesnotexist9/delete", follow_redirects=False)
    assert r.status_code == 303


def test_delete_requires_login(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    monkeypatch.setattr(web, "RUNS_ROOT", tmp_path / "runs")
    monkeypatch.setattr(web, "USERS_PATH", tmp_path / "users.json")
    client = TestClient(web.create_app("test-secret"))
    r = client.post("/routes/whatever0001/delete", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_login_page_is_mobile_friendly():
    page = web._login_page()
    assert "Доступ через VPN" not in page
    assert "Закрытый планировщик маршрутов доставки." not in page
    assert 'autocomplete="username"' in page
    assert 'autocomplete="current-password"' in page
    assert 'autocapitalize="none"' in page
    assert 'viewport-fit=cover' in page


def test_home_page_has_dropzone_progress_overlay_and_disabled_submit(monkeypatch):
    monkeypatch.setattr(web, "_list_runs", lambda user: [])
    page = web._home_page("tolya")

    assert ".pdf" in page
    assert "XLSX, CSV или PDF" in page
    assert 'id="drop-zone"' in page
    assert 'id="selected-file"' in page
    assert 'id="build-submit" type="submit" disabled' in page
    assert 'id="build-overlay"' in page
    assert "Строю маршрут. Это может занять несколько минут" in page
    assert "input.files" in page
    assert "pageshow" in page
    assert "prefers-color-scheme: dark" in page
    assert "safe-area-inset-bottom" in page


def test_pdf_upload_is_converted_before_planning(monkeypatch, tmp_path):
    client = _client_logged_in(monkeypatch, tmp_path)
    calls = {}

    def fake_convert(pdf_path, xlsx_path):
        calls["pdf"] = pdf_path
        calls["xlsx"] = xlsx_path
        xlsx_path.write_bytes(b"converted")
        return xlsx_path, []

    def fake_plan(args):
        calls["args"] = args

    monkeypatch.setattr(web, "convert_pdf_to_xlsx", fake_convert)
    monkeypatch.setattr(web, "cmd_plan", fake_plan)
    response = client.post(
        "/routes",
        data={"day": "2026-09-23", "depart": "10:00", "end": "open"},
        files={"table": ("route.pdf", b"%PDF-test", "application/pdf")},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert calls["pdf"].suffix == ".pdf"
    assert calls["xlsx"].suffix == ".xlsx"
    assert Path(calls["args"].xlsx) == Path(calls["xlsx"])
    assert calls["args"].alias_owner == "tolya"


def test_failed_pdf_conversion_cleans_uploaded_files(monkeypatch, tmp_path):
    client = _client_logged_in(monkeypatch, tmp_path)

    def fake_convert(*args):
        raise ValueError("неподдержанный шаблон")

    monkeypatch.setattr(web, "convert_pdf_to_xlsx", fake_convert)
    response = client.post(
        "/routes",
        data={"day": "2026-09-23", "depart": "10:00", "end": "open"},
        files={"table": ("bad.pdf", b"%PDF-test", "application/pdf")},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert not list((tmp_path / "runs").rglob("input.pdf"))


def test_failed_pdf_plan_cleans_converted_files(monkeypatch, tmp_path):
    client = _client_logged_in(monkeypatch, tmp_path)

    def fake_convert(pdf_path, xlsx_path):
        xlsx_path.write_bytes(b"converted")
        return xlsx_path, []

    def fake_plan(args):
        raise RuntimeError("route failed")

    monkeypatch.setattr(web, "convert_pdf_to_xlsx", fake_convert)
    monkeypatch.setattr(web, "cmd_plan", fake_plan)
    response = client.post(
        "/routes",
        data={"day": "2026-09-23", "depart": "10:00", "end": "open"},
        files={"table": ("bad-plan.pdf", b"%PDF-test", "application/pdf")},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert not list((tmp_path / "runs").rglob("input.pdf"))
    assert not list((tmp_path / "runs").rglob("input.xlsx"))


def test_home_page_shows_friendly_message_and_reference_without_technical_details(monkeypatch):
    monkeypatch.setattr(web, "_list_runs", lambda user: [])
    page = web._home_page("tolya", "Не удалось дождаться ответа сервиса карт.\nНомер ошибки: abc123")

    assert "Не удалось дождаться" in page
    assert "Номер ошибки: abc123" in page
    assert '<summary>Подробности</summary>' not in page


def _sample_route(review: bool = True, done: bool = False, second_stop: bool = False):
    visits = [{
        "sequence": 1,
        "arrival_min": 600,
        "departure_min": 610,
        "travel_sec_from_prev": 900,
        "distance_m_from_prev": 5000,
        "late_by_min": 0,
        "stop": {
            "source_row": 1,
            "order_no": "42",
            "operation": "pickup",
            "phone": "+7 900 000-00-00",
            "payment": "Карта",
            "window": "10:00-12:00",
            "comment": "Позвонить заранее",
            "address_raw": "СПб, Невский 1",
            "address_normalized": "г Санкт-Петербург, Невский проспект, д 1",
            "lat": 59.94,
            "lon": 30.32,
            "coord_status": "review" if review else "ok",
            "coord_note": "точка требует ручной сверки" if review else "",
            "warnings": [],
            "done": done,
        },
    }]
    if second_stop:
        visits.append({
            "sequence": 2,
            "arrival_min": 630,
            "departure_min": 640,
            "travel_sec_from_prev": 600,
            "distance_m_from_prev": 2000,
            "late_by_min": 0,
            "stop": {
                "source_row": 2,
                "order_no": "43",
                "operation": "delivery",
                "phone": "",
                "payment": "",
                "window": "",
                "comment": "",
                "address_raw": "СПб, Невский 2",
                "address_normalized": "г Санкт-Петербург, Невский проспект, д 2",
                "lat": 59.95,
                "lon": 30.33,
                "coord_status": "ok",
                "coord_note": "",
                "warnings": [],
                "done": False,
            },
        })
    return {
        "feasible": True,
        "summary": {
            "total_distance_m": 12345,
            "total_travel_sec": 3660,
            "total_wait_sec": 300,
        },
        "geometry": [[59.93, 30.31], [59.94, 30.32]],
        "visits": visits,
    }


def test_route_page_has_mobile_list_map_switch_sticky_navigation_and_menu_delete():
    meta = {"date": "2026-09-09", "depart": "10:00", "end": "open", "uploaded_by": "tolya"}
    page = web._route_page("tolya", "abc123", meta, _sample_route())

    assert 'data-route-view="list"' in page
    assert 'data-route-switch="list"' in page
    assert 'data-route-switch="map"' in page
    assert "map.invalidateSize" in page
    assert "map.setView(marker.getLatLng(), 16" in page
    assert "scrollIntoView" in page
    assert "🕒 Доставка " in page  # окно доставки прямо в попапе маркера
    assert "data-open-list=" in page
    assert 'class="bottom-action"' in page
    assert "🧭 Открыть в Навигаторе" in page
    assert '<summary class="icon-btn" aria-label="Действия с маршрутом">···</summary>' in page
    assert 'class="menu-danger" type="submit">Удалить маршрут</button>' in page
    assert "Маршрут текстом" not in page


def test_route_page_keeps_coordinate_review_separate_from_address_and_simplifies_metrics():
    meta = {"date": "2026-09-09", "depart": "10:00", "end": "open", "uploaded_by": "tolya"}
    page = web._route_page("tolya", "abc123", meta, _sample_route())

    assert "г Санкт-Петербург, Невский проспект, д 1" in page
    assert "в таблице: СПб, Невский 1" in page
    assert "⚠ точка требует ручной сверки" in page
    assert "проверить координаты" not in page  # без отдельной пилюли — только одна строка
    assert 'class="marker-num ${stop.operation' in page
    assert "stop.coord_status === 'review' ? ' review' : ''" in page
    assert 'class="metric-label">Пробег</span>' in page
    assert 'class="metric-label">Время в пути</span>' in page
    assert "Движение / ожидание" not in page
    assert "1 точка, из них 1 на сверку" in page


def test_route_page_marks_done_stop_with_cross_and_toggle_button():
    meta = {"date": "2026-09-09", "depart": "10:00", "end": "open", "uploaded_by": "tolya"}
    page = web._route_page("tolya", "abc123", meta, _sample_route(review=False, done=True, second_stop=True))

    assert 'class="stop is-done"' in page
    assert 'data-toggle-done data-done="1"' in page   # выполненная точка
    assert 'data-toggle-done data-done="0"' in page   # вторая точка ещё в работе
    assert "↩ Вернуть в работу" in page
    assert "✓ Выполнено" in page
    assert "stop.done ? '✕'" in page                  # крестик вместо номера на карте
    assert "✓ 1 выполнено" in page


def test_route_page_excludes_done_stop_from_navigator_link():
    meta = {"date": "2026-09-09", "depart": "10:00", "end": "open", "uploaded_by": "tolya"}
    # единственная точка отмечена выполненной — вести в навигаторе больше некуда,
    # кнопка рендерится, но скрыта (JS может её снова показать, если точку вернуть в работу)
    page = web._route_page("tolya", "abc123", meta, _sample_route(review=False, done=True))
    assert '<div class="bottom-action" hidden>' in page
    assert 'href="#">🧭 Открыть в Навигаторе</a>' in page

    # если рядом есть невыполненная точка — кнопка навигатора видна и ведёт на неё
    page_two = web._route_page("tolya", "abc123", meta, _sample_route(review=False, done=True, second_stop=True))
    assert '<div class="bottom-action">' in page_two
    assert 'href="yandexnavi://build_route_on_map?' in page_two


def test_route_js_rebuilds_navigator_link_client_side_excluding_done_stops():
    meta = {"date": "2026-09-09", "depart": "10:00", "end": "open", "uploaded_by": "tolya"}
    page = web._route_page("tolya", "abc123", meta, _sample_route())
    # ссылка на Навигатор не статична — пересчитывается в JS при каждой отметке "выполнено"
    assert "const buildNavigatorUrl" in page
    assert "refreshNavigatorLink" in page
    assert 'data-end-mode="open"' in page


def test_route_page_exposes_per_stop_edit_controls():
    meta = {"date": "2026-09-09", "depart": "10:00", "end": "open", "uploaded_by": "tolya"}
    page = web._route_page("tolya", "abc123", meta, _sample_route())
    # номер точки — кнопка «переставить», отдельная кнопка ✎ на карточке
    assert "data-pos-open" in page
    assert "data-pos-input" in page
    assert "data-edit-toggle" in page
    assert 'data-edit="remove"' in page
    assert "data-coord-input" in page
    assert 'data-run-id="abc123"' in page
    # никакого глобального режима правки со стрелками и панелью «Сохранить»
    assert 'data-edit="start"' not in page
    assert 'data-edit="up"' not in page
    assert 'class="edit-bar"' not in page


def test_route_page_shows_reset_only_when_manually_edited():
    meta = {"date": "2026-09-09", "depart": "10:00", "end": "open", "uploaded_by": "tolya"}
    plain = web._route_page("tolya", "abc123", meta, _sample_route())
    assert "Сбросить ручные правки" not in plain
    edited = _sample_route()
    edited["manually_edited"] = True
    page = web._route_page("tolya", "abc123", meta, edited)
    assert "Сбросить ручные правки" in page
    assert "отредактирован вручную" in page


def test_edit_route_recomputes_for_owner(monkeypatch, tmp_path):
    client = _client_logged_in(monkeypatch, tmp_path)
    folder = web._user_runs_root("tolya") / "editablerun1"
    _write_run(folder, "tolya")
    calls = {}

    def fake_recompute(c, fold, order, deleted, coords, store=None, *, expected_version):
        calls["args"] = (fold, order, deleted, coords, store, expected_version)
        (fold / "route.json").write_text('{"manually_edited": true, "visits": []}', encoding="utf-8")

    monkeypatch.setattr(web, "recompute_route", fake_recompute)
    r = client.post("/routes/editablerun1/edit",
                    json={"order": [3, 1], "deleted": [2], "coords": {"1": [59.9, 30.4]}, "version": 0})
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert calls["args"][1] == [3, 1]
    assert calls["args"][2] == {2}
    assert calls["args"][3] == {1: (59.9, 30.4)}
    assert calls["args"][4:] == (None, 0)


@pytest.mark.parametrize("point", [[12.3, 45.6], [55.75, 37.62], [None, 30], [True, 30], ["60", 30]])
def test_edit_route_rejects_out_of_region_coord(monkeypatch, tmp_path, point):
    client = _client_logged_in(monkeypatch, tmp_path)
    folder = web._user_runs_root("tolya") / "editablerun2"
    _write_run(folder, "tolya")
    monkeypatch.setattr(web, "recompute_route", lambda *a, **k: pytest.fail("must not recompute"))
    r = client.post("/routes/editablerun2/edit",
                    json={"order": [1], "deleted": [], "coords": {"1": point}, "version": 0})
    assert r.status_code == 400


def test_edit_route_blocks_other_users(monkeypatch, tmp_path):
    client = _client_logged_in(monkeypatch, tmp_path, "tolya")
    victim = web._user_runs_root("partner") / "partnrun0001"
    _write_run(victim, "partner")
    monkeypatch.setattr(web, "recompute_route", lambda *a, **k: pytest.fail("must not recompute"))
    r = client.post("/routes/partnrun0001/edit", json={"order": [1], "deleted": [], "coords": {}})
    assert r.status_code == 404


def test_reset_route_restores_backup(monkeypatch, tmp_path):
    client = _client_logged_in(monkeypatch, tmp_path)
    folder = web._user_runs_root("tolya") / "resetrun0001"
    _write_run(folder, "tolya")
    original = {"feasible": True, "visits": [{"stop": {"source_row": i}} for i in [3, 2, 1]]}
    (folder / "route.original.json").write_text(json.dumps(original), encoding="utf-8")
    (folder / "itinerary.original.txt").write_text("orig", encoding="utf-8")
    r = client.post("/routes/resetrun0001/reset", data={"version": "0"}, follow_redirects=False)
    assert r.status_code == 303
    restored = json.loads((folder / "route.json").read_text())
    assert [v["stop"]["source_row"] for v in restored["visits"]] == [3, 2, 1]
    assert restored["edit_version"] == 1
    assert not (folder / "route.original.json").exists()


def test_mark_stop_done_toggles_flag_without_recompute(monkeypatch, tmp_path):
    client = _client_logged_in(monkeypatch, tmp_path)
    folder = web._user_runs_root("tolya") / "donerun00001"
    _write_run(folder, "tolya")
    monkeypatch.setattr(web, "recompute_route", lambda *a, **k: pytest.fail("не должен пересчитывать маршрут"))

    r = client.post("/routes/donerun00001/done", json={"row": 1, "done": True})
    assert r.status_code == 200 and r.json() == {"ok": True, "done": True}
    assert json.loads((folder / "route.json").read_text())["visits"][0]["stop"]["done"] is True

    r = client.post("/routes/donerun00001/done", json={"row": 1, "done": False})
    assert r.status_code == 200 and r.json() == {"ok": True, "done": False}
    assert json.loads((folder / "route.json").read_text())["visits"][0]["stop"]["done"] is False


def test_mark_stop_done_unknown_row_is_404(monkeypatch, tmp_path):
    client = _client_logged_in(monkeypatch, tmp_path)
    folder = web._user_runs_root("tolya") / "donerun00002"
    _write_run(folder, "tolya")
    r = client.post("/routes/donerun00002/done", json={"row": 99, "done": True})
    assert r.status_code == 404


def test_mark_stop_done_blocks_other_users(monkeypatch, tmp_path):
    client = _client_logged_in(monkeypatch, tmp_path, "tolya")
    victim = web._user_runs_root("partner") / "partnrun0002"
    _write_run(victim, "partner")
    r = client.post("/routes/partnrun0002/done", json={"row": 1, "done": True})
    assert r.status_code == 404
    assert json.loads((victim / "route.json").read_text())["visits"][0]["stop"].get("done") is None


def test_route_page_handles_infeasible_route_without_map():
    meta = {"date": "2026-09-09", "depart": "10:00", "end": "open", "uploaded_by": "tolya"}
    page = web._route_page(
        "tolya", "abc123", meta,
        {"feasible": False, "warnings": ["Временные окна несовместимы"]},
    )

    assert "Маршрут не построен" in page
    assert "Временные окна несовместимы" in page
    assert 'id="map"' not in page
    assert 'href="/">← К загрузке</a>' in page


def test_pin_scope_ui_is_explicit_and_admin_only(monkeypatch):
    monkeypatch.setenv("WEB_ALIAS_ADMINS", "admin")
    meta = {"date": "2026-09-10", "depart": "10:00", "end": "open"}
    route = _sample_route(review=False)
    route["edit_version"] = 4
    page = web._route_page("tolya", "abc123", meta, route)
    assert 'data-edit-version="4"' in page
    assert '<option value="route">Только этот маршрут</option>' in page
    assert '<option value="personal">' in page
    assert '<option value="global">' not in page
    assert '<option value="global">' in web._route_page("admin", "abc123", meta, route)
