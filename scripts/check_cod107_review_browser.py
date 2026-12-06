#!/usr/bin/env python3
"""Offline real-browser COD-107 acceptance (not part of default pytest discovery).

Run inside the same network-isolated disposable environment as pytest, using
an already installed Playwright browser. No download, server listener, actual
customer data, external map or provider traffic. The browser's synthetic HTTPS
origin is fulfilled by the real authenticated FastAPI TestClient.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from courier_router import cli, drafts, web
from courier_router.config import Config
from courier_router.errors import GeocodingError

# Reuse the same synthetic import and provider fixtures as HTTP regression tests.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_cod106_drafts import FakeGeocoder, OWNER, PASSWORD, workbook  # noqa: E402
from test_cod107_review import write_tiles  # noqa: E402


ORIGIN = "https://review.test"
SIZES = ((320, 740), (390, 844), (430, 932), (1280, 900))


def geometry(page, width):
    result = page.evaluate("""() => {
      const bad = [];
      const width = document.documentElement.clientWidth;
      for (const el of document.querySelectorAll('.review-page .review-row, .review-page .review-form, .review-page .review-map, .review-page .btn, .review-page summary')) {
        const r = el.getBoundingClientRect();
        if (!r.width || !r.height) continue;
        if (r.left < -1 || r.right > width + 1) bad.push('overflow:' + el.className);
        if (el.matches('.btn,summary') && r.height < 43.5) bad.push('small-touch-target:' + el.className);
      }
      return {viewport: window.innerWidth, scroll: document.documentElement.scrollWidth, bad};
    }""")
    assert result["viewport"] == width, result
    assert result["scroll"] <= width + 1 and not result["bad"], result
    return result


def screenshot(page, directory, name):
    if directory is not None:
        page.screenshot(path=str(directory / (name + ".png")), full_page=True)


def exercise(browser, client, base, folder, geo, width, height, output):
    context = browser.new_context(viewport={"width": width, "height": height},
                                  is_mobile=width <= 430, has_touch=width <= 430,
                                  device_scale_factor=1, service_workers="block")
    attempted_external = []
    requests = []
    errors = []

    def fulfill(route):
        req = route.request
        dest = urlsplit(req.url)
        if dest.scheme != "https" or dest.netloc != "review.test":
            attempted_external.append(dest.scheme + "://" + dest.netloc)
            route.abort()
            return
        if dest.path == "/favicon.ico":
            route.fulfill(status=204, body="")
            return
        if not (dest.path == base or dest.path.startswith(base + "/")) or dest.query:
            attempted_external.append("unexpected same-origin resource")
            route.abort()
            return
        requests.append((req.method, dest.path))
        headers = {}
        if req.headers.get("content-type"):
            headers["content-type"] = req.headers["content-type"]
        response = client.request(req.method, dest.path, headers=headers,
                                  content=req.post_data_buffer, follow_redirects=False)
        headers = {key: value for key, value in response.headers.items()
                   if key not in {"content-length", "content-encoding", "transfer-encoding", "set-cookie"}}
        route.fulfill(status=response.status_code, headers=headers, body=response.content)

    context.route("**/*", fulfill)
    page = context.new_page()
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    before = (folder / "draft.json").read_bytes()
    try:
        page.goto(ORIGIN + base)
        assert page.get_by_text("Всего заказов: 6. Допущено: 2. Не допущено: 4.", exact=True).is_visible()
        assert page.locator("li[data-source-row]").count() == 6
        page.get_by_text("Допущенные заказы (2)", exact=True).click()
        assert page.locator('li[data-source-row="1"]').is_visible()
        assert page.get_by_role("button", name="Рассчитать маршрут").count() == 0
        dashboard_layout = geometry(page, width)
        screenshot(page, output, f"{width}-dashboard")
        page.locator('li[data-source-row="3"] a').click()
        # Navigation can finish asynchronously on WebKit; wait for the expected
        # page marker before checking its contents, not for an arbitrary sleep.
        page.get_by_role("heading", name="Строка 3, заказ №960003").wait_for(state="visible", timeout=5000)
        assert page.get_by_role("heading", name="Строка 3, заказ №960003").is_visible()
        assert page.get_by_text("Адрес отклонён", exact=True).is_visible()
        assert page.get_by_text("Исходный адрес", exact=True).is_visible()
        assert page.get_by_text("Синтетическая карточка", exact=True).is_visible()
        map_svg = page.locator('svg[data-pick="yes"]')
        assert map_svg.is_visible()
        assert page.locator("svg image").count() == 1
        detail_layout = geometry(page, width)
        screenshot(page, output, f"{width}-detail")

        # Tap/click near the original marker. Pointer actions fill only the
        # form, never silently submit or change the persisted draft.
        box = map_svg.bounding_box()
        assert box
        posts = len([req for req in requests if req[0] == "POST"])
        position = {"x": box["width"] / 2, "y": box["height"] / 2}
        if width <= 430:
            map_svg.tap(position=position)
        else:
            map_svg.click(position=position)
        lat = float(page.get_by_label("Широта", exact=True).input_value())
        lon = float(page.get_by_label("Долгота", exact=True).input_value())
        assert math.isfinite(lat) and math.isfinite(lon)
        assert abs(lat - geo["lat"]) < 0.0001 and abs(lon - geo["lon"]) < 0.0001, (lat, lon, geo)
        assert page.locator("#review-proposed-dot").get_attribute("visibility") is None
        assert len([req for req in requests if req[0] == "POST"]) == posts
        assert (folder / "draft.json").read_bytes() == before
        # Text inputs are a keyboard/no-map alternative.
        page.get_by_label("Широта", exact=True).focus()
        page.keyboard.press("Tab")
        assert page.evaluate("document.activeElement.id") == "review-lon"

        page.get_by_role("button", name="Проверить точку", exact=True).click()
        page.get_by_role("heading", name="Предпросмотр — не сохранено").wait_for(state="visible", timeout=5000)
        assert page.get_by_role("heading", name="Предпросмотр — не сохранено").is_visible()
        assert page.get_by_text("Адрес отклонён", exact=True).is_visible()
        assert (folder / "draft.json").read_bytes() == before
        preview_layout = geometry(page, width)
        screenshot(page, output, f"{width}-preview")

        page.get_by_role("link", name="Ко всем заказам (6)").click()
        page.get_by_text("Всего заказов: 6. Допущено: 2. Не допущено: 4.", exact=True).wait_for(state="visible", timeout=5000)
        page.locator('li[data-source-row="3"] a').click()
        page.wait_for_url(ORIGIN + base + "/review/3", timeout=5000)
        page.get_by_role("heading", name="Строка 3, заказ №960003").wait_for(state="visible", timeout=5000)
        page.reload()
        assert page.get_by_role("heading", name="Предпросмотр — не сохранено").count() == 0
        assert page.get_by_text("Адрес отклонён", exact=True).is_visible()
        page.get_by_label("Исправленный адрес дома").fill("Санкт-Петербург, ул Учебная, д 12, кв 54321")
        page.get_by_role("button", name="Проверить адрес", exact=True).click()
        page.get_by_role("heading", name="Предпросмотр — не сохранено").wait_for(state="visible", timeout=5000)
        assert page.get_by_role("heading", name="Предпросмотр — не сохранено").is_visible()
        assert "54321" not in page.content()
        page.get_by_role("button", name="Просмотреть вариант 1", exact=True).click()
        page.get_by_text("Выбран для просмотра: Синтетическая карточка.", exact=False).wait_for(state="visible", timeout=5000)
        assert page.get_by_text("Выбран для просмотра: Синтетическая карточка.", exact=False).is_visible()
        assert (folder / "draft.json").read_bytes() == before
        assert not errors, errors
        assert not attempted_external, attempted_external
        return {"width": width, "height": height, "touch": width <= 430,
                "dashboard": dashboard_layout, "detail": detail_layout, "preview": preview_layout,
                "map_click": "PASS", "keyboard": "PASS", "preview_reload": "PASS",
                "external_requests": len(attempted_external), "page_errors": len(errors),
                "draft_unchanged": True, "http_requests": len(requests)}
    finally:
        context.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--engine", choices=("chromium", "webkit"), default="chromium")
    parser.add_argument("--executable", help="Already installed local browser, never download")
    parser.add_argument("--screenshots-dir", type=Path)
    args = parser.parse_args()
    output = args.screenshots_dir
    if output is not None:
        output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="cod107-browser-") as directory:
        root = Path(directory)
        cfg = Config(db_path=str(root / "cache.sqlite"), geocoder="stub",
                     llm_provider="none", depot_lat="60.0", depot_lon="30.0",
                     depot_address="Синтетическая база", yandex_crosscheck=False,
                     address_dictionary_dir="", region_min_lat=58.2, region_max_lat=61.7,
                     region_min_lon=26.5, region_max_lon=36.5)
        geocoder = FakeGeocoder()
        geocoder.failures = {2: "review", 3: "rejected",
                             4: GeocodingError("not_found", "synthetic"),
                             5: GeocodingError("timeout", "synthetic")}

        def forbidden(*args, **kwargs):
            raise AssertionError("Unexpected provider or routing call in browser acceptance")

        with (patch.object(web, "RUNS_ROOT", root / "runs"),
              patch.object(web, "USERS_PATH", root / "users.json"),
              patch.object(web, "Config", lambda: cfg),
              patch.object(cli, "get_geocoder", lambda c: geocoder),
              patch.object(cli, "get_router", forbidden),
              patch.dict(os.environ, {"WEB_DRAFTS_ENABLED": "1", "WEB_HTTPS_ONLY": "1",
                                      "WEB_REVIEW_TILE_DIR": str(root / "tiles")})):
            web._save_users({OWNER: web._hash_password(PASSWORD)})
            user_root = web._user_runs_root(OWNER)
            run = drafts.create_draft(cfg, user_root, OWNER, workbook(), ".xlsx",
                                      "synthetic.xlsx", "2026-01-01", "10:00", "open")
            folder = user_root / run
            saved = drafts.geocode_draft(cfg, folder, OWNER, 0)
            assert saved["state"] == "needs_review"
            geo = saved["rows"][2]["geo"]
            write_tiles(root / "tiles", geo["lat"], geo["lon"])
            # From here on no provider use is allowed.
            with patch.object(cli, "get_geocoder", forbidden):
                with TestClient(web.create_app("synthetic-browser-secret"), base_url=ORIGIN) as client:
                    assert client.post("/login", data={"username": OWNER, "password": PASSWORD},
                                       follow_redirects=False).status_code == 303
                    with sync_playwright() as pw:
                        launch = {"headless": True}
                        if args.executable:
                            launch["executable_path"] = args.executable
                        if args.engine == "chromium":
                            launch["args"] = ["--no-sandbox", "--disable-dev-shm-usage"]
                        browser = getattr(pw, args.engine).launch(**launch)
                        try:
                            result = [exercise(browser, client, f"/routes/{run}/draft", folder, geo,
                                               width, height, output) for width, height in SIZES]
                            print(json.dumps({"engine": args.engine, "browser_version": browser.version,
                                              "results": result, "physical_iphone": "not tested"},
                                             ensure_ascii=False, indent=2))
                        finally:
                            browser.close()


if __name__ == "__main__":
    main()
