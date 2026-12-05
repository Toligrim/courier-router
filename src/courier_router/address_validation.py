"""COD-101: structured V2 address verdict, separate from search and route policy.

Provider evidence is private. No network, cache, database or route acceptance.
"""
from __future__ import annotations

from dataclasses import dataclass, fields, replace
import re
from typing import Literal

from .address_components import (
    AddressComponents, Component, Evidence, NamedPlace, PARSER_VERSION, SCHEMA_VERSION,
    normalize_name, parse_address,
)
from .gar_enrichment import Enrichment, _street_key

STRUCTURED_RESOLVER_VERSION = 8
Relation = Literal["match", "missing_request", "missing_candidate", "conflict",
                   "ambiguous", "not_applicable"]
Status = Literal["verified", "review", "rejected", "not_found", "technical_error"]
_CRITICAL = ("region", "settlement", "street", "house")
_FIELDS = ("region", "district_admin", "settlement", "street", "house", "block", "building", "litera")
_FEDERAL_REGION = NamedPlace("federal_city", "санкт-петербург")
_FEDERAL_CITY = NamedPlace("city", "санкт-петербург")
_COUNTRY = re.compile(r"(?:россия|рф|российская федерация)", re.I)
_BARE_LOCALITY = re.compile(r"[а-яё]+(?:[ -][а-яё]+)*", re.I)
_HARMLESS = {"misplaced_flat_marker"}
_TECHNICAL_CODES = frozenset({"timeout", "unavailable", "blocked", "extraction",
                             "http_error", "transport_error", "internal_error"})


@dataclass(frozen=True)
class ProviderCard:
    title: str
    subtitle: str
    is_house: bool
    lat: float | None = None
    lon: float | None = None
    provider_ref: str | None = None
    object_kind: Literal["house", "organization", "street", "unknown"] = "unknown"


@dataclass(frozen=True)
class CandidateAddress:
    card: ProviderCard
    title_parts: AddressComponents
    subtitle_parts: AddressComponents
    components: AddressComponents


@dataclass(frozen=True)
class ComponentComparison:
    field: str
    relation: Relation
    request_evidence: tuple[Evidence, ...]
    candidate_evidence: tuple[Evidence, ...]


@dataclass(frozen=True)
class ValidationResult:
    status: Status
    reason_codes: tuple[str, ...]
    components: tuple[ComponentComparison, ...] = ()
    ambiguous: bool = False
    resolver_version: int = STRUCTURED_RESOLVER_VERSION
    parser_version: int = PARSER_VERSION

    @property
    def legacy_status(self) -> str:
        """Only a status bridge, NOT a route authorization or a cache hit."""
        return "strong_mismatch" if self.status == "rejected" else self.status


def _unresolved(parts: AddressComponents) -> tuple[Evidence, ...]:
    return tuple(e for e in parts.unresolved if e.rule not in _HARMLESS
                 and not (e.raw and _COUNTRY.fullmatch(e.raw.strip())))


def _house_insertion(raw: str) -> int | None:
    """Yandex house titles can have a bare number after a marked street.

    Insert an explicit parse marker only for a unique numeric clause after a
    fully recognized street, without reading any value from the request.
    """
    positions = []
    matches = list(re.finditer(r"(?<!\w)[0-9]", raw))
    if len(matches) > 32:
        return None
    for match in matches:
        pos = match.start()
        if not pos or raw[pos - 1] not in " ,;\t":
            continue
        before = parse_address(raw[:pos].rstrip(" ,;\t"))
        if (before.street.state != "known" or before.house.state != "missing"
                or _unresolved(before)
                or any(getattr(before, k).state != "missing" for k in ("block", "building", "litera"))):
            continue
        clause = re.split(r"[,;]", raw[pos:], maxsplit=1)[0].strip()
        number = parse_address("д " + clause)
        if (number.house.state == "known" and not _unresolved(number)
                and all(getattr(number, k).state in ("known", "missing")
                        for k in ("block", "building", "litera"))
                and all(getattr(number, k).state == "missing" for k in ("flat", "entrance", "floor"))):
            positions.append(pos)
    return positions[0] if len(positions) == 1 else None


def _provider_parts(raw: str, field: str) -> AddressComponents:
    if len(raw) > 1024:
        # Never verify a silently truncated provider field.
        return replace(parse_address(""), original=raw,
                       unresolved=(Evidence("provider", field, None, None, "provider_field_too_long"),))
    pos = _house_insertion(raw) if field == "title" else None
    transformed = raw if pos is None else raw[:pos] + "д " + raw[pos:]
    parts = parse_address(transformed)

    def evidence(e: Evidence) -> Evidence:
        if e.span is None:
            return replace(e, source="provider", ref=field)
        start, end = e.span
        if pos is not None:
            def offset(n):
                return n if n <= pos else max(pos, n - 2)
            start, end = offset(start), offset(end)
        rule = ("provider_title_house_slot" if pos is not None and e.span[0] == pos
                and e.rule == "explicit_house" else e.rule)
        return Evidence("provider", field, (start, end), raw[start:end], rule)

    def component(c: Component) -> Component:
        return replace(c, evidence=tuple(evidence(e) for e in c.evidence))

    updates = {}
    for f in fields(parts):
        value = getattr(parts, f.name)
        if isinstance(value, Component):
            updates[f.name] = component(value)
    updates.update(original=raw, areas=tuple(component(c) for c in parts.areas),
                   parent_localities=tuple(component(c) for c in parts.parent_localities),
                   unresolved=tuple(evidence(e) for e in parts.unresolved))
    parts = replace(parts, **updates)

    # In a regional Yandex subtitle one unmarked, standalone locality name
    # commonly precedes the region. The slot proves a name/role, not legal type.
    # Do not infer it from the request, or turn arbitrary title text into a city.
    unknown = _unresolved(parts)
    if (field == "subtitle" and parts.region.state == "known"
            and parts.settlement.state == "missing" and len(unknown) == 1
            and parts.street.state == "missing" and parts.house.state == "missing"
            and unknown[0].rule == "unresolved_fragment" and unknown[0].raw
            and unknown[0].span and _BARE_LOCALITY.fullmatch(unknown[0].raw)
            and parts.region.evidence
            and unknown[0].span[1] <= parts.region.evidence[0].span[0]):
        e = unknown[0]
        # An unrecognized administrative/building marker is not a bare city.
        markers = {"район", "р-н", "обл", "область", "край", "город", "поселок",
                   "деревня", "улица", "проспект", "дом", "корпус", "строение",
                   "литера", "мкр", "тер", "снт", "кв", "офис", "россия"}
        if not (set(normalize_name(e.raw).split()) & markers):
            parts = replace(parts, settlement=Component(
                NamedPlace(None, normalize_name(e.raw)), "known", "supported",
                (replace(e, rule="provider_subtitle_locality_slot"),)),
                unresolved=tuple(x for x in parts.unresolved if x != e))
    return parts


def _federal_default(parts: AddressComponents) -> bool:
    c = parts.settlement
    return (parts.region.value == _FEDERAL_REGION and c.value == _FEDERAL_CITY
            and c.state == "known" and c.confidence == "supported"
            and bool(c.evidence) and all(e.rule == "federal_city" for e in c.evidence))


def _merge_component(a: Component, b: Component, field: str) -> Component:
    if a.state == "missing":
        return b
    if b.state == "missing":
        return a
    ev = a.evidence + b.evidence
    if a.state == b.state == "known":
        if a.value == b.value:
            return replace(a, evidence=ev)
        if (field == "settlement" and isinstance(a.value, NamedPlace)
                and isinstance(b.value, NamedPlace) and a.value.name == b.value.name
                and (a.value.kind is None or b.value.kind is None)):
            return replace(b if a.value.kind is None else a, evidence=ev)
        state = "conflict"
    elif "conflict" in (a.state, b.state):
        state = "conflict"
    else:
        state = "ambiguous"
    alternatives = tuple(dict.fromkeys(
        (*a.alternatives, *((a.value,) if a.value is not None else ()),
         *b.alternatives, *((b.value,) if b.value is not None else ()))
    ))
    return Component(None, state, "uncertain", ev, alternatives)


def _merge_areas(a: tuple[Component[NamedPlace], ...],
                 b: tuple[Component[NamedPlace], ...]) -> tuple[Component[NamedPlace], ...]:
    out = list(a)
    for item in b:
        index = next((i for i, old in enumerate(out)
                      if old.state == item.state == "known" and old.value == item.value), None)
        if index is None:
            # One explicit area of the same role in each field, with different
            # names, is contradictory provider evidence, not an omitted area.
            if item.state == "known" and item.value:
                left = [i for i, old in enumerate(a)
                        if old.state == "known" and old.value and old.value.kind == item.value.kind]
                right = [old for old in b if old.state == "known" and old.value
                         and old.value.kind == item.value.kind]
                if len(left) == len(right) == 1:
                    index = left[0]
            if index is None:
                out.append(item)
                continue
        out[index] = _merge_component(out[index], item, "areas")
    return tuple(out)


def parse_candidate(card: ProviderCard) -> CandidateAddress:
    title = _provider_parts(card.title, "title")
    subtitle = _provider_parts(card.subtitle, "subtitle")
    merged = {key: _merge_component(getattr(title, key), getattr(subtitle, key), key)
              for key in _FIELDS}
    # A parser-derived federal-city default is not an explicit inner locality.
    # An explicit inner city can coexist with the federal region, not override it.
    if _federal_default(title) and not _federal_default(subtitle) and subtitle.settlement.state == "known":
        merged["settlement"] = subtitle.settlement
    if _federal_default(subtitle) and not _federal_default(title) and title.settlement.state == "known":
        merged["settlement"] = title.settlement
    parts = replace(title, **merged, original=card.title + "\n" + card.subtitle,
                    areas=_merge_areas(title.areas, subtitle.areas),
                    parent_localities=title.parent_localities + subtitle.parent_localities,
                    unresolved=title.unresolved + subtitle.unresolved,
                    reason_codes=tuple(dict.fromkeys(title.reason_codes + subtitle.reason_codes)))
    return CandidateAddress(card, title, subtitle, parts)


def _name_relation(a: NamedPlace, b: NamedPlace, field: str) -> Relation:
    # Preserve exact spelling boundaries, numbers and roles; no token subsets.
    if a.kind is not None and b.kind is not None and a.kind != b.kind:
        return "conflict"
    def key(place):
        if field == "street" and place.kind is not None:
            return _street_key(place.name, place.kind)
        return normalize_name(place.name).translate(str.maketrans({"–": "-", "—": "-", "‑": "-", "‐": "-"}))
    if key(a) != key(b):
        return "conflict"
    if a.kind == b.kind and a.kind is not None:
        return "match"
    # The supported Yandex subtitle locality slot is sufficient for a city
    # name with independently matching region, but not a typed village/SNT.
    if field == "settlement" and a.kind == "city" and b.kind is None:
        return "match"
    return "ambiguous"


def _relation(a: Component, b: Component, field: str, *, required=False) -> Relation:
    if "conflict" in (a.state, b.state):
        return "conflict"
    if "ambiguous" in (a.state, b.state):
        return "ambiguous"
    if a.state == "absent" or b.state == "absent":
        if a.state == b.state == "absent":
            return "not_applicable" if not required else "missing_request"
        if a.state == "known" or b.state == "known":
            return "conflict"
        return "missing_candidate" if a.state == "absent" else "missing_request"
    if any(c.state == "known" and c.confidence not in ("explicit", "supported") for c in (a, b)):
        return "ambiguous"
    if a.state != "known" or a.value is None:
        return "missing_request" if required or b.state == "known" else "not_applicable"
    if b.state != "known" or b.value is None:
        return "missing_candidate"
    if isinstance(a.value, NamedPlace) and isinstance(b.value, NamedPlace):
        return _name_relation(a.value, b.value, field)
    # Full house numbers, including a suffix, slash or range, are identities.
    # The provider title slot is a complete visible number, not a prefix hint.
    return "match" if a.value == b.value else "conflict"


def _comparison(field: str, a: Component, b: Component, required=False) -> ComponentComparison:
    return ComponentComparison(field, _relation(a, b, field, required=required), a.evidence, b.evidence)


def _areas(request: tuple[Component[NamedPlace], ...],
           candidate: tuple[Component[NamedPlace], ...]) -> tuple[ComponentComparison, ...]:
    result = []
    for kind in ("microdistrict", "territory", "snt"):
        left = [a for a in request if a.value and a.value.kind == kind]
        right = [a for a in candidate if a.value and a.value.kind == kind]
        if len(left) > 1 or len(right) > 1:
            result.append(ComponentComparison(kind, "ambiguous",
                          tuple(e for c in left for e in c.evidence),
                          tuple(e for c in right for e in c.evidence)))
        elif left or right:
            result.append(_comparison(kind, left[0] if left else Component(),
                                      right[0] if right else Component()))
    if any(c.state != "known" or c.value is None
           or c.value.kind not in ("microdistrict", "territory", "snt")
           for c in (*request, *candidate)):
        relation = "conflict" if any(c.state == "conflict" for c in (*request, *candidate)) else "ambiguous"
        result.append(ComponentComparison("areas", relation,
                      tuple(e for c in request for e in c.evidence),
                      tuple(e for c in candidate for e in c.evidence)))
    return tuple(result)


def _parents(request, candidate) -> ComponentComparison:
    a = tuple(e for c in request for e in c.evidence)
    b = tuple(e for c in candidate for e in c.evidence)
    if any(c.state == "conflict" for c in (*request, *candidate)):
        relation = "conflict"
    elif any(c.state != "known" or c.value is None for c in (*request, *candidate)):
        relation = "ambiguous"
    elif not request and not candidate:
        relation = "not_applicable"
    elif not request:
        relation = "missing_request"
    elif not candidate:
        relation = "missing_candidate"
    elif len(request) != len(candidate):
        relation = "ambiguous"
    else:
        relation = "match" if tuple(c.value for c in request) == tuple(c.value for c in candidate) else "conflict"
    return ComponentComparison("parent_localities", relation, a, b)


def _effective_street(request: AddressComponents, enrichment: Enrichment | None) -> Component:
    if (enrichment is not None and enrichment.original == request and enrichment.status == "corrected"
            and enrichment.typed_context_version == 1 and enrichment.enrichment_version == 1
            and request.street.state == "known" and request.street.value is not None):
        street = enrichment.effective.street
        if (street.state == "known" and street.value is not None and street.confidence == "supported"
                and street.value.kind == request.street.value.kind
                and enrichment.dictionary_version and enrichment.street_object_id is not None
                and replace(enrichment.effective, street=request.street) == request
                and any(e.source == "gar" and e.rule == "gar_unique_typo"
                        and e.ref == f"{enrichment.dictionary_version}:street:{enrichment.street_object_id}"
                        for e in street.evidence)):
            return street
    # Narrow compatibility rule for the established V1 typo, scoped to SPb.
    if (request.region.state == request.settlement.state == request.street.state == "known"
            and request.region.value == _FEDERAL_REGION and request.settlement.value == _FEDERAL_CITY
            and request.street.value == NamedPlace("проспект", "коменданский")):
        return replace(request.street, value=NamedPlace("проспект", "комендантский"),
                       confidence="supported", evidence=request.street.evidence + (
                           Evidence("legacy", "resolver-v8", None, None, "known_komendantsky_typo"),))
    return request.street


def compare_address(request: AddressComponents, candidate: CandidateAddress,
                    enrichment: Enrichment | None = None) -> ValidationResult:
    """Compare address evidence only; never use coordinates, ranking or courier zone."""
    other = candidate.components
    if request.schema_version != SCHEMA_VERSION or other.schema_version != SCHEMA_VERSION:
        return lookup_failure("internal_error")
    effective_street = _effective_street(request, enrichment)
    comparisons = tuple(_comparison(key, effective_street if key == "street" else getattr(request, key),
                                    getattr(other, key), required=key in _CRITICAL)
                        for key in _FIELDS)
    comparisons += (_parents(request.parent_localities, other.parent_localities),)
    comparisons += _areas(request.areas, other.areas)
    reasons = ["v2_" + c.field + "_" + c.relation for c in comparisons
               if c.relation not in ("not_applicable", "match")]
    if effective_street != request.street:
        reasons.append("v2_supported_street_correction")
    if _unresolved(request):
        reasons.append("v2_request_unresolved")
    if _unresolved(other):
        reasons.append("v2_candidate_unresolved")
    if not candidate.card.is_house:
        reasons.append("candidate_not_house")
    if (enrichment is not None and enrichment.original == request
            and enrichment.status in ("ambiguous_context", "context_conflict", "ambiguous_street")):
        reasons.append("v2_dictionary_uncertain")
    ambiguous = (any(c.relation == "ambiguous" for c in comparisons)
                 or "v2_request_unresolved" in reasons or "v2_candidate_unresolved" in reasons
                 or "v2_dictionary_uncertain" in reasons)
    if any(c.relation == "conflict" for c in comparisons):
        status = "rejected"
    elif any(c.relation not in ("match", "not_applicable") for c in comparisons) or ambiguous or not candidate.card.is_house:
        status = "review"
    else:
        status = "verified"
        reasons.append("v2_components_match")
    return ValidationResult(status, tuple(dict.fromkeys(reasons)), comparisons, ambiguous)


def lookup_failure(code: str | None = None) -> ValidationResult:
    """A completed empty lookup differs from a technical error."""
    if code is None or code == "not_found":
        return ValidationResult("not_found", ("not_found",))
    return ValidationResult("technical_error", ("technical_error",
                            code if code in _TECHNICAL_CODES else "internal_error"))
