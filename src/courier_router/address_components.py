"""COD-99: deterministic input parser, deliberately not a geocoding validator.

All evidence is private. No provider calls, dictionary lookup or legacy mutation.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Generic, Literal, TypeVar
import unicodedata

Source = Literal["input", "gar", "provider", "manual", "legacy", "context"]
State = Literal["known", "missing", "ambiguous", "conflict", "absent"]
Confidence = Literal["explicit", "supported", "uncertain", "none"]
T = TypeVar("T")
SCHEMA_VERSION = 1
PARSER_VERSION = 2


@dataclass(frozen=True)
class Evidence:
    source: Source
    ref: str | None
    span: tuple[int, int] | None
    raw: str | None
    rule: str | None


@dataclass(frozen=True)
class Component(Generic[T]):
    value: T | None = None
    state: State = "missing"
    confidence: Confidence = "none"
    evidence: tuple[Evidence, ...] = ()
    alternatives: tuple[T, ...] = ()


@dataclass(frozen=True)
class NamedPlace:
    kind: str | None
    name: str


@dataclass(frozen=True)
class AddressComponents:
    schema_version: int
    original: str
    region: Component[NamedPlace]
    district_admin: Component[NamedPlace]
    settlement: Component[NamedPlace]
    parent_localities: tuple[Component[NamedPlace], ...]
    areas: tuple[Component[NamedPlace], ...]
    street: Component[NamedPlace]
    house: Component[str]
    block: Component[str]
    building: Component[str]
    litera: Component[str]
    flat: Component[str]
    flat_kind: str | None
    entrance: Component[str]
    floor: Component[str]
    delivery_notes: tuple[str, ...]
    courier_zone: str
    unresolved: tuple[Evidence, ...]
    reason_codes: tuple[str, ...]


def normalize_name(value: str) -> str:
    """Comparison only: never rewrite the source or evidence offsets."""
    return " ".join(unicodedata.normalize("NFC", value).lower().replace("ё", "е").split())


def normalize_number(value: str) -> str:
    return unicodedata.normalize("NFC", value).lower().translate(
        str.maketrans({"–": "-", "—": "-", "‑": "-", "‐": "-"})
    )


STREET_TYPES = {
    "ул": "улица", "улица": "улица", "пр": "проспект", "пр-кт": "проспект",
    "пр-т": "проспект", "просп": "проспект", "проспект": "проспект",
    "пер": "переулок", "переулок": "переулок", "пл": "площадь", "площадь": "площадь",
    "ш": "шоссе", "шоссе": "шоссе", "наб": "набережная", "набережная": "набережная",
    "б-р": "бульвар", "бульвар": "бульвар", "лн": "линия", "линия": "линия",
    "пр-д": "проезд", "проезд": "проезд", "аллея": "аллея", "туп": "тупик",
    "тупик": "тупик", "дорога": "дорога",
}
LOCALITIES = {
    "г": "city", "город": "city", "пос": "settlement", "п": "settlement",
    "поселок": "settlement", "посёлок": "settlement", "д": "village",
    "дер": "village", "деревня": "village", "с": "rural_locality",
    "село": "rural_locality", "пгт": "urban_settlement",
}
AREAS = {"мкр": "microdistrict", "микрорайон": "microdistrict",
         "тер": "territory", "территория": "territory", "снт": "snt"}
FLATS = {"кв": "apartment", "квартира": "apartment", "оф": "office",
         "офис": "office", "пом": "premise", "помещение": "premise"}
NUMERIC = {"д": "house", "дом": "house", "к": "block", "корп": "block",
           "корпус": "block", "стр": "building", "строение": "building",
           "лит": "litera", "литера": "litera", "подъезд": "entrance",
           "этаж": "floor", **dict.fromkeys(FLATS, "flat")}


def _alternation(values) -> str:
    return "|".join(re.escape(v) for v in sorted(values, key=lambda x: (-len(x), x)))


# ASCII digits only; do not silently coerce OCR or Unicode confusables.
_NUMBER = r"[0-9]+(?:[/\-–—‑‐][0-9]+)?(?:[а-яёa-z](?=\s|$|(?:к|корп|корпус|стр|строение)\.?\s*[0-9]))?"
_VALUE = re.compile(_NUMBER, re.I)
_LITERA = re.compile(r"[а-яёa-z0-9]+", re.I)
_NUM_MARK = re.compile(r"(" + _alternation(NUMERIC) + r")\.?\s*(?=[0-9])", re.I)
_LIT_MARK = re.compile(r"(литера|лит)\.?\s+(?=[а-яёa-z])", re.I)
_NUM_START = re.compile(r"(?<!\w)(?:(?:" + _alternation(NUMERIC) +
                        r")\.?\s*(?=[0-9])|(?:литера|лит)\.?\s+(?=[а-яёa-z]))", re.I)
_STREET = re.compile(r"(?<!\w)(" + _alternation(STREET_TYPES) + r")\.?(?=\s|$)", re.I)
_PLACE = re.compile(r"(" + _alternation({**LOCALITIES, **AREAS}) + r")\.?\s+(.+)", re.I)
_REGION = re.compile(r"(.+?)\s+(обл(?:асть)?|край|республика|автономный округ|автономная область)\.?", re.I)
_DISTRICT = re.compile(r"(.+?)\s+(?:р-н|район)\.?", re.I)
_FEDERAL = re.compile(r"(?:спб|санкт\s*[-–—]\s*петербург)", re.I)
_INLINE_PLACE = re.compile(
    r"(?<!\w)(?:г|пос|дер|пгт|мкр|тер|снт)\.?\s+(?=[а-яёa-z0-9])", re.I
)
_NOTES = re.compile(r"(?<!\w)(?:комментарий|примечание)\s*:", re.I)
_MISPLACED = re.compile(r"(?<!\w)кв\.?\s+(?=(?:д|дом)\.?\s*[0-9])", re.I)
# Names with unrecognized punctuation or standalone trailing numbers are
# deliberately not treated as safe geography.
_NAME = re.compile(r"[\w\u0300-\u036f]+(?:[\s.\-–—‑‐]+[\w\u0300-\u036f]+)*", re.UNICODE)


def _safe_name(value: str) -> bool:
    return (bool(_NAME.fullmatch(value)) and "_" not in value
            and any(c.isalpha() for c in value)
            and not re.search(r"(?:^|\s)[0-9]+$", value)
            and not re.search(r"[0-9]{5,}", value)
            and not re.search(r"(?<!\w)(?:кв|квартира|офис|подъезд|этаж|телефон|домофон|комментарий|примечание)(?!\w)",
                              value, re.I))


def _mixed_admin_name(value: str) -> bool:
    """A second explicit geographic role makes an admin-name boundary unsafe."""
    return bool(
        _STREET.search(value)
        or _PLACE.fullmatch(value)
        or _INLINE_PLACE.search(value)
        or re.search(r"(?<!\w)(?:спб|санкт\s*[-–—]\s*петербург)(?!\w)", value, re.I)
        or re.search(
            r"(?<!\w)(?:обл(?:асть)?|край|республика|автономный округ|"
            r"автономная область|р-н|район)(?!\w)", value, re.I
        )
    )


def _known(value, evidence, confidence: Confidence = "explicit") -> Component:
    return Component(value, "known", confidence, (evidence,))


def _merge(old: Component, value, evidence, confidence: Confidence = "explicit") -> Component:
    if old.state == "missing":
        return _known(value, evidence, confidence)
    ev = old.evidence + (evidence,)
    if old.state == "known" and old.value == value:
        return Component(value, "known", old.confidence, ev)
    values = old.alternatives if old.state != "known" else (old.value,)
    if value not in values:
        values += (value,)
    # An already ambiguous component is not a proven explicit contradiction.
    state = "ambiguous" if old.state == "ambiguous" else "conflict"
    return Component(None, state, "uncertain", ev, values)


def parse_address(original: str, courier_zone: str = "") -> AddressComponents:
    fields = {key: Component() for key in (
        "region", "district_admin", "settlement", "street", "house", "block",
        "building", "litera", "flat", "entrance", "floor")}
    areas: list[Component[NamedPlace]] = []
    unresolved: list[Evidence] = []
    reasons: list[str] = []
    notes: list[str] = []
    flat_kinds: set[str] = set()
    federal: list[Evidence] = []

    def ev(start: int, end: int, rule: str) -> Evidence:
        return Evidence("input", None, (start, end), original[start:end], rule)

    def put(key, value, start, end, rule, confidence="explicit"):
        fields[key] = _merge(fields[key], value, ev(start, end, rule), confidence)

    def unknown(start, end, rule="unresolved_fragment"):
        if original[start:end].strip():
            unresolved.append(ev(start, end, rule))

    def named(key, kind, name, start, end, rule):
        # The established V.O. alias is a name only for a numbered street line.
        # Keep the source abbreviation and offsets; the comparison key handles it.
        line_alias = (key == "street" and kind == "линия" and bool(re.fullmatch(
            r"[0-9]+-[аяй]\s+(?:в\.\s*о\.?|во)", name, re.I)))
        if not _safe_name(name) and not line_alias:
            unknown(start, end)
            return
        value = NamedPlace(kind, normalize_name(name))
        previous = fields[key]
        put(key, value, start, end, rule)
        if (key == "settlement" and previous.state == "known"
                and previous.value.kind != kind):
            # Two differently typed places may be nested or conflicting.
            # Without an explicit relation do not invent a hierarchy.
            merged = fields[key]
            fields[key] = Component(None, "ambiguous", "uncertain",
                                    merged.evidence, merged.alternatives)

    def geographic(start: int, end: int) -> None:
        raw = original[start:end]
        if _FEDERAL.fullmatch(raw) or re.fullmatch(r"(?:г|город)\.?\s+(?:спб|санкт\s*[-–—]\s*петербург)", raw, re.I):
            put("region", NamedPlace("federal_city", "санкт-петербург"),
                start, end, "federal_city")
            federal.append(ev(start, end, "federal_city"))
            return
        if normalize_name(raw) == "ло":
            put("region", NamedPlace("oblast", "ленинградская область"),
                start, end, "region_alias")
            return
        prefix_republic = re.fullmatch(r"республика\s+(.+)", raw, re.I)
        if prefix_republic:
            name = prefix_republic[1]
            if _safe_name(name) and not _mixed_admin_name(name):
                put("region", NamedPlace("republic", "республика " + normalize_name(name)),
                    start, end, "region_prefix")
            else:
                unknown(start, end, "unresolved_geography_boundary")
            return
        match = _REGION.fullmatch(raw)
        if match:
            name, marker = match.groups()
            kind = {"обл": "oblast", "область": "oblast", "край": "krai",
                    "республика": "republic", "автономный округ": "autonomous_okrug",
                    "автономная область": "autonomous_oblast"}[normalize_name(marker)]
            if _mixed_admin_name(name):
                unknown(start, end, "unresolved_geography_boundary")
                return
            if _safe_name(name):
                suffix = "область" if kind == "oblast" else normalize_name(marker)
                put("region", NamedPlace(kind, normalize_name(name) + " " + suffix),
                    start, end, "region_suffix")
            else:
                unknown(start, end)
            return
        match = _DISTRICT.fullmatch(raw)
        if match:
            if _mixed_admin_name(match[1]):
                unknown(start, end, "unresolved_geography_boundary")
            else:
                named("district_admin", "admin_district", match[1], start, end, "admin_district")
            return
        match = _PLACE.fullmatch(raw)
        if match and _STREET.search(match[2]):
            street_markers = list(_STREET.finditer(raw, match.start(2)))
            if len(street_markers) == 1:
                street_marker = street_markers[0]
                boundary = street_marker.start()
                # Both explicit roles must have a nonempty name.
                if (_safe_name(raw[match.start(2):boundary].strip())
                        and _safe_name(raw[street_marker.end():].strip())):
                    geographic(start, start + len(raw[:boundary].rstrip()))
                    geographic(start + boundary, end)
                    return
            unknown(start, end, "unresolved_geography_boundary")
            return
        if match:
            marker, name = match.groups()
            marker = marker.lower()
            if marker in AREAS:
                if _safe_name(name):
                    value = NamedPlace(AREAS[marker], normalize_name(name))
                    evidence = ev(start, end, "area_marker")
                    if areas and areas[-1].value == value:
                        areas[-1] = _merge(areas[-1], value, evidence)
                    else:
                        areas.append(_known(value, evidence))
                else:
                    unknown(start, end)
            else:
                named("settlement", LOCALITIES[marker], name, start, end, "locality_marker")
            return
        markers = list(_STREET.finditer(raw))
        if len(markers) == 1:
            marker = markers[0]
            before, after = raw[:marker.start()].strip(), raw[marker.end():].strip()
            kind = STREET_TYPES[marker[1].lower()]
            if before and after:
                if kind == "линия" and re.fullmatch(r"[0-9]+-[аяй]", before, re.I):
                    name = before + " " + after
                else:
                    # Do not guess whether the unmarked prefix is a locality.
                    if _FEDERAL.fullmatch(before) or normalize_name(before) == "ло":
                        geographic(start, start + len(raw[:marker.start()].rstrip()))
                    else:
                        unknown(start, start + marker.start(), "unmarked_prefix")
                    name = after
                    start += marker.start()
            else:
                name = before or after
            # A bare number after an explicit street is accepted only when the
            # remaining name has no other digits and the house is not specified.
            tail = re.fullmatch(r"(.+?)\s+(" + _NUMBER + r")", name, re.I)
            if (tail and _safe_name(tail[1]) and not re.search(r"[0-9]", tail[1]) and
                    fields["house"].state == "missing" and
                    not any(c.isdigit() for c in raw[:marker.start()] if after)):
                tail_pos = original.rfind(tail[2], start, end)
                if tail_pos >= start and original[tail_pos:end].strip() == tail[2]:
                    put("house", normalize_number(tail[2]), tail_pos, end, "bare_house", "supported")
                    end = tail_pos
                    name = tail[1]
            named("street", kind, name, start, end, "street_marker")
            return
        street = fields["street"]
        if (not markers and _VALUE.fullmatch(raw) and street.state == "known"
                and fields["house"].state == "missing" and not unresolved
                and street.evidence[-1].span is not None
                and re.fullmatch(r"[\s,;]+", original[street.evidence[-1].span[1]:start])):
            put("house", normalize_number(raw), start, end, "bare_house", "supported")
            return
        if not markers and re.search(r"[0-9]", raw) and fields["house"].state == "missing":
            evidence = ev(start, end, "ambiguous_numeric_fragment")
            fields["house"] = Component(None, "ambiguous", "uncertain", (evidence,))
        unknown(start, end)

    def numeric(start: int, end: int) -> None:
        pos = start
        while pos < end:
            while pos < end and original[pos].isspace():
                pos += 1
            if pos == end:
                break
            misplaced = _MISPLACED.match(original, pos, end)
            if misplaced:
                unresolved.append(ev(pos, misplaced.end(), "misplaced_flat_marker"))
                reasons.append("misplaced_flat_marker")
                pos = misplaced.end()
                continue
            match = _NUM_MARK.match(original, pos, end) or _LIT_MARK.match(original, pos, end)
            if not match:
                unknown(pos, end)
                break
            marker = match[1].lower()
            key = NUMERIC[marker]
            value_match = (_LITERA if key == "litera" else _VALUE).match(original, match.end(), end)
            if not value_match:
                unknown(pos, end)
                break
            finish = value_match.end()
            if finish < end and not original[finish].isspace() and not (
                _NUM_MARK.match(original, finish, end) or _LIT_MARK.match(original, finish, end)
            ):
                unknown(pos, end)
                break
            put(key, normalize_number(value_match[0]), pos, finish, "explicit_" + key)
            if key == "flat":
                flat_kinds.add(FLATS[marker])
            pos = finish

    # A note may contain commas and address-like numbers; everything after the
    # explicit note marker is delivery-only.
    note = _NOTES.search(original)
    stop = note.start() if note else len(original)
    if note:
        notes.append(original[note.start():])
    def clause(start, end):
        while start < end and original[start].isspace():
            start += 1
        while end > start and original[end - 1].isspace():
            end -= 1
        if start == end:
            return
        misplaced = _MISPLACED.search(original, start, end)
        marker = _NUM_START.search(original, start, end)
        if misplaced and (not marker or misplaced.start() < marker.start()):
            marker = misplaced
        if marker:
            prefix_end = marker.start()
            while prefix_end > start and original[prefix_end - 1].isspace():
                prefix_end -= 1
            if prefix_end > start:
                geographic(start, prefix_end)
            numeric(marker.start(), end)
        else:
            geographic(start, end)

    for segment in re.finditer(r"[^,;]+", original[:stop]):
        start, end = segment.span()
        # Explicit inline abbreviated place markers after an already marked
        # street/number can delimit another clause. Unknown prefixes stay raw.
        for marker in _INLINE_PLACE.finditer(original, start, end):
            prefix = original[start:marker.start()].strip()
            if prefix and (_STREET.search(prefix) or _NUM_START.search(prefix)
                           or _PLACE.fullmatch(prefix) or _FEDERAL.fullmatch(prefix)):
                clause(start, marker.start())
                start = marker.start()
        clause(start, end)

    if (federal and fields["region"].state == "known"
            and fields["settlement"].state == "missing"
            and all(e.rule == "misplaced_flat_marker" for e in unresolved)):
        fields["settlement"] = Component(NamedPlace("city", "санкт-петербург"),
                                         "known", "supported", tuple(federal))
    if len(flat_kinds) > 1:
        flat = fields["flat"]
        fields["flat"] = Component(None, "ambiguous", "uncertain", flat.evidence,
                                   flat.alternatives or ((flat.value,) if flat.value else ()))
        unresolved.extend(flat.evidence)
    for key, component in fields.items():
        if component.state in ("ambiguous", "conflict"):
            reasons.append(key + "_" + component.state)
    return AddressComponents(
        schema_version=SCHEMA_VERSION, original=original,
        parent_localities=(), areas=tuple(areas),
        flat_kind=next(iter(flat_kinds)) if len(flat_kinds) == 1 else None,
        delivery_notes=tuple(notes), courier_zone=courier_zone,
        unresolved=tuple(unresolved), reason_codes=tuple(dict.fromkeys(reasons)), **fields,
    )


_LOCALITY_RENDER = {"city": "г", "village": "дер", "settlement": "пос",
                    "rural_locality": "село", "urban_settlement": "пгт"}
_AREA_RENDER = {"microdistrict": "мкр", "territory": "тер", "snt": "СНТ"}


def render_query(parts: AddressComponents) -> str:
    """Render recognized geography only, NOT authorization to send or route."""
    out: list[str] = []

    def place(component, markers=None, suffix=None):
        value = component.value
        if component.state != "known" or value is None:
            return
        marker = markers.get(value.kind) if markers else suffix
        if marker:
            out.append(f"{value.name} {marker}" if suffix else f"{marker} {value.name}")
        elif markers is None:
            out.append(value.name)

    place(parts.region)
    for locality in parts.parent_localities:
        place(locality, _LOCALITY_RENDER)
    place(parts.district_admin, suffix="р-н")
    if not (parts.region.value == NamedPlace("federal_city", "санкт-петербург")
            and parts.settlement.value == NamedPlace("city", "санкт-петербург")):
        place(parts.settlement, _LOCALITY_RENDER)
    for area in parts.areas:
        place(area, _AREA_RENDER)
    street = parts.street.value
    if parts.street.state == "known" and street and street.kind:
        out.append(f"{street.kind} {street.name}")
    for key, marker in (("house", "д"), ("block", "к"), ("building", "стр"), ("litera", "литера")):
        component = getattr(parts, key)
        if component.state == "known":
            out.append(f"{marker} {component.value}")
    return ", ".join(out)


def parse_stop(stop) -> AddressComponents:
    """Read-only bridge for existing Stop.address_raw / Stop.district."""
    return parse_address(stop.address_raw, stop.district)
