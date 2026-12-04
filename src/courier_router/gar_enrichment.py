"""COD-100: read-only GAR street evidence, not building identity or route approval."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
import json
from pathlib import Path
import re
import sqlite3

from .address_components import AddressComponents, Component, Evidence, NamedPlace, normalize_name
from .address_dictionary import SCHEMA_VERSION, _edits, _PROTECTED, load_current_snapshot

TYPED_CONTEXT_VERSION = 1
ENRICHMENT_VERSION = 1
_REGION_CODES = {
    NamedPlace("oblast", "ленинградская область"): "47",
    NamedPlace("federal_city", "санкт-петербург"): "78",
}
_ROOT_NAMES = {"47": {"ленинградская", "ленинградская область"},
               "78": {"санкт-петербург"}}
_LOCALITY_TYPES = {
    "г": "city", "город": "city",
    "пос": "settlement", "п": "settlement", "поселок": "settlement",
    "дер": "village", "д": "village", "деревня": "village",
    "с": "rural_locality", "село": "rural_locality", "пгт": "urban_settlement",
}
_AREA_TYPES = {
    "мкр": "microdistrict", "микрорайон": "microdistrict",
    "тер": "territory", "территория": "territory",
    "снт": "snt", "тер. снт": "snt", "тер снт": "snt",
}
_PROTECTED_WORDS = _PROTECTED | {
    "большое", "малое", "большие", "малые", "верхнее", "нижнее",
    "северный", "южный", "восточный", "западный", "старый", "новый",
    "северное", "южное", "восточное", "западное", "старое", "новое",
    "первый", "второй", "третий", "первая", "вторая", "третья",
}


def _key(value: str) -> str:
    # Preserve word and numeric boundaries; no bag-of-words or hyphen deletion.
    return normalize_name(value).translate(str.maketrans({"–": "-", "—": "-", "‐": "-", "\u2011": "-"}))


def _street_key(name: str, kind: str) -> str:
    key = _key(name)
    if kind == "линия":
        key = re.sub(r"\s+(?:в\.\s*о\.?|во|васильевского острова)$", " во", key)
    return key


@dataclass(frozen=True)
class GarAncestor:
    object_id: int
    level: int
    kind: str
    name: str


@dataclass(frozen=True)
class GarStreet:
    object_id: int
    name: str
    kind: str
    region: str
    ancestry: tuple[GarAncestor, ...]


@dataclass(frozen=True)
class GarSnapshot:
    version: str
    typed_context_version: int | None
    streets: tuple[GarStreet, ...] = ()

    @classmethod
    def from_database(cls, database: str | Path) -> GarSnapshot:
        """Load a single generation under the caller's publication lock."""
        uri = Path(database).resolve().as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as con:
            meta = dict(con.execute("SELECT key,value FROM metadata"))
            if meta.get("schema_version") != str(SCHEMA_VERSION):
                raise ValueError("Unsupported GAR street schema")
            version = meta["version"]
            if "typed_context_version" not in meta:
                # The old flat set cannot establish a typed geographic match.
                return cls(version, None)
            if meta["typed_context_version"] != str(TYPED_CONTEXT_VERSION):
                raise ValueError("Unsupported GAR typed context version")
            rows = con.execute(
                "SELECT s.object_id,s.name,s.kind,s.region,p.ancestry "
                "FROM streets s LEFT JOIN street_paths p ON s.object_id=p.object_id "
                "ORDER BY s.object_id"
            ).fetchall()
            count = con.execute("SELECT COUNT(*) FROM street_paths").fetchone()[0]
        if count != len(rows) or not rows:
            raise ValueError("GAR street/path count mismatch")
        streets = []
        ancestors = {}
        roots = {}
        for oid, name, kind, region, raw_path in rows:
            if (type(oid) is not int or oid <= 0 or not name.strip() or not kind.strip()
                    or raw_path is None):
                raise ValueError("Missing GAR street ancestry")
            data = json.loads(raw_path)
            if not isinstance(data, list) or not 1 <= len(data) < 32:
                raise ValueError("Invalid GAR ancestry length")
            path = []
            seen = {oid}
            for item in data:
                if (not isinstance(item, list) or len(item) != 4
                        or type(item[0]) is not int or item[0] <= 0
                        or type(item[1]) is not int or item[1] <= 0
                        or not isinstance(item[2], str) or not item[2].strip()
                        or not isinstance(item[3], str) or not item[3].strip()
                        or item[0] in seen):
                    raise ValueError("Invalid GAR ancestry item")
                ancestor = GarAncestor(*item)
                seen.add(ancestor.object_id)
                parent_id = path[-1].object_id if path else None
                record = (region, parent_id, ancestor)
                if ancestors.setdefault(ancestor.object_id, record) != record:
                    raise ValueError("Inconsistent GAR ancestry")
                path.append(ancestors[ancestor.object_id][2])
            root = path[0]
            if (root.level != 1 or any(a.level == 1 for a in path[1:])
                    or region not in _ROOT_NAMES or _key(root.name) not in _ROOT_NAMES[region]
                    or roots.setdefault(region, root.object_id) != root.object_id):
                raise ValueError("Invalid GAR regional root")
            streets.append(GarStreet(oid, name, kind, region, tuple(path)))
        return cls(version, TYPED_CONTEXT_VERSION, tuple(streets))

    @classmethod
    def open_current(cls, root: str | Path) -> GarSnapshot | None:
        return load_current_snapshot(root, cls.from_database)


@dataclass(frozen=True)
class StreetCandidate:
    object_id: int
    street: NamedPlace
    score: float
    evidence: Evidence


@dataclass(frozen=True)
class Enrichment:
    original: AddressComponents
    effective: AddressComponents
    dictionary_version: str | None
    typed_context_version: int | None
    status: str
    street_object_id: int | None = None
    candidates: tuple[StreetCandidate, ...] = ()
    unverified_areas: tuple[Component[NamedPlace], ...] = ()
    enrichment_version: int = ENRICHMENT_VERSION


def _locality(a: GarAncestor, place: NamedPlace) -> bool:
    return (a.level in (5, 6)
            and _LOCALITY_TYPES.get(_key(a.kind).strip(" .")) == place.kind
            and _key(a.name) == _key(place.name))


def _district(a: GarAncestor, place: NamedPlace) -> bool:
    # Administrative and municipal districts are not interchangeable.
    return a.level == 2 and _key(a.name) == _key(place.name)


def _area(a: GarAncestor, place: NamedPlace) -> bool:
    return (a.level == 7 and _AREA_TYPES.get(_key(a.kind).strip(" .")) == place.kind
            and _key(a.name) == _key(place.name))


def _last_locality(street: GarStreet) -> GarAncestor | None:
    return next((a for a in reversed(street.ancestry) if a.level in (5, 6)), None)


def _matches_localities(street: GarStreet, places: tuple[NamedPlace, ...]) -> bool:
    if not places:
        return True
    # Match the explicit parent chain in order and the actual deepest locality.
    last = _last_locality(street)
    if last is None or not _locality(last, places[-1]):
        return False
    remaining = iter(street.ancestry)
    for place in places[:-1]:
        if not any(a != last and _locality(a, place) for a in remaining):
            return False
    return True


def _scripts(value: str) -> set[str]:
    return ({"latin"} if re.search(r"[a-z]", value) else set()) | (
        {"cyrillic"} if re.search(r"[а-я]", value) else set())


def _fuzzy_score(source: str, target: str) -> tuple[float, bool] | None:
    if not 5 <= len(source) <= 160 or len(target) > 160:
        return None
    a, b = source.split(), target.split()
    if ([w for w in a if any(c.isdigit() for c in w)] != [w for w in b if any(c.isdigit() for c in w)]
            or (set(a) & _PROTECTED_WORDS) != (set(b) & _PROTECTED_WORDS)):
        return None
    score = SequenceMatcher(None, source, target, autojunk=False).ratio()
    if score < 0.78:
        return None
    # Ineligible but textually close streets can still veto a correction.
    changed = [(x, y) for x, y in zip(a, b) if x != y]
    eligible = False
    if len(a) == len(b) and len(changed) == 1:
        x, y = changed[0]
        eligible = (min(len(x), len(y)) >= 5
                    and len(_scripts(x)) == 1 and _scripts(x) == _scripts(y)
                    and _edits(x, y) <= (2 if min(len(x), len(y)) >= 10 else 1)
                    and SequenceMatcher(None, x, y, autojunk=False).ratio() >= 0.78)
    return score, eligible


def enrich_address(parts: AddressComponents, snapshot: GarSnapshot | None) -> Enrichment:
    """Conservative parallel V2 lookup; preserve original and every input area."""
    version = snapshot.version if snapshot else None
    context_version = snapshot.typed_context_version if snapshot else None

    def result(status, *, effective=None, street_id=None, candidates=(), unverified=()):
        return Enrichment(parts, effective or parts, version, context_version,
                          status, street_id, tuple(candidates), tuple(unverified))

    if snapshot is None or context_version != TYPED_CONTEXT_VERSION:
        return result("no_typed_snapshot")
    geo = (parts.region, parts.district_admin, *parts.parent_localities,
           parts.settlement, *parts.areas, parts.street)
    if any(c.state in ("ambiguous", "conflict") for c in geo):
        return result("ambiguous_context")
    if (parts.street.state != "known" or parts.street.value is None
            or any(e.rule != "misplaced_flat_marker" for e in parts.unresolved)):
        return result("unparsed")
    region = parts.region.value if parts.region.state == "known" else None
    region_code = _REGION_CODES.get(region)
    if region and region_code is None:
        return result("unknown_context")
    district = parts.district_admin.value if parts.district_admin.state == "known" else None
    locality = parts.settlement.value if parts.settlement.state == "known" else None
    # The parser's supported federal-city default is not an explicit inner city.
    if (region_code == "78" and locality == NamedPlace("city", "санкт-петербург")):
        locality = None
    parents = tuple(c.value for c in parts.parent_localities if c.state == "known" and c.value)
    if parents and not locality:
        return result("ambiguous_context")
    places = (*parents, locality) if locality else ()
    if not (region or district or places):
        return result("missing_context")

    all_rows = snapshot.streets
    scope = tuple(s for s in all_rows if not region_code or s.region == region_code)
    if district:
        if not any(any(_district(a, district) for a in s.ancestry) for s in all_rows):
            return result("unknown_context")
        scope = tuple(s for s in scope if any(_district(a, district) for a in s.ancestry))
    if places:
        if not any(_matches_localities(s, places) for s in all_rows):
            return result("unknown_context")
        scope = tuple(s for s in scope if _matches_localities(s, places))
    if not scope:
        return result("context_conflict")

    # Do not let a street select one of several same-named geographic objects.
    if len({s.region for s in scope}) != 1:
        return result("ambiguous_context")
    if places and len({_last_locality(s).object_id for s in scope}) != 1:
        return result("ambiguous_context")
    if district and len({a.object_id for s in scope for a in s.ancestry if _district(a, district)}) != 1:
        return result("ambiguous_context")

    unverified = []
    strong_locality = bool(places or region_code == "78")
    for component in parts.areas:
        if component.state != "known" or component.value is None:
            return result("ambiguous_context")
        area = component.value
        known = any(any(_area(a, area) for a in s.ancestry) for s in all_rows)
        if known:
            scope = tuple(s for s in scope if any(_area(a, area) for a in s.ancestry))
            if not scope:
                return result("context_conflict")
            if len({a.object_id for s in scope for a in s.ancestry if _area(a, area)}) != 1:
                return result("ambiguous_context")
        elif area.kind in ("microdistrict", "territory") and strong_locality:
            # Unknown supplemental area is not proof of absence. It cannot
            # justify fuzzy correction or match a conflicting known area.
            if any(a.level == 7 and _key(a.name) == _key(area.name)
                   for s in all_rows for a in s.ancestry):
                return result("unknown_context")
            unverified.append(component)
        else:
            return result("unknown_context")

    street = parts.street.value
    key = _street_key(street.name, street.kind)
    rows = tuple(s for s in scope if s.kind == street.kind)
    exact = tuple(s for s in rows if _street_key(s.name, s.kind) == key)

    def candidate(s, score, rule):
        return StreetCandidate(
            s.object_id, NamedPlace(s.kind, _key(s.name)), round(score, 6),
            Evidence("gar", f"{version}:street:{s.object_id}", None, s.name, rule),
        )

    if len(exact) > 1:
        return result("ambiguous_street", candidates=[candidate(s, 1, "gar_exact") for s in exact[:3]],
                      unverified=unverified)
    if exact:
        s = exact[0]
        # An unknown extra area cannot override an existing typed area of the
        # same role on the matching street.
        for component in unverified:
            if any(a.level == 7 and _AREA_TYPES.get(_key(a.kind).strip(" .")) == component.value.kind
                   for a in s.ancestry):
                return result("context_conflict", unverified=unverified)
        c = candidate(s, 1, "gar_exact")
        effective = replace(parts, street=replace(parts.street, evidence=parts.street.evidence + (c.evidence,)))
        return result("exact_partial_context" if unverified else "exact", effective=effective,
                      street_id=s.object_id, candidates=(c,), unverified=unverified)
    if unverified or not strong_locality:
        return result("not_found", unverified=unverified)

    scored = []
    for s in rows:
        match = _fuzzy_score(key, _street_key(s.name, s.kind))
        if match is not None:
            scored.append((match[0], s, match[1]))
    scored.sort(key=lambda pair: (-pair[0], pair[1].object_id))
    if not any(eligible for _, _, eligible in scored):
        return result("not_found")
    candidates = tuple(candidate(s, score, "gar_fuzzy_candidate") for score, s, _ in scored[:3])
    best_score, best, eligible = scored[0]
    if (not eligible or best_score < 0.88 or (len(scored) > 1 and best_score - scored[1][0] < 0.08)
            or (not places and _last_locality(best) is not None)):
        return result("ambiguous_street", candidates=candidates)
    c = candidate(best, best_score, "gar_unique_typo")
    effective = replace(parts, street=Component(c.street, "known", "supported",
                                               parts.street.evidence + (c.evidence,)))
    return result("corrected", effective=effective, street_id=best.object_id,
                  candidates=(c, *candidates[1:]))
