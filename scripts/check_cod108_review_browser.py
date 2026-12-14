#!/usr/bin/env python3
"""Offline COD-108 browser acceptance for explicit manual and corrected-address save.

Use the real ASGI app over an ephemeral IPv4 loopback HTTP listener inside
an isolated network namespace. A separate run per viewport prevents a
previous successful save from hiding failures. No external provider, browser
download or real user data. HTTP cookies are allowed only for this fixture.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import uvicorn
from playwright.sync_api import sync_playwright

from check_cod107_review_browser import (SIZES, geometry, screenshot, FakeGeocoder,
                                          OWNER, PASSWORD, workbook, write_tiles)
from test_cod106_drafts import FakeRouter
from courier_router import cli, drafts, web
from courier_router.config import Config


def require_loopback_only():
    # The caller must supply a private network namespace (e.g. Bubblewrap).
    # Fail before binding or launching a browser if a network interface exists.
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise RuntimeError("COD-108 requires a private loopback-only network namespace")


@contextmanager
def loopback_server(app):
    require_loopback_only()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(
            app, host="127.0.0.1", port=port, log_config=None, access_log=False,
            proxy_headers=False, lifespan="on", timeout_graceful_shutdown=5))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [listener]},
                                  daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                if not worker.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("COD-108 loopback server failed to start")
                time.sleep(0.01)
            yield f"http://127.0.0.1:{port}"
            if not worker.is_alive():
                raise RuntimeError("COD-108 loopback server stopped unexpectedly")
        finally:
            server.should_exit = True
            worker.join(timeout=10)
            if worker.is_alive():
                raise RuntimeError("COD-108 loopback server failed to stop")


def verify_save_redirects(base, redirects, followed):
    saves = [base + f"/review/{row}/save" for row in (2, 3)]
    assert redirects == [("POST", path, base) for path in saves], redirects
    assert followed == [("POST", path, "GET", base, 200) for path in saves], followed


def exercise(browser, origin, folder, geocoder, router, width, height, output):
    base = f"/routes/{folder.name}/draft"
    context = browser.new_context(viewport={"width": width, "height": height},
                                  is_mobile=width <= 430, has_touch=width <= 430,
                                  device_scale_factor=1, service_workers="block")
    external, errors, requests = [], [], []
    redirects, followed = [], []
    server_origin = urlsplit(origin)

    def allowed(url):
        dest = urlsplit(url)
        return (dest.scheme == server_origin.scheme and dest.netloc == server_origin.netloc
                and not dest.query and (dest.path == "/favicon.ico" or dest.path == base
                                        or dest.path.startswith(base + "/")))

    def record_request(req):
        dest = urlsplit(req.url)
        if not allowed(req.url):
            external.append(dest.scheme + "://" + dest.netloc + dest.path)
        elif dest.path != "/favicon.ico":
            requests.append((req.method, dest.path))

    def guard(route):
        if not allowed(route.request.url):
            route.abort()
        elif urlsplit(route.request.url).path == "/favicon.ico":
            route.fulfill(status=204, body="")
        else:
            route.continue_()

    def record_response(response):
        req = response.request
        path = urlsplit(req.url).path
        if response.status == 303:
            redirects.append((req.method, path, response.headers.get("location")))
        previous = req.redirected_from
        if previous is not None:
            followed.append((previous.method, urlsplit(previous.url).path,
                             req.method, path, response.status))

    # Routing is only a deny guard; app responses and redirect hops travel
    # over the actual socket. Request events also see redirected requests.
    context.on("request", record_request)
    context.route("**/*", guard)
    page = context.new_page()
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("response", record_response)
    initial = drafts.read_draft(folder, OWNER)
    before = (folder / "draft.json").read_bytes()
    geocodes_before = len(geocoder.calls)
    try:
        # APIRequestContext shares cookies with this browser context; do not
        # follow the login redirect or inject a synthetic session cookie.
        login = context.request.post(origin + "/login",
                                     form={"username": OWNER, "password": PASSWORD},
                                     max_redirects=0, timeout=5000)
        assert login.status == 303 and login.headers.get("location") == "/"
        page.goto(origin + base)
        page.get_by_text("Всего заказов: 6. Допущено: 4. Не допущено: 2.", exact=True).wait_for(timeout=5000)
        page.locator('li[data-source-row="2"] a').click()
        page.get_by_role("heading", name="Строка 2, заказ №960002").wait_for(timeout=5000)
        page.get_by_label("Исправленный адрес дома").fill("Санкт-Петербург, ул Учебная, д 12, кв 54321")
        page.get_by_role("button", name="Проверить адрес", exact=True).click()
        page.get_by_role("heading", name="Предпросмотр — не сохранено").wait_for(timeout=5000)
        assert "54321" not in page.content()
        assert (folder / "draft.json").read_bytes() == before
        address_layout = geometry(page, width)
        screenshot(page, output, f"{width}-address-preview")
        page.get_by_role("button", name="Сохранить исправленный адрес и выполнить поиск").click()
        page.get_by_text("Всего заказов: 6. Допущено: 5. Не допущено: 1.", exact=True).wait_for(timeout=5000)
        after_address = drafts.read_draft(folder, OWNER)
        assert after_address["rows"][1]["status"] == "accepted"
        assert len(geocoder.calls) == geocodes_before + 1 and geocoder.calls[-1] == 12
        page.locator('li[data-source-row="3"] a').click()
        page.get_by_role("heading", name="Строка 3, заказ №960003").wait_for(timeout=5000)
        page.get_by_label("Широта", exact=True).fill("60.11")
        page.get_by_label("Долгота", exact=True).fill("30.11")
        page.get_by_role("button", name="Проверить точку", exact=True).click()
        page.get_by_role("heading", name="Предпросмотр — не сохранено").wait_for(timeout=5000)
        assert drafts.read_draft(folder, OWNER) == after_address
        manual_layout = geometry(page, width)
        screenshot(page, output, f"{width}-manual-preview")
        page.get_by_role("button", name="Сохранить ручную точку для маршрута").click()
        page.get_by_text("Всего заказов: 6. Допущено: 6. Не допущено: 0.", exact=True).wait_for(timeout=5000)
        page.get_by_role("button", name="Рассчитать маршрут").wait_for(timeout=5000)
        page.reload()
        page.get_by_text("Всего заказов: 6. Допущено: 6. Не допущено: 0.", exact=True).wait_for(timeout=5000)
        current = drafts.read_draft(folder, OWNER)
        assert current["state"] == "ready" and current["revision"] == 3
        assert current["source"] == initial["source"] and current["source_digest"] == initial["source_digest"]
        assert current["rows"][2]["geo"]["provider"] == "manual"
        assert current["rows"][2]["review_original"] == initial["rows"][2]
        assert len(geocoder.calls) == geocodes_before + 1
        assert not router.calls
        ready_layout = geometry(page, width)
        screenshot(page, output, f"{width}-ready")
        assert not errors, errors
        assert not external, external
        verify_save_redirects(base, redirects, followed)
        return {"width": width, "height": height, "address_preview": address_layout,
                "manual_preview": manual_layout, "ready": ready_layout, "source_unchanged": True,
                "revision": 3, "saved": 2, "external_requests": len(external),
                "page_errors": len(errors), "http_requests": len(requests),
                "save_redirects": len(redirects), "redirected_gets": len(followed)}
    finally:
        context.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--engine", choices=("chromium", "webkit"), default="chromium")
    parser.add_argument("--executable", help="Already installed local browser, never download")
    parser.add_argument("--screenshots-dir", type=Path)
    args = parser.parse_args()
    require_loopback_only()
    output = args.screenshots_dir
    if output is not None:
        output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="cod108-browser-") as directory:
        root = Path(directory)
        cfg = Config(db_path=str(root / "cache.sqlite"), geocoder="stub",
                     llm_provider="none", depot_lat="60.0", depot_lon="30.0",
                     depot_address="Синтетическая база", yandex_crosscheck=False,
                     address_dictionary_dir="", region_min_lat=58.2, region_max_lat=61.7,
                     region_min_lon=26.5, region_max_lon=36.5)
        geocoder, router = FakeGeocoder(), FakeRouter()
        geocoder.failures = {2: "review", 3: "rejected"}
        with (patch.object(web, "RUNS_ROOT", root / "runs"),
              patch.object(web, "USERS_PATH", root / "users.json"),
              patch.object(web, "Config", lambda: cfg),
              patch.object(cli, "get_geocoder", lambda c: geocoder),
              patch.object(cli, "get_router", lambda c: router),
              patch.dict(os.environ, {"WEB_DRAFTS_ENABLED": "1", "WEB_HTTPS_ONLY": "0",
                                      "WEB_REVIEW_TILE_DIR": str(root / "tiles")})):
            web._save_users({OWNER: web._hash_password(PASSWORD)})
            user_root = web._user_runs_root(OWNER)
            with loopback_server(web.create_app("synthetic-browser-secret")) as origin:
                with sync_playwright() as pw:
                    launch = {"headless": True}
                    if args.executable:
                        launch["executable_path"] = args.executable
                    if args.engine == "chromium":
                        launch["args"] = ["--no-sandbox", "--disable-dev-shm-usage"]
                    browser = getattr(pw, args.engine).launch(**launch)
                    try:
                        result = []
                        for index, (width, height) in enumerate(SIZES):
                            # Separate date and cache for each viewport; the stub
                            # must perform the correction anew, not hit cache.
                            cfg.db_path = str(root / f"cache-{index}.sqlite")
                            run = drafts.create_draft(cfg, user_root, OWNER, workbook(), ".xlsx",
                                                      "synthetic.xlsx", f"2026-01-0{index + 1}", "10:00", "open")
                            folder = user_root / run
                            saved = drafts.geocode_draft(cfg, folder, OWNER, 0)
                            assert saved["state"] == "needs_review"
                            geo = saved["rows"][2]["geo"]
                            write_tiles(root / "tiles", geo["lat"], geo["lon"])
                            result.append(exercise(browser, origin, folder, geocoder, router, width, height, output))
                        print(json.dumps({"engine": args.engine, "browser_version": browser.version,
                                          "transport": "real-loopback-http", "https_cookie": "not tested",
                                          "results": result, "physical_iphone": "not tested"},
                                         ensure_ascii=False, indent=2))
                    finally:
                        browser.close()


if __name__ == "__main__":
    main()
