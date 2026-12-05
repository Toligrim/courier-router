"""COD-103: route admission, independent of textual address verification.

Only server-held decisions and explicit actions are inputs to this module.
Do not deserialize Confirmation from untrusted client data. Persistence, UI
and replay protection across route drafts belong to COD-106/108/109.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Literal

from .address_components import AddressComponents, NamedPlace
from .address_validation import compare_address, parse_candidate
from .candidate_search import Candidate, SelectionResult, SEARCH_VERSION
from .gar_enrichment import Enrichment

POLICY_VERSION = 1
HOUSE_PRECISIONS = frozenset({"exact", "nearest_house", "house", "number", "verified"})
_CORE = frozenset({"region", "settlement", "street", "house"})
_EXTRA = frozenset({"district_admin", "microdistrict", "territory"})
_REGIONS = frozenset({NamedPlace("federal_city", "санкт-петербург"),
                      NamedPlace("oblast", "ленинградская область")})
_CONFLICTS = frozenset({"city_mismatch", "region_mismatch", "locality_mismatch",
                        "street_mismatch", "street_conflict", "house_mismatch",
                        "block_mismatch", "structure_mismatch", "litera_mismatch"})


def _number(value):
    return type(value) is int or type(value) is float and isfinite(value)


@dataclass(frozen=True)
class RoutePolicy:
    min_lat: float = 58.2
    max_lat: float = 61.7
    min_lon: float = 26.5
    max_lon: float = 36.5

    def __post_init__(self):
        if (not all(_number(v) for v in (self.min_lat, self.max_lat, self.min_lon, self.max_lon))
                or not -90 <= self.min_lat < self.max_lat <= 90
                or not -180 <= self.min_lon < self.max_lon <= 180):
            raise ValueError("Invalid route region bounds")

    @classmethod
    def from_config(cls, config):
        return cls(**{name: getattr(config, "region_" + name, default)
                      for name, default in (("min_lat", 58.2), ("max_lat", 61.7),
                                            ("min_lon", 26.5), ("max_lon", 36.5))})

    def coordinate_reason(self, lat, lon):
        if (not _number(lat) or not _number(lon)
                or not -90 <= lat <= 90 or not -180 <= lon <= 180):
            return "invalid_coordinates"
        if not (self.min_lat <= lat <= self.max_lat and self.min_lon <= lon <= self.max_lon):
            return "outside_expected_area"
        return None


@dataclass(frozen=True)
class RouteDecision:
    status: Literal["accepted", "review", "rejected"]
    reason_codes: tuple[str, ...]
    mode: Literal["automatic", "details_confirmed", "candidate_selected", "manual"] | None = None
    candidate_index: int | None = None
    policy_version: int = POLICY_VERSION

    @property
    def allowed(self):
        return self.status == "accepted"


def manual_decision(policy: RoutePolicy, lat, lon) -> RouteDecision:
    """Explicit manual point (also used for config/alias), not a verified address."""
    reason = policy.coordinate_reason(lat, lon)
    return (RouteDecision("rejected", (reason,)) if reason else
            RouteDecision("accepted", ("policy_manual_point",), "manual"))


def legacy_decision(policy: RoutePolicy, geo, *, explicit_manual=False,
                    requires_review=False) -> RouteDecision:
    """Compatibility gate: does not invoke or activate the structured resolver."""
    reason = policy.coordinate_reason(getattr(geo, "lat", None), getattr(geo, "lon", None))
    if reason:
        return RouteDecision("rejected", (reason,))
    raw = getattr(geo, "raw", None)
    meta = raw.get("_resolver") if isinstance(raw, dict) else None
    meta = meta if isinstance(meta, dict) else {}
    status = meta.get("status")
    codes = meta.get("reasons", ())
    if (status in ("strong_mismatch", "rejected")
            or isinstance(codes, (list, tuple)) and any(
                isinstance(code, str) and (code in _CONFLICTS or code.startswith("v2_") and code.endswith("_conflict"))
                for code in codes)):
        return RouteDecision("rejected", ("strong_mismatch",))
    if status in ("not_found", "technical_error"):
        return RouteDecision("rejected", ("policy_unavailable_result",))
    if explicit_manual and not requires_review:
        return manual_decision(policy, geo.lat, geo.lon)
    confidence = getattr(geo, "confidence", None)
    if not _number(confidence) or not 0 <= confidence <= 1:
        return RouteDecision("rejected", ("policy_invalid_confidence",))
    if (requires_review or status not in (None, "verified", "resolved")
            or isinstance(raw, dict) and "_resolver" in raw and status is None
            or confidence < 0.90
            or getattr(geo, "precision", None) not in HOUSE_PRECISIONS
            or isinstance(codes, (list, tuple)) and any(
                isinstance(code, str) and code in {"house_missing", "block_missing", "structure_missing",
                                                    "litera_missing", "candidate_not_house", "house_letter_diff"}
                for code in codes)):
        return RouteDecision("review", ("policy_review_required",))
    return RouteDecision("accepted", ("policy_auto_accepted",), "automatic")


@dataclass(frozen=True)
class DecisionContext:
    """Private immutable snapshot; includes row, original request, GAR and search evidence."""
    source_row: int
    request: AddressComponents
    selection: SelectionResult
    policy: RoutePolicy = RoutePolicy()
    enrichment: Enrichment | None = None
    policy_version: int = POLICY_VERSION


@dataclass(frozen=True)
class Confirmation:
    action: Literal["confirm_details", "select_candidate"]
    context: DecisionContext
    candidate_index: int


def _candidate_decision(context: DecisionContext, candidate: Candidate, index: int,
                        action: str) -> RouteDecision:
    card = candidate.card
    reason = context.policy.coordinate_reason(card.lat, card.lon)
    if reason:
        return RouteDecision("rejected", (reason,))
    # Recompare the opened card against the original request, not the fallback
    # query or a new client-supplied address. Stale/mixed evidence fails closed.
    verdict = compare_address(context.request, parse_candidate(card), context.enrichment)
    if verdict != candidate.verdict:
        return RouteDecision("rejected", ("policy_stale_confirmation",))
    if (verdict.status == "rejected" or any(c.relation == "conflict" for c in verdict.components)):
        return RouteDecision("rejected", ("strong_mismatch",))
    if context.request.region.state == "known" and context.request.region.value not in _REGIONS:
        return RouteDecision("rejected", ("outside_expected_area",))
    if (context.request.region.value not in _REGIONS or card.is_house is not True
            or card.object_kind in ("street", "organization")):
        return RouteDecision("review", ("policy_review_required",))
    core = {c.field for c in verdict.components if c.relation == "match"}
    if not _CORE <= core or verdict.ambiguous:
        return RouteDecision("review", ("policy_review_required",))
    if verdict.status == "verified" and action in ("automatic", "select_candidate"):
        mode = "automatic" if action == "automatic" else "candidate_selected"
        reason = "policy_auto_accepted" if action == "automatic" else "policy_candidate_selected"
        return RouteDecision("accepted", (reason,), mode, index)
    differences = [c for c in verdict.components if c.relation not in ("match", "not_applicable")]
    if (action == "confirm_details" and verdict.status == "review" and differences
            and all(c.field in _EXTRA and c.relation == "missing_candidate" for c in differences)):
        return RouteDecision("accepted", ("policy_details_confirmed",), "details_confirmed", index)
    return RouteDecision("review", ("policy_review_required",))


def decide_route(context: DecisionContext, confirmation: Confirmation | None = None) -> RouteDecision:
    selection = context.selection
    if context.policy_version != POLICY_VERSION or selection.search_version != SEARCH_VERSION:
        return RouteDecision("rejected", ("policy_stale_confirmation",))
    if selection.status in ("rejected", "not_found", "technical_error"):
        reason = "strong_mismatch" if selection.status == "rejected" else "policy_unavailable_result"
        return RouteDecision("rejected", (reason,))
    if selection.incomplete:
        return RouteDecision("review", ("policy_search_incomplete",))
    if confirmation is not None:
        i = confirmation.candidate_index
        if (confirmation.context != context or type(i) is not int
                or not 0 <= i < len(selection.candidates)
                or selection.status != "review" or confirmation.action not in ("confirm_details", "select_candidate")):
            return RouteDecision("rejected", ("policy_stale_confirmation",))
        if confirmation.action == "confirm_details":
            plausible = [c for c in selection.candidates if c.verdict.status in ("verified", "review")
                         and c.card.object_kind not in ("street", "organization")]
            if len(plausible) != 1 or plausible[0] != selection.candidates[i]:
                return RouteDecision("review", ("policy_review_required",))
        return _candidate_decision(context, selection.candidates[i], i, confirmation.action)
    if selection.status == "verified" and selection.selected is not None:
        indices = [i for i, c in enumerate(selection.candidates) if c == selection.selected]
        plausible = [c for c in selection.candidates if c.verdict.status in ("verified", "review")
                     and c.card.object_kind not in ("street", "organization")]
        if len(indices) == 1 and plausible == [selection.selected]:
            return _candidate_decision(context, selection.selected, indices[0], "automatic")
    return RouteDecision("review", ("policy_review_required",))
