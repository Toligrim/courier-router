"""Small offline checks for the benchmark protocol (no timing assertions)."""
import importlib.util
import json
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("benchmark_offline", ROOT / "scripts/benchmark_offline.py")
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)


@pytest.mark.parametrize("count", bench.SIZES)
def test_synthetic_fixture_identity(count):
    rows = bench.fixture_rows(count)
    assert rows == bench.fixture_rows(count)
    assert len(rows) == count
    assert len({r[1] for r in rows}) == count
    assert len({r[4] for r in rows}) == count
    assert all(r[2] == "" for r in rows)
    assert len({bench.point(i) for i in range(1, count + 1)}) == count


def _junit(tmp_path, corpus, missing=None):
    suite = ET.Element("testsuite")
    for case in corpus["cases"]:
        if case["id"] == missing:
            continue
        observed = case.get("known_v1", case["expected"])
        test = ET.SubElement(suite, "testcase", name=case["id"])
        props = ET.SubElement(test, "properties")
        for key, value in (("case_id", case["id"]), ("resolver_status", observed["status"]),
                           ("route_outcome", observed["outcome"])):
            ET.SubElement(props, "property", name=key, value=value)
    path = tmp_path / "synthetic-junit.xml"
    ET.ElementTree(suite).write(path)
    return path


def test_quality_distinguishes_false_accept_and_unsafe_review(tmp_path):
    corpus = json.loads((ROOT / "tests/fixtures/cod95_yandex.json").read_text())
    # This unit test creates XML from known observations. Actual measurements
    # must come from real pytest JUnit, never from this synthetic helper.
    result = bench.quality_from_junit(corpus, _junit(tmp_path, corpus))
    expected = {c["id"] for c in corpus["cases"] if c.get("known_v1")}
    assert set(result["contract_differences"]) == expected
    assert result["quality_gate_pass"] == (not expected)
    assert set(result["false_accept"]).isdisjoint(result["unsafe_review"])
    for key in result["false_accept"]:
        assert result["observed"][key]["route_outcome"] == "accepted"
    for key in result["unsafe_review"]:
        assert result["observed"][key]["route_outcome"] == "review"


def test_quality_rejects_missing_case(tmp_path):
    corpus = json.loads((ROOT / "tests/fixtures/cod95_yandex.json").read_text())
    with pytest.raises(ValueError, match="Incomplete"):
        bench.quality_from_junit(corpus, _junit(tmp_path, corpus, missing=corpus["cases"][0]["id"]))
