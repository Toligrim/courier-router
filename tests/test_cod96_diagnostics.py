import io
import json
from types import SimpleNamespace
from pathlib import Path

import pytest
from openpyxl import Workbook

from courier_router import cli, diagnostics as d, yandex_maps as ym
from courier_router.errors import GeocodingError


PRIVATE = "Санкт-Петербург, ул Учебная, д 12, кв. 9876"
PHONE = "8 (000) 000-00-00"
SECRET = "synthetic-private-exception-token"


@pytest.fixture
def scenario(tmp_path, monkeypatch, diagnostics_logger):
    path = tmp_path / "events.jsonl"
    console = io.StringIO()
    d.configure_logging(path, console=console)
    monkeypatch.setattr(cli, "Config", lambda: SimpleNamespace(
        db_path=str(tmp_path / "db.sqlite"), default_service_min=10,
        geocoder="yandex", router="ors", llm_provider="none", address_dictionary_dir="",
        depot_lat="60.0", depot_lon="30.0", depot_address="Синтетическая база",
        solver_time_limit_sec=2, tile_url="https://example.invalid", tile_user_agent="synthetic",
    ))
    book = Workbook()
    for index in range(3):
        address = PRIVATE.replace("д 12", f"д {12 + index}")
        book.active.append(["Доставка", 960001 + index, PHONE, "", address, "", "", "Бесплатно"])
    source = tmp_path / "private-input.xlsx"
    book.save(source)
    book.close()
    out = tmp_path / "run"
    args = SimpleNamespace(xlsx=str(source), output=str(out), allow_low_confidence=False,
                           date="2026-01-01", depart="10:00", end="open", quiet=True)

    def card(query):
        number = next(n for n in (12, 13, 14) if f"д {n}" in query)
        return ym.YResult(60.0, 30.0, f"Учебная улица, {number}", "Санкт-Петербург",
                          "https://example.invalid/private-card", True)

    def lookup(jobs):
        return {key: card(query) for key, query, _ in jobs}

    monkeypatch.setattr(ym, "lookup_batch", lookup)
    return SimpleNamespace(args=args, out=out, path=path, console=console, card=card)


# Reuse existing logging fixture without importing legacy customer inputs.
from test_diagnostics import diagnostics_logger  # noqa: E402,F401


def _safe_report(s):
    file = s.out / "geocoding-diagnostics.json"
    data = json.loads(file.read_text())
    assert file.stat().st_mode & 0o777 == 0o600
    assert data["schema_version"] == 1
    assert set(data) == {"schema_version", "request_id", "run_id", "complete", "stops"}
    assert [row["source_row"] for row in data["stops"]] == [1, 2, 3]
    schema = json.loads((Path(__file__).resolve().parents[1] / "docs" /
                         "geocoding-diagnostics.schema.json").read_text())
    row_schema = schema["properties"]["stops"]["items"]
    for row in data["stops"]:
        assert set(row_schema["required"]) <= set(row) <= set(row_schema["properties"])
        assert row["outcome"] in row_schema["properties"]["outcome"]["enum"]
        assert set(row["reason_codes"]) <= d.REASON_CODES
        assert len(row["reason_codes"]) == len(set(row["reason_codes"]))
    text = file.read_text() + s.path.read_text() + s.console.getvalue()
    for value in ("кв. 9876", PHONE, "Учебная", "private-input", "private-card", SECRET):
        assert value not in text
    events = [json.loads(line) for line in s.path.read_text().splitlines()]
    related = [e for e in events if e.get("request_id") == data["request_id"]]
    assert related and all(e["run_id"] == data["run_id"] for e in related)
    return data, related


def test_reports_saved_before_matrix_failure(scenario, monkeypatch):
    s = scenario

    class Router:
        def matrix(self, coords):
            assert (s.out / "geocoding-report.json").is_file()
            assert (s.out / "geocoding-diagnostics.json").is_file()
            raise RuntimeError(f"{PRIVATE} {PHONE} {SECRET}")

    monkeypatch.setattr(cli, "get_router", lambda c: Router())
    with pytest.raises(RuntimeError, match=SECRET):
        cli.cmd_plan(s.args)
    report, events = _safe_report(s)
    assert report["complete"] is True
    assert [r["outcome"] for r in report["stops"]] == ["accepted"] * 3
    assert all("house_match" in r["reason_codes"] for r in report["stops"])
    assert any(e.get("stage_code") == "matrix_error" for e in events)
    assert (s.out / "geocoding-report.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("kind,outcome,reason", [
    ("mismatch", "rejected", "strong_mismatch"),
    ("not_found", "not_found", "not_found"),
    ("timeout", "technical_error", "timeout"),
])
def test_failure_report_preserves_all_row_slots(scenario, monkeypatch, kind, outcome, reason):
    s = scenario

    def lookup(jobs):
        result = {}
        for key, query, _ in jobs:
            value = s.card(query)
            if "д 13" in query:
                if kind == "mismatch":
                    value.title = "Другая улица, 99"
                elif kind == "not_found":
                    value = None
                else:
                    value = GeocodingError("timeout", f"{PRIVATE} {PHONE} {SECRET}")
            result[key] = value
        return result

    monkeypatch.setattr(ym, "lookup_batch", lookup)
    monkeypatch.setattr(cli, "get_router", lambda c: pytest.fail("ORS must not be called"))
    with pytest.raises(RuntimeError):
        cli.cmd_plan(s.args)
    report, events = _safe_report(s)
    assert report["complete"] is False
    assert [r["outcome"] for r in report["stops"]] == ["accepted", outcome, "not_attempted"]
    assert reason in report["stops"][1]["reason_codes"]
    assert report["stops"][1]["resolver_version"] == cli.RESOLVER_VERSION
    assert report["stops"][1]["extractor_version"] == cli._YANDEX_EXTRACTOR_VERSION
    assert report["stops"][1]["normalization_status"] == "unavailable"
    assert any(e["event"] == "geocoder.stop.diagnostic" and e.get("source_row") == 2
               and e["outcome"] == outcome for e in events)
    assert any(e.get("stage_code") == "geocode_error" for e in events)
    assert not (s.out / "geocoding-report.json").exists()


def test_log_allowlist_drops_arbitrary_text(scenario):
    s = scenario
    with d.log_context(request_id="synthetic", run_id="synthetic"):
        try:
            raise RuntimeError(f"{PRIVATE} {PHONE} {SECRET}")
        except RuntimeError:
            d.log_event("synthetic.failure", exc_info=True, query=PRIVATE, title=PRIVATE,
                        phone=PHONE, url="https://example.invalid/private-card",
                        detail=SECRET, reason_codes=["house_match", PRIVATE])
    text = s.path.read_text() + s.console.getvalue()
    assert all(value not in text for value in (PRIVATE, PHONE, SECRET, "private-card"))
    last = json.loads(s.path.read_text().splitlines()[-1])
    assert last["error_type"] == "RuntimeError"
    assert last["reason_codes"] == ["house_match"]
    assert last["redacted"] == "[REDACTED]"



def test_parse_failure_has_empty_diagnostic_report(scenario, monkeypatch):
    s = scenario
    def fail(*args):
        raise ValueError(f"{PRIVATE} {PHONE} {SECRET}")
    monkeypatch.setattr(cli, "read_table", fail)
    monkeypatch.setattr(cli, "get_router", lambda c: pytest.fail("ORS must not be called"))
    with pytest.raises(ValueError):
        cli.cmd_plan(s.args)
    report = json.loads((s.out / "geocoding-diagnostics.json").read_text())
    assert report["complete"] is False and report["stops"] == []
    events = [json.loads(line) for line in s.path.read_text().splitlines()]
    assert any(e.get("request_id") == report["request_id"] and
               e.get("stage_code") == "parse_error" for e in events)
    assert SECRET not in s.path.read_text()


def test_save_failure_blocks_matrix(scenario, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("synthetic disk error")
    monkeypatch.setattr(cli, "write_diagnostic_report", fail)
    monkeypatch.setattr(cli, "get_router", lambda c: pytest.fail("ORS must not be called"))
    with pytest.raises(OSError, match="synthetic disk error"):
        cli.cmd_plan(scenario.args)
    events = [json.loads(line) for line in scenario.path.read_text().splitlines()]
    assert any(e.get("stage_code") == "diagnostics_error" for e in events)


def test_failed_pdf_keeps_safe_report_and_request_id(scenario, tmp_path, monkeypatch):
    from courier_router import web
    from test_web import _client_logged_in
    s = scenario

    def convert(pdf, xlsx):
        xlsx.write_bytes(Path(s.args.xlsx).read_bytes())
        return xlsx, []

    class Router:
        def matrix(self, coords):
            raise RuntimeError(f"{PRIVATE} {PHONE} {SECRET}")

    monkeypatch.setattr(web, "convert_pdf_to_xlsx", convert)
    monkeypatch.setattr(cli, "get_router", lambda c: Router())
    with _client_logged_in(monkeypatch, tmp_path, username="synthetic-user") as client:
        response = client.post("/routes", data={"day": "2026-01-01", "depart": "10:00"},
                               files={"table": ("synthetic.pdf", b"synthetic")},
                               follow_redirects=False)
    assert response.status_code == 400
    request_id = response.headers["X-Request-ID"]
    assert request_id in response.text and SECRET not in response.text
    safe, = (tmp_path / "runs").rglob("geocoding-diagnostics.json")
    assert list(safe.parent.iterdir()) == [safe]
    data = json.loads(safe.read_text())
    assert data["request_id"] == request_id
    assert data["run_id"] == safe.parent.name
    assert data["complete"] and len(data["stops"]) == 3
    logs = [json.loads(line) for line in s.path.read_text().splitlines()]
    assert any(e.get("request_id") == request_id and e.get("run_id") == data["run_id"]
               and e.get("stage_code") == "matrix_error" for e in logs)
    assert all(value not in safe.read_text() + s.path.read_text() for value in (PRIVATE, PHONE, SECRET))



@pytest.mark.parametrize("failure,stage_code", [
    ("solver", "solver_error"), ("geometry", "geometry_error"), ("render", "render_error"),
])
def test_later_stage_failure_keeps_geocoding_reports(scenario, monkeypatch, failure, stage_code):
    s = scenario

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic stage failure")

    class Router:
        def matrix(self, coords):
            n = len(coords)
            return ([[0 if i == j else 300 for j in range(n)] for i in range(n)],
                    [[0 if i == j else 1000 for j in range(n)] for i in range(n)])

        def geometry(self, coords):
            if failure == "geometry":
                fail()
            return list(coords)

    monkeypatch.setattr(cli, "get_router", lambda c: Router())
    if failure == "solver":
        monkeypatch.setattr(cli, "solve_single_vehicle", fail)
    monkeypatch.setattr(cli, "render_map", fail if failure == "render" else
                        lambda *args, **kwargs: pytest.fail("render must not be reached"))
    with pytest.raises(RuntimeError, match="synthetic stage failure"):
        cli.cmd_plan(s.args)
    report, events = _safe_report(s)
    assert report["complete"]
    assert (s.out / "geocoding-report.json").is_file()
    assert any(e.get("stage_code") == stage_code for e in events)


def test_alias_and_existing_cache_have_safe_source_codes(scenario, tmp_path, monkeypatch):
    s = scenario

    class Router:
        def matrix(self, coords):
            raise RuntimeError("synthetic matrix failure")

    monkeypatch.setattr(cli, "get_router", lambda c: Router())
    with pytest.raises(RuntimeError, match="synthetic matrix failure"):
        cli.cmd_plan(s.args)
    db = cli.Storage(str(tmp_path / "db.sqlite"))
    try:
        db.put_alias(PRIVATE, "", 60.01, 30.01)
        address = PRIVATE.replace("д 12", "д 13")
        old = db.get_geocode(address, "")
        old.raw["_resolver"].pop("reasons")
        db.put_geocode(address, "", old)
    finally:
        db.con.close()
    monkeypatch.setattr(ym, "lookup_batch", lambda *args: pytest.fail("warm cache must not call provider"))
    with pytest.raises(RuntimeError, match="synthetic matrix failure"):
        cli.cmd_plan(s.args)
    report, _ = _safe_report(s)
    first, second, third = report["stops"]
    assert first["source"] == "alias" and "alias_hit" in first["reason_codes"]
    assert second["source"] == "cache" and "legacy_evidence_unavailable" in second["reason_codes"]
    assert third["source"] == "cache" and "final_cache_hit" in third["reason_codes"]


@pytest.mark.parametrize("override", [False, True])
def test_review_diagnostic_saved_but_not_routed(scenario, monkeypatch, override):
    s = scenario
    s.args.allow_low_confidence = override

    def lookup(jobs):
        result = {}
        for key, query, _ in jobs:
            value = s.card(query)
            if "д 13" in query:
                value.is_house = False
            result[key] = value
        return result

    monkeypatch.setattr(ym, "lookup_batch", lookup)
    monkeypatch.setattr(cli, "get_router", lambda c: pytest.fail("review must not reach router"))
    with pytest.raises(GeocodingError) as caught:
        cli.cmd_plan(s.args)
    assert caught.value.code == "policy_review_required"
    report, _ = _safe_report(s)
    assert report["complete"]
    assert [r["outcome"] for r in report["stops"]] == ["accepted", "review", "accepted"]
    assert "policy_review_required" in report["stops"][1]["reason_codes"]
    assert not (s.out / "route.json").exists()
