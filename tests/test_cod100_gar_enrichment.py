"""Synthetic GAR context accuracy, compatibility and publication regressions."""
from __future__ import annotations

from contextlib import closing
from dataclasses import FrozenInstanceError
import json
import sqlite3
import xml.etree.ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from courier_router.address_components import parse_address
from courier_router.address_dictionary import AddressDictionary
from courier_router.fns_import import file_hash, validate_dictionary
from courier_router import fns_update as updater
from courier_router.gar_enrichment import GarSnapshot, enrich_address
from courier_router.geocode import normalize_address_input


@pytest.fixture
def typed_archive(tmp_path):
    def make(version="20261020", *, rename=None):
        rows = [
            (1, "47", "Ленинградская", "обл", 1, 0),
            (2, "47", "Учебный", "р-н", 2, 1),
            (3, "47", "Тестоград", "г", 5, 2),
            (4, "47", "Дублино", "г", 5, 2),
            (5, "47", "Северный", "пос", 6, 3),
            (6, "47", "Береговой", "мкр", 7, 3),
            (7, "47", "Полевой", "тер", 7, 3),
            (8, "47", "Садовый", "снт", 7, 3),
            (9, "47", "Другой", "мкр", 7, 4),
            (10, "78", "Санкт-Петербург", "г", 1, 0),
            (11, "78", "Дублино", "г", 5, 10),
            (100, "47", "Учебная", "ул", 8, 3),
            (101, "47", "Лесная", "ул", 8, 6),
            (102, "47", "Тихая", "ул", 8, 7),
            (103, "47", "Садовая", "ул", 8, 8),
            (104, "47", "Малая Морская", "ул", 8, 3),
            (105, "47", "Большая Морская", "ул", 8, 3),
            (106, "47", "Комендантский", "пр-кт", 8, 3),
            (107, "47", "15-я Учебная", "ул", 8, 3),
            (108, "47", "Длинноименованная Дуба", "ул", 8, 3),
            (109, "47", "Солнечная", "ул", 8, 3),
            (110, "47", "Дублирующая", "ул", 8, 4),
            (111, "47", "Солначная", "ул", 8, 3),
            (112, "47", "Советская", "ул", 8, 3),
            (113, "47", "Советская", "ул", 8, 4),
            (114, "47", "Северная", "ул", 8, 5),
            (115, "47", "Друговая", "ул", 8, 9),
            (116, "47", "Сверхдлинноименованая Сад", "ул", 8, 3),
            (117, "47", "Сверхдлинноименованная Сада", "ул", 8, 3),
            (200, "78", "Гороховая", "ул", 8, 10),
            (201, "78", "Комендантский", "пр-кт", 8, 10),
            (202, "78", "Дублирующая", "ул", 8, 11),
            (203, "78", "Уникальная", "ул", 8, 11),
        ]
        path = tmp_path / f"typed-{version}.zip"
        with ZipFile(path, "w", ZIP_DEFLATED) as archive:
            for region in ("47", "78"):
                objects, hierarchy = ET.Element("ADDRESSOBJECTS"), ET.Element("ITEMS")
                for oid, r, name, kind, level, parent in rows:
                    if r != region:
                        continue
                    ET.SubElement(objects, "OBJECT", ID=str(oid), OBJECTID=str(oid),
                                  OBJECTGUID=f"synthetic-{oid}", NAME=(rename or {}).get(oid, name),
                                  TYPENAME=kind, LEVEL=str(level), ISACTIVE="1", ISACTUAL="1")
                    ET.SubElement(hierarchy, "ITEM", ID=str(oid), OBJECTID=str(oid),
                                  PARENTOBJID=str(parent), ISACTIVE="1")
                for kind, tree in (("AS_ADDR_OBJ", objects), ("AS_ADM_HIERARCHY", hierarchy)):
                    archive.writestr(f"{region}/{kind}_{version}_test.XML", ET.tostring(tree, encoding="utf-8"))
        return path
    return make


@pytest.fixture
def typed_root(tmp_path, typed_archive):
    root = tmp_path / "typed"
    updater.update(root, source=typed_archive(), version="20261020", min_streets=1, canaries=False)
    return root


LO = "Ленинградская обл, г Тестоград, "
# Expected ID is synthetic street-level evidence only, never building approval.
MATRIX = [
    ("unknown-micro", LO + "мкр Незнакомый, ул Учебная, д 12", 100, "exact_partial_context"),
    ("known-micro", LO + "мкр Береговой, ул Лесная, д 12", 101, "exact"),
    ("known-territory", LO + "тер Полевой, ул Тихая, д 12", 102, "exact"),
    ("known-snt", LO + "СНТ Садовый, ул Садовая, д 12", 103, "exact"),
    ("unknown-area-typo", LO + "мкр Незнакомый, ул Учбная, д 12", None, "not_found"),
    ("explicit-region", "Ленинградская обл, г Дублино, ул Дублирующая, д 12", 110, "exact"),
    ("same-city-cross-region", "г Дублино, ул Уникальная, д 12", None, "ambiguous_context"),
    ("wrong-region", "Санкт-Петербург, г Тестоград, ул Учебная, д 12", None, "context_conflict"),
    ("known-area-other-city", LO + "мкр Другой, ул Учебная, д 12", None, "context_conflict"),
    ("wrong-area-role", LO + "мкр Полевой, ул Учебная, д 12", None, "unknown_context"),
    ("unknown-snt", LO + "СНТ Неизвестный, ул Учебная, д 12", None, "unknown_context"),
    ("unknown-area-conflict", LO + "мкр Незнакомый, ул Лесная, д 12", None, "context_conflict"),
    ("known-typo", LO + "пр Коменданский, д 12 к 2, кв 7", 106, "corrected"),
    ("protected-name", LO + "ул Малая Морская, д 12", 104, "exact"),
    ("protected-confusable", LO + "ул Малaя Морская, д 12", None, "not_found"),
    ("protected-number", LO + "ул 16-я Учебная, д 12", None, "not_found"),
    ("one-common-word", LO + "ул Длинноименованная Дуб, д 12", None, "not_found"),
    ("close-tie", LO + "ул Солничная, д 12", None, "ambiguous_street"),
    ("ineligible-competitor", LO + "ул Сверхдлинноименованная Сад, д 12", None, "ambiguous_street"),
    ("same-street-region-only", "Ленинградская обл, ул Советская, д 12", None, "ambiguous_street"),
    ("no-admin", "мкр Береговой, ул Лесная, д 12", None, "missing_context"),
    ("outside-coverage", "Московская область, ул Учебная, д 12", None, "unknown_context"),
    ("settlement-type", "Ленинградская обл, г Северный, ул Северная, д 12", None, "unknown_context"),
    ("district", "Ленинградская обл, Учебный р-н, г Тестоград, ул Учебная, д 12", 100, "exact"),
    ("federal-typo", "СПб, ул Горохвая, д 12", 200, "corrected"),
    ("unknown-territory", LO + "тер Незнакомая, ул Учебная, д 12", 100, "exact_partial_context"),
    ("territory-only", "Ленинградская обл, тер Полевой, д 12", None, "unparsed"),
]


@pytest.mark.parametrize(("case_id", "address", "target_id", "status"), MATRIX, ids=[x[0] for x in MATRIX])
def test_context_matrix(typed_root, case_id, address, target_id, status, record_property):
    snapshot = GarSnapshot.open_current(typed_root)
    parts = parse_address(address, "Зона курьера")
    enriched = enrich_address(parts, snapshot)
    assert enriched.status == status
    assert enriched.street_object_id == target_id
    assert enriched.original == parts
    assert enriched.dictionary_version == snapshot.version
    assert enriched.typed_context_version == enriched.enrichment_version == 1
    for field in ("original", "region", "district_admin", "settlement", "parent_localities", "areas",
                  "house", "block", "building", "litera", "flat", "flat_kind", "entrance",
                  "floor", "delivery_notes", "courier_zone", "unresolved", "reason_codes"):
        assert getattr(enriched.effective, field) == getattr(parts, field), field
    if target_id is None:
        assert enriched.effective == parts
    else:
        assert enriched.effective.street.evidence[-1].source == "gar"
        assert enriched.effective.street.evidence[-1].ref == f"{snapshot.version}:street:{target_id}"
        assert enriched.candidates[0].object_id == target_id
    if status == "corrected":
        assert enriched.effective.street.confidence == "supported"
        assert enriched.effective.street.value != parts.street.value
    if status == "exact_partial_context":
        assert enriched.unverified_areas == parts.areas
        assert enriched.effective.areas == parts.areas
    legacy = AddressDictionary.open_current(typed_root).normalize(normalize_address_input(address))
    record_property("case_id", case_id)
    record_property("expected_street_id", str(target_id))
    record_property("legacy_status", legacy.status)
    record_property("legacy_street_id", str(legacy.object_id))
    record_property("v2_status", enriched.status)
    record_property("v2_street_id", str(enriched.street_object_id))


def test_synthetic_accuracy_summary(typed_root, record_property):
    legacy = AddressDictionary.open_current(typed_root)
    typed = GarSnapshot.open_current(typed_root)
    counts = {name: {"correct": 0, "wrong_proposal": 0, "missed": 0, "safe_abstention": 0}
              for name in ("legacy", "v2")}
    for _, address, target, _ in MATRIX:
        observed = {"legacy": legacy.normalize(normalize_address_input(address)).object_id,
                    "v2": enrich_address(parse_address(address), typed).street_object_id}
        for name, actual in observed.items():
            bucket = ("safe_abstention" if target is None else "missed") if actual is None else (
                "correct" if actual == target else "wrong_proposal")
            counts[name][bucket] += 1
    assert counts["v2"]["wrong_proposal"] == counts["v2"]["missed"] == 0
    assert counts["legacy"]["wrong_proposal"] >= 2
    assert counts["legacy"]["missed"] >= 3
    record_property("street_accuracy_matrix", json.dumps(counts, sort_keys=True))


def test_old_flat_snapshot_does_not_invent_typed_roles(typed_root):
    db = typed_root / "current" / "streets.sqlite"
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("DROP TABLE street_paths")
        con.execute("DELETE FROM metadata WHERE key='typed_context_version'")
    assert AddressDictionary.open_current(typed_root).normalize(LO + "ул Учебная, д 12").object_id == 100
    snapshot = GarSnapshot.open_current(typed_root)
    assert snapshot.typed_context_version is None
    parts = parse_address(LO + "ул Учебная, д 12")
    for value in (snapshot, None):
        result = enrich_address(parts, value)
        assert result.status == "no_typed_snapshot"
        assert result.effective == parts and result.street_object_id is None
    assert validate_dictionary(db, min_streets=1)["version"] == "20261020"


def test_snapshot_is_immutable_and_pinned_through_rotation(typed_root, typed_archive):
    pinned = GarSnapshot.open_current(typed_root)
    parts = parse_address(LO + "ул Учебная, д 12")
    assert enrich_address(parts, pinned).street_object_id == 100
    with pytest.raises(FrozenInstanceError):
        pinned.version = "changed"
    with pytest.raises(FrozenInstanceError):
        pinned.streets[0].ancestry[0].name = "changed"
    updater.update(typed_root, source=typed_archive("20261021", rename={100: "Совершенно другая"}),
                   version="20261021", min_streets=1, canaries=False)
    assert enrich_address(parts, pinned).street_object_id == 100
    fresh = GarSnapshot.open_current(typed_root)
    assert fresh.version == "20261021"
    assert enrich_address(parts, fresh).street_object_id is None
    assert updater.rollback(typed_root, min_streets=1)["version"] == "20261020"
    assert enrich_address(parts, GarSnapshot.open_current(typed_root)).street_object_id == 100


def test_rollback_to_legacy_generation_is_supported(typed_root, typed_archive):
    db = typed_root / "current" / "streets.sqlite"
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("DROP TABLE street_paths")
        con.execute("DELETE FROM metadata WHERE key='typed_context_version'")
    manifest_path = typed_root / "current" / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest.pop("typed_context_version", None)
    manifest["sha256"] = file_hash(db)
    manifest_path.write_text(json.dumps(manifest))
    updater.update(typed_root, source=typed_archive("20261021"), version="20261021",
                   min_streets=1, canaries=False)
    assert GarSnapshot.open_current(typed_root).typed_context_version == 1
    updater.rollback(typed_root, min_streets=1)
    assert GarSnapshot.open_current(typed_root).typed_context_version is None
    assert AddressDictionary.open_current(typed_root).version == "20261020"


@pytest.mark.parametrize("damage", ["missing", "bad-root", "bad-role-version"])
def test_invalid_typed_path_prevents_publication(typed_root, typed_archive, monkeypatch, damage):
    original = updater.build_dictionary
    def damaged(archive, db, version):
        stats = original(archive, db, version)
        with closing(sqlite3.connect(db)) as con, con:
            if damage == "missing":
                con.execute("DELETE FROM street_paths WHERE object_id=100")
            elif damage == "bad-root":
                con.execute("UPDATE street_paths SET ancestry=? WHERE object_id=100",
                            (json.dumps([[10, 1, "г", "Санкт-Петербург"]]),))
            else:
                con.execute("UPDATE metadata SET value='99' WHERE key='typed_context_version'")
        return stats
    monkeypatch.setattr(updater, "build_dictionary", damaged)
    with pytest.raises(ValueError):
        updater.update(typed_root, source=typed_archive("20261021"), version="20261021",
                       min_streets=1, canaries=False)
    assert GarSnapshot.open_current(typed_root).version == "20261020"
    assert not list(typed_root.glob(".staging-*"))
