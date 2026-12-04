#!/usr/bin/env python3
"""COD-97 repeatable offline pipeline benchmark; never contacts live providers."""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import io
import json
import math
from pathlib import Path
import platform
import re
import socket
import statistics
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]
SIZES = (6, 20, 50)
PROTOCOL = 1
STAGES = ("parse", "geocode", "diagnostics", "depot", "routing_matrix",
          "optimization", "routing_geometry", "render_map")


def fixture_rows(count):
    return [
        ["Доставка", 970001 + i, "", "", f"Санкт-Петербург, ул Учебная, д {i + 1}, кв. 8",
         "", "", "Бесплатно"]
        for i in range(count)
    ]


def point(house):
    # Artificial grid; not coordinates of actual addresses.
    return (60.0 + ((house - 1) // 10) * 0.0015,
            30.0 + ((house - 1) % 10) * 0.0015)


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                    encoding="utf-8")


def quality_from_junit(corpus, junit_path):
    """Report actual test observations, not the expected or known_v1 values."""
    expected = {case["id"]: case["expected"] for case in corpus["cases"]}
    if len(expected) != len(corpus["cases"]):
        raise ValueError("Duplicate corpus case ID")
    observed = {}
    for test in ET.parse(junit_path).iter("testcase"):
        props = {p.attrib["name"]: p.attrib.get("value", "") for p in test.findall("./properties/property")}
        if "case_id" not in props:
            continue
        key = props["case_id"]
        if key not in expected or key in observed or test.find("failure") is not None or test.find("error") is not None:
            raise ValueError("Invalid/failed/duplicate corpus observation")
        status, outcome = props.get("resolver_status"), props.get("route_outcome")
        if status not in {"verified", "review", "strong_mismatch"} or outcome not in {
                "accepted", "review", "blocked_mismatch", "blocked_outside"}:
            raise ValueError("Missing or unknown observed outcome")
        observed[key] = {"resolver_status": status, "route_outcome": outcome}
    if set(expected) != set(observed):
        raise ValueError("Incomplete corpus observations")
    negative = [key for key, value in expected.items() if value["outcome"].startswith("blocked_")]
    false_accept = [key for key in negative if observed[key]["route_outcome"] == "accepted"]
    unsafe_review = [key for key in negative if observed[key]["route_outcome"] == "review"]
    differences = [key for key, want in expected.items()
                   if observed[key] != {"resolver_status": want["status"], "route_outcome": want["outcome"]}]
    return {
        "cases": len(expected), "negative_cases": len(negative),
        "outcomes": dict(Counter(v["route_outcome"] for v in observed.values())),
        "false_accept": false_accept, "unsafe_review": unsafe_review,
        "contract_differences": differences, "observed": observed,
        "quality_gate_pass": not differences,
    }


def _network_guard():
    """Additional protection; run the whole harness inside --unshare-net."""
    def forbidden(*args, **kwargs):
        raise AssertionError("Offline benchmark attempted network access")
    original_connect, original_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def guard(original):
        def connect(sock, *args, **kwargs):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                forbidden()
            return original(sock, *args, **kwargs)
        return connect

    socket.getaddrinfo = forbidden
    socket.socket.connect = guard(original_connect)
    socket.socket.connect_ex = guard(original_connect_ex)


def _worker(directory, count, cache, source_sha):
    import resource

    _network_guard()
    sys.path.insert(0, str(ROOT / "src"))
    import httpx
    from PIL import Image, ImageDraw
    from openpyxl import Workbook
    from courier_router import cli, diagnostics, render, yandex_maps
    from courier_router.routing import ORSRouter

    if not Path(cli.__file__).resolve().is_relative_to(ROOT / "src"):
        raise RuntimeError("Unexpected product import")
    directory = Path(directory)
    source = directory / "synthetic.xlsx"
    db = directory / "cache.sqlite"
    rows = fixture_rows(count)
    if cache == "cold":
        if source.exists() or db.exists():
            raise RuntimeError("Cold pair must start empty")
        book = Workbook()
        for row in rows:
            book.active.append(row)
        book.save(source)
        book.close()
    elif not source.is_file() or not db.is_file():
        raise RuntimeError("Warm pair requires previous cold run")
    out = directory / cache
    out.mkdir(exist_ok=False)
    calls = Counter({k: 0 for k in ("yandex_batches", "yandex_queries", "matrix",
                                     "directions", "tiles")})
    clients = []
    config = SimpleNamespace(
        db_path=str(db), default_service_min=10, geocoder="yandex", router="ors",
        address_dictionary_dir="", llm_provider="none", depot_lat="60.002",
        depot_lon="30.002", depot_address="Синтетическая база", solver_time_limit_sec=8,
        tile_url="https://tiles.example.invalid/{z}/{x}/{y}.png", tile_user_agent="cod97-offline",
    )

    def lookup(jobs):
        calls["yandex_batches"] += 1
        calls["yandex_queries"] += len(jobs)
        found = {}
        for key, query, _ in jobs:
            match = re.search(r"\b(?:д|дом)\.?\s*(\d+)\b", query, re.I)
            if not match or not 1 <= int(match.group(1)) <= count:
                raise AssertionError("Unexpected synthetic query")
            house = int(match.group(1))
            lat, lon = point(house)
            found[key] = yandex_maps.YResult(lat, lon, f"Учебная улица, {house}",
                                            "Санкт-Петербург", "https://example.invalid/card", True)
        return found

    def ors_response(request):
        if request.method != "POST" or request.url.host != "api.heigit.org":
            raise AssertionError("Unexpected mock routing request")
        payload = json.loads(request.content)
        if "/matrix/" in request.url.path:
            calls["matrix"] += 1
            coords = payload["locations"]
            distances = [[round(math.hypot((a[1] - b[1]) * 111000,
                                           (a[0] - b[0]) * 55500) * 1.3, 3)
                          for b in coords] for a in coords]
            durations = [[round(m / 8.33, 3) for m in row] for row in distances]
            return httpx.Response(200, json={"distances": distances, "durations": durations})
        if "/directions/" in request.url.path:
            calls["directions"] += 1
            # Deliberately supports >50 synthetic points. Not an ORS limit test.
            return httpx.Response(200, json={"features": [{"geometry": {
                "type": "LineString", "coordinates": payload["coordinates"]}}]})
        raise AssertionError("Unexpected routing path")

    def get_router(_):
        router = ORSRouter("synthetic-offline-not-a-key")
        router.client.close()
        router.client = httpx.Client(transport=httpx.MockTransport(ors_response), trust_env=False)
        clients.append(router.client)
        return router

    tile = Image.new("RGB", (256, 256), (235, 239, 230))
    draw = ImageDraw.Draw(tile)
    draw.line((0, 0, 255, 255), fill=(200, 200, 200), width=3)
    png = io.BytesIO()
    tile.save(png, "PNG")

    def tile_response(request):
        if request.method != "GET" or request.url.host != "tiles.example.invalid":
            raise AssertionError("Unexpected mock tile request")
        calls["tiles"] += 1
        return httpx.Response(200, content=png.getvalue())

    def tile_client(**kwargs):
        return httpx.Client(transport=httpx.MockTransport(tile_response), trust_env=False, **kwargs)

    stream = io.StringIO()
    diagnostics.configure_logging(out / "events.jsonl", console=stream)
    args = SimpleNamespace(xlsx=str(source), output=str(out), allow_low_confidence=False,
                           date="2026-01-01", depart="10:00", end="depot", quiet=True)
    before = resource.getrusage(resource.RUSAGE_SELF)
    started = time.perf_counter()
    try:
        with patch.object(cli, "Config", lambda: config), \
             patch.object(cli, "get_router", get_router), \
             patch.object(yandex_maps, "lookup_batch", lookup), \
             patch.object(render, "httpx", SimpleNamespace(Client=tile_client)):
            if cli.cmd_plan(args) != 0:
                raise RuntimeError("Planning did not succeed")
    finally:
        for client in clients:
            client.close()
    wall = time.perf_counter() - started
    after = resource.getrusage(resource.RUSAGE_SELF)
    route = json.loads((out / "route.json").read_text())
    report = json.loads((out / "geocoding-diagnostics.json").read_text())
    raw = json.loads((out / "geocoding-report.json").read_text())
    expected = {i + 1: (row[1], row[4]) for i, row in enumerate(rows)}
    actual = [(v["stop"]["source_row"], v["stop"]["order_no"], v["stop"]["address_raw"])
              for v in route["visits"]]
    all_orders_preserved = (len(actual) == count and
                            {i: (order, address) for i, order, address in actual} == expected)
    if not route["feasible"] or not all_orders_preserved or not report["complete"] or \
       sorted(r["source_row"] for r in report["stops"]) != list(expected):
        raise RuntimeError("Route or diagnostics lost/duplicated orders")
    if len(raw) != count or {r["row"]: (r["order_no"], r["raw"]) for r in raw} != expected:
        raise RuntimeError("Private report lost/duplicated orders or changed raw address")
    with Image.open(out / "route.png") as image:
        if image.size != (1600, 1200):
            raise RuntimeError("Wrong rendered map size")
        image.verify()
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    stages = {e["stage"]: e["elapsed_ms"] for e in events if e["event"] == "stage.completed"}
    if set(stages) != set(STAGES):
        raise RuntimeError("Incomplete stage timing")
    outcomes = dict(Counter(r["outcome"] for r in report["stops"]))
    cache_sources = dict(Counter(r.get("source", "unknown") for r in report["stops"]))
    tiles_done = [e for e in events if e["event"] == "map.tiles.completed"]
    if len(tiles_done) != 1 or tiles_done[0]["failed_tiles"] != 0:
        raise RuntimeError("Mock tile rendering failed")
    metrics = {
        "protocol": PROTOCOL, "source_sha": source_sha, "mode": "offline_mock",
        "stops": count, "cache": cache,
        "fixture_sha256": hashlib.sha256(json.dumps(rows, ensure_ascii=False,
                                                     separators=(",", ":")).encode()).hexdigest(),
        "wall_s": wall, "cpu_user_s": after.ru_utime - before.ru_utime,
        "cpu_system_s": after.ru_stime - before.ru_stime,
        "peak_rss_kib": after.ru_maxrss, "stage_ms": stages,
        "mock_calls": dict(calls), "live_external_requests": 0,
        "outcomes": outcomes, "cache_sources": cache_sources,
        "happy_path_quality_pass": outcomes == {"accepted": count},
        "all_orders_preserved": all_orders_preserved, "visits": len(actual),
        "route_summary": route["summary"],
    }
    dump(out / "metrics.json", metrics)


def _git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args], text=True).strip()


def _main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-sha", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=3, choices=range(1, 6))
    parser.add_argument("--quality-junit", type=Path, help="JUnit XML of COD-95 address contract cases")
    args = parser.parse_args()
    if platform.system() != "Linux":
        parser.error("Linux is required for comparable peak RSS units")
    if not re.fullmatch(r"[a-f0-9]{40}", args.expected_sha) or _git("rev-parse", "HEAD") != args.expected_sha:
        parser.error("Checkout SHA differs from expected SHA")
    if _git("status", "--porcelain", "--untracked-files=all"):
        parser.error("Use a clean checkout")
    output = args.output.resolve()
    if output.is_relative_to(ROOT):
        parser.error("Output must be outside the checkout")
    if output.exists():
        parser.error("Output must be a new directory")
    quality = None
    if args.quality_junit:
        corpus = json.loads((ROOT / "tests/fixtures/cod95_yandex.json").read_text())
        quality = quality_from_junit(corpus, args.quality_junit)
    output.mkdir(parents=True, mode=0o700)
    measurements = []
    for count in SIZES:
        for repeat in range(1, args.repeats + 1):
            pair = output / f"n{count}-r{repeat}"
            pair.mkdir()
            for cache in ("cold", "warm"):
                subprocess.run([sys.executable, str(Path(__file__).resolve()), "_worker",
                                str(pair), str(count), cache, args.expected_sha],
                               check=True, timeout=120)
                m = json.loads((pair / cache / "metrics.json").read_text())
                m["repeat"] = repeat
                measurements.append(m)
    summaries = []
    for count in SIZES:
        for cache in ("cold", "warm"):
            group = [m for m in measurements if m["stops"] == count and m["cache"] == cache]
            summaries.append({
                "stops": count, "cache": cache, "samples": len(group),
                "median_wall_s": statistics.median(m["wall_s"] for m in group),
                "max_wall_s": max(m["wall_s"] for m in group),
                "median_cpu_s": statistics.median(m["cpu_user_s"] + m["cpu_system_s"] for m in group),
                "max_peak_rss_kib": max(m["peak_rss_kib"] for m in group),
                "median_stage_ms": {stage: statistics.median(m["stage_ms"][stage] for m in group)
                                    for stage in STAGES},
            })
    from importlib.metadata import version
    result = {
        "protocol": PROTOCOL, "source_sha": args.expected_sha, "mode": "offline_mock",
        "platform": platform.platform(), "architecture": platform.machine(),
        "python": platform.python_version(),
        "versions": {name: version(name) for name in ("ortools", "httpx", "Pillow", "openpyxl")},
        "snapshot_sha256": hashlib.sha256((ROOT / "requirements/arm64-py313.snapshot.txt").read_bytes()).hexdigest(),
        "solver_time_limit_sec": 8, "default_service_min": 10, "dictionary": "disabled",
        "repeats": args.repeats, "measurements": measurements, "summaries": summaries,
        "quality": quality,
    }
    dump(output / "baseline.json", result)
    print(json.dumps({"summaries": summaries, "quality": quality}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "_worker":
        _, _, directory, count, cache, sha = sys.argv
        _worker(directory, int(count), cache, sha)
    else:
        _main()
