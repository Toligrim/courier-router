"""COD-102: bounded V2 candidate search, separate from legacy and route policy.

Search backend is injectable; raw queries/cards/evidence stay private.
No cache, coordinate permission, provider retry or legacy activation here.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from math import isfinite
from time import monotonic
from typing import Literal, Protocol

from .address_components import (
    AddressComponents, Evidence, PARSER_VERSION, SCHEMA_VERSION, parse_address, render_query,
)
from .address_validation import (
    ProviderCard, ValidationResult, STRUCTURED_RESOLVER_VERSION,
    _effective_street, _unresolved, compare_address, lookup_failure, parse_candidate,
)
from .errors import GeocodingError
from .gar_enrichment import Enrichment

SEARCH_VERSION = 1
MAX_SNIPPETS = 12
MAX_PRIMARY_OPENS = 4
MAX_FALLBACK_OPENS = 2
MAX_SEARCHES = 2
MAX_OPENS = MAX_PRIMARY_OPENS + MAX_FALLBACK_OPENS
MAX_SELECTION_SECONDS = 60
_CRITICAL = ("region", "settlement", "street", "house")
_OPTIONAL = ("district_admin", "block", "building", "litera")
_GEOGRAPHIC = _CRITICAL + _OPTIONAL
_REMOVABLE = frozenset({"microdistrict", "territory"})
QueryKind = Literal["primary", "fallback"]
SelectionStatus = Literal["verified", "review", "rejected", "not_found", "technical_error"]


@dataclass(frozen=True)
class SearchQuery:
    text: str
    kind: QueryKind
    excluded_context: tuple[Evidence, ...]
    parser_version: int = PARSER_VERSION
    resolver_version: int = STRUCTURED_RESOLVER_VERSION
    search_version: int = SEARCH_VERSION
    dictionary_version: str | None = None


@dataclass(frozen=True)
class Snippet:
    title: str
    subtitle: str
    token: str | None = None
    house_hint: bool = False


@dataclass(frozen=True)
class SearchBatch:
    snippets: tuple[Snippet, ...] = ()
    direct: ProviderCard | None = None
    # True only for the inspected result list, not proof of global coverage.
    complete: bool = True


class SearchBackend(Protocol):
    def search(self, query: SearchQuery) -> SearchBatch: ...
    def open_candidate(self, snippet: Snippet) -> ProviderCard: ...


@dataclass(frozen=True)
class Candidate:
    card: ProviderCard
    verdict: ValidationResult
    query_kind: QueryKind
    snippet_index: int | None


@dataclass(frozen=True)
class Trace:
    """Safe bounded trace: no address, coordinates, token or provider text."""
    query_kind: QueryKind
    phase: Literal["search", "rank", "open"]
    status: str
    elapsed_ms: int = 0
    snippet_index: int | None = None
    rank: int | None = None
    reason_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class SelectionResult:
    status: SelectionStatus
    reason_codes: tuple[str, ...]
    candidates: tuple[Candidate, ...] = ()
    selected: Candidate | None = None
    trace: tuple[Trace, ...] = ()
    search_count: int = 0
    open_count: int = 0
    incomplete: bool = False
    elapsed_ms: int = 0
    search_version: int = SEARCH_VERSION


def _known(component) -> bool:
    return (component.state == "known" and component.value is not None
            and component.confidence in ("explicit", "supported"))


def _safe_components(parts: AddressComponents) -> bool:
    if (parts.schema_version != SCHEMA_VERSION or _unresolved(parts)
            or not all(_known(getattr(parts, k)) for k in _CRITICAL)):
        return False
    for key in _OPTIONAL:
        c = getattr(parts, key)
        if c.state not in ("missing", "absent") and not _known(c):
            return False
    if not all(_known(c) for c in (*parts.areas, *parts.parent_localities)):
        return False
    kinds = [c.value.kind for c in parts.areas]
    return len(kinds) == len(set(kinds))


def _projection(parts: AddressComponents) -> tuple:
    return (
        tuple(getattr(parts, k).value for k in _GEOGRAPHIC),
        tuple(c.value for c in parts.parent_localities),
        tuple(c.value for c in parts.areas),
    )


def build_queries(parts: AddressComponents, enrichment: Enrichment | None = None) -> tuple[SearchQuery, ...]:
    """Only complete, round-trippable geography; never serialize unresolved or delivery details.

    Remove at most one *additional* microdistrict or territory. A region,
    settlement, street and full house are required independently of that area;
    all other components, including SNT, remain. Compare every opened card with
    the original request, not the fallback string.
    """
    if not _safe_components(parts):
        return ()
    effective = replace(parts, street=_effective_street(parts, enrichment))
    version = (enrichment.dictionary_version if enrichment is not None
               and enrichment.original == parts else None)

    def build(value, kind, removed=()):
        query = render_query(value)
        parsed = parse_address(query)
        if (not query or len(query) > 1024 or not _safe_components(parsed)
                or _projection(parsed) != _projection(value)):
            return None
        return SearchQuery(query, kind, removed, dictionary_version=version)

    primary = build(effective, "primary")
    if primary is None:
        return ()
    # Deterministic: remove one microdistrict first, otherwise one territory.
    # No cumulative removal, no fallback for missing critical context or SNT.
    for kind in ("microdistrict", "territory"):
        area = next((a for a in effective.areas if a.value.kind == kind), None)
        if area is not None and kind in _REMOVABLE:
            fallback = build(replace(effective, areas=tuple(a for a in effective.areas if a != area)),
                             "fallback", area.evidence)
            if fallback is not None and fallback.text != primary.text:
                return primary, fallback
            break
    return (primary,)


def _verdict(request: AddressComponents, card: ProviderCard, enrichment: Enrichment | None):
    if (not isinstance(card, ProviderCard) or not isinstance(card.title, str)
            or not isinstance(card.subtitle, str) or type(card.is_house) is not bool
            or not card.title.strip()
            or card.object_kind not in ("house", "organization", "street", "unknown")
            or (card.is_house and card.object_kind in ("organization", "street"))
            or (not card.is_house and card.object_kind == "house")):
        raise GeocodingError("extraction", "invalid opened card")
    return compare_address(request, parse_candidate(card), enrichment)


def _rank(request, snippets, enrichment):
    ranked = []
    for index, snippet in enumerate(snippets):
        # Snippets are ranking hints ONLY. Empty/incomplete hints still get a
        # place in the budget; they cannot establish a confirmed building.
        verdict = compare_address(request, parse_candidate(ProviderCard(
            snippet.title, snippet.subtitle, snippet.house_hint)), enrichment)
        conflicts = sum(c.relation == "conflict" for c in verdict.components)
        core = sum(c.relation == "match" and c.field in _CRITICAL for c in verdict.components)
        matches = sum(c.relation == "match" for c in verdict.components)
        score = (conflicts, -core, -matches, not snippet.house_hint, index)
        ranked.append((score, index, snippet, verdict))
    return sorted(ranked, key=lambda row: row[0])


def _identity(card: ProviderCard) -> tuple | None:
    # Do not merge candidates on address text or URL alone. Distinct card
    # identities/coordinates must remain alternatives even for identical text.
    if (not isinstance(card.provider_ref, str) or not card.provider_ref
            or type(card.lat) not in (int, float) or type(card.lon) not in (int, float)
            or not isfinite(card.lat) or not isfinite(card.lon)):
        return None
    return (card.provider_ref, card.title, card.subtitle, card.is_house, card.lat, card.lon, card.object_kind)


def select_candidate(request: AddressComponents, backend: SearchBackend,
                     enrichment: Enrichment | None = None) -> SelectionResult:
    """Bounded primary + optional fallback search. No selected candidate on review.

    Any incomplete scan, error, or distinct plausible house prevents verified.
    Explicit organization/street cards do not compete as buildings; unknown
    object kind remains a possible alternative. Actual coordinate
    safety, route admission and user confirmations remain COD-103.
    """
    start = monotonic()
    candidates: list[Candidate] = []
    trace: list[Trace] = []
    seen = set()
    searches = opens = 0
    incomplete = False

    def elapsed(s):
        return max(0, round((monotonic() - s) * 1000))

    def check_deadline():
        # Cooperative wall budget: never start another provider call or
        # confirm a late result. The backend owns individual operation timeouts.
        if monotonic() - start >= MAX_SELECTION_SECONDS:
            raise GeocodingError("timeout", "selection wall budget exhausted")

    def result(status, reasons, selected=None):
        return SelectionResult(status, tuple(dict.fromkeys(reasons)), tuple(candidates),
                               selected, tuple(trace), searches, opens, incomplete, elapsed(start))

    def remember(card, kind, index):
        verdict = _verdict(request, card, enrichment)
        candidate = Candidate(card, verdict, kind, index)
        identity = _identity(card)
        if identity is None or identity not in seen:
            candidates.append(candidate)
            if identity is not None:
                seen.add(identity)
        return verdict

    def error(exc, kind, phase, started, index=None, rank=None):
        nonlocal incomplete
        incomplete = True
        code = exc.code if isinstance(exc, GeocodingError) else (
            "timeout" if isinstance(exc, TimeoutError) or type(exc).__name__ == "TimeoutError"
            else "unavailable")
        # A failed open or an exception is not an authoritative empty search.
        verdict = lookup_failure(code if code != "not_found" else "extraction")
        trace.append(Trace(kind, phase, "technical_error", elapsed(started), index, rank,
                           verdict.reason_codes))
        return result("technical_error", verdict.reason_codes + ("v2_search_incomplete",))

    queries = build_queries(request, enrichment)
    if not queries:
        if any(c.state == "conflict" for c in (
                *(getattr(request, k) for k in _GEOGRAPHIC), *request.areas,
                *request.parent_localities)):
            return result("rejected", ("v2_search_request_conflict",))
        return result("review", ("v2_search_unsafe_query",))

    for query in queries:
        # Never expand a successful or incomplete primary. Fallback only after
        # complete primary inspection, with no verified card.
        if query.kind == "fallback" and (incomplete or any(
                c.verdict.status == "verified" for c in candidates)):
            break
        started = monotonic()
        try:
            check_deadline()
            searches += 1
            batch = backend.search(query)
            check_deadline()
            if not isinstance(batch, SearchBatch) or type(batch.complete) is not bool:
                raise GeocodingError("extraction", "invalid search result")
            if batch.direct is not None and batch.snippets:
                raise GeocodingError("extraction", "mixed direct and list result")
            if batch.direct is not None:
                verdict = remember(batch.direct, query.kind, None)
                check_deadline()
                trace.append(Trace(query.kind, "search", verdict.status, elapsed(started),
                                   reason_codes=verdict.reason_codes))
                incomplete |= not batch.complete
                continue
            if not isinstance(batch.snippets, tuple):
                raise GeocodingError("extraction", "invalid snippets")
            snippets = batch.snippets[:MAX_SNIPPETS]
            if any(not isinstance(s, Snippet) or not isinstance(s.title, str)
                   or not isinstance(s.subtitle, str) or type(s.house_hint) is not bool
                   for s in snippets):
                raise GeocodingError("extraction", "invalid snippet")
            budget = MAX_PRIMARY_OPENS if query.kind == "primary" else MAX_FALLBACK_OPENS
            incomplete |= not batch.complete or len(batch.snippets) > len(snippets) or len(snippets) > budget
            ranked = _rank(request, snippets, enrichment)
            check_deadline()
            trace.append(Trace(query.kind, "search", "review" if snippets or incomplete else "not_found",
                               elapsed(started)))
            for rank, (_, index, snippet, verdict) in enumerate(ranked, 1):
                trace.append(Trace(query.kind, "rank", verdict.status, snippet_index=index,
                                   rank=rank, reason_codes=verdict.reason_codes))
        except Exception as exc:
            return error(exc, query.kind, "search", started)

        for rank, (_, index, snippet, _) in enumerate(ranked[:budget], 1):
            started = monotonic()
            try:
                check_deadline()
                opens += 1
                card = backend.open_candidate(snippet)
                check_deadline()
                verdict = remember(card, query.kind, index)
                check_deadline()
                trace.append(Trace(query.kind, "open", verdict.status, elapsed(started),
                                   index, rank, verdict.reason_codes))
            except Exception as exc:
                return error(exc, query.kind, "open", started, index, rank)

    verified = [c for c in candidates if c.verdict.status == "verified"]
    plausible = [c for c in candidates if c.verdict.status == "review"
                 and c.card.object_kind not in ("organization", "street")]
    if incomplete:
        return result("review", ("v2_search_incomplete",))
    if len(verified) > 1 or (verified and plausible):
        return result("review", ("v2_search_ambiguous",))
    if len(verified) == 1:
        return result("verified", ("v2_search_selected",), verified[0])
    if any(c.verdict.status == "review" for c in candidates):
        return result("review", ("v2_search_no_verified",))
    if candidates:
        return result("rejected", ("v2_search_all_rejected",))
    return result("not_found", ("not_found",))
