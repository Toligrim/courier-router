import io
import json
from types import SimpleNamespace

import pytest
from openpyxl import Workbook

from courier_router import cli, diagnostics as d, yandex_maps as ym
from courier_router.errors import GeocodingError


PRIVATE = "Санкт-Петербург, ул Учебная, д 12, кв. 9876"
PHONE = "8 (000) 000-00-00"
SECRET = "synthetic-private-exception-token"


@pytest.fixture
def scenario(tmp_path, monkeypatch, diagnostics_logger):
    _, logger = diagnostics_logger
    path = tmp_path / "events.jsonl"
    console = io.StringIO()
    d.configure_logging(path, console=console)
    monkeypatch.setattr(cli, "Config", lambda: SimpleNamespace(
        db_path=str(tmp_path / "db.sqlite"), default_service_min=10,
        geocoder="yandex", router="ors", llm_provider="none", address_dictionary_dir="",
        depot_lat="60.0", depot_lon="30.0", depot_address="Синтетическая база",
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
    assert all("reason_codes" in row for row in data["stops"])
    text = file.read_text() + s.path.read_text() + s.console.getvalue()
    for value in ("9876", PHONE, "Учебная", "private-input", "private-card",
                  SECRET, "960001", "960002", "960003"):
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
