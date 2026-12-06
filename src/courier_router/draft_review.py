"""COD-108: validated, run-local address review actions.

The preview proof authenticates the proposed fields, not admission. The draft
worker must recheck the owner, revision, policy and current row under its lock.
Legacy candidate cards are deliberately not actionable.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from math import isfinite

from .address_components import parse_address
from .candidate_search import build_queries
from .domain import GeoPoint
from .geocode import strip_apartment
from .route_policy import manual_decision

MAX_ADDRESS = 512
MAX_ACTIONS = 12
REVIEWABLE = frozenset({"review", "rejected", "not_found", "technical_error"})
REASONS = {"manual": "policy_manual_point", "address": "corrected_address"}
MANUAL_NOTE = "Ручная точка для этого маршрута; адрес геокодером не подтверждён."


def can_apply(state, row):
    return (state["phase"] == "geocode"
            and (state["state"] == "needs_review"
                 or state["state"] == "failed" and state["retryable"])
            and row["status"] in REVIEWABLE
            and len(row.get("review_history", [])) < MAX_ACTIONS)


def canonical_address(value, district=""):
    if (not isinstance(value, str) or not value.strip() or len(value) > MAX_ADDRESS
            or any(ord(char) < 32 for char in value)):
        raise ValueError("Invalid address")
    queries = build_queries(parse_address(value, district))
    if not queries or len(queries[0].text) > MAX_ADDRESS:
        raise ValueError("Unsafe address")
    return queries[0].text


def coordinate(value):
    if not isinstance(value, str) or not re.fullmatch(r"[+-]?[0-9]{1,3}(?:[.,][0-9]{1,10})?", value.strip()):
        raise ValueError("Invalid coordinate")
    return float(value.strip().replace(",", "."))


def fields_for(proposal):
    action = proposal["action"]
    if action == "manual":
        return {key: f"{proposal[key]:.10f}" for key in ("lat", "lon")}
    if action == "address":
        return {"address": proposal["address"]}
    raise ValueError("Unsupported review action")


def input_fields(form):
    action = form.get("action")
    keys = {"lat", "lon"} if action == "manual" else {"address"} if action == "address" else set()
    if not keys or set(form) != keys | {"revision", "action", "token"}:
        raise ValueError("Invalid review form")
    return {key: form[key] for key in keys}


def proof(secret, owner, run_id, source_row, revision, action, fields):
    value = json.dumps(["draft-review-v1", owner, run_id, source_row, revision, action, fields],
                       sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hmac.new(secret.encode("utf-8"), value.encode("utf-8"), hashlib.sha256).hexdigest()


def payload(action, fields, policy):
    if action == "manual" and set(fields) == {"lat", "lon"}:
        lat, lon = coordinate(fields["lat"]), coordinate(fields["lon"])
        if manual_decision(policy, lat, lon).allowed:
            return {"lat": lat, "lon": lon}
    elif action == "address" and set(fields) == {"address"}:
        address = fields["address"]
        # The signed proposal is already complete and round-trippable. Do not
        # append the old district or any original delivery details to the query.
        if canonical_address(address) == address:
            return {"address": address}
    raise ValueError("Invalid review payload")


def validate_payload(action, value, policy):
    if not isinstance(value, dict):
        raise ValueError("Invalid persisted review payload")
    if action == "manual" and set(value) == {"lat", "lon"}:
        if not manual_decision(policy, value["lat"], value["lon"]).allowed:
            raise ValueError("Invalid persisted point")
        return
    if action == "address" and payload(action, value, policy) == value:
        return
    raise ValueError("Invalid persisted review payload")


def manual_geo(source, value, previous_actions=()):
    # Retain the last explicit corrected address for display, not as evidence
    # of house identity. No manual point is entered into the geocoder cache.
    address = next((entry["payload"]["address"] for entry in reversed(previous_actions)
                    if entry["action"] == "address"), strip_apartment(source["address_raw"]))
    return GeoPoint(value["lat"], value["lon"], "manual", address,
                    precision="unknown", confidence=0.0)


def bare(row):
    return {key: value for key, value in row.items()
            if key not in ("review_history", "review_original")}


def checked_history(state, source, row, policy, digest):
    if "review_history" not in row:
        if "review_original" in row:
            raise ValueError("Missing review history")
        return []
    history = row["review_history"]
    original = row.get("review_original")
    if (not isinstance(history, list) or not 1 <= len(history) <= MAX_ACTIONS
            or not isinstance(original, dict) or bare(original) != original
            or original.get("source_row") != source["source_row"]
            or original.get("status") not in REVIEWABLE):
        raise ValueError("Invalid review history")
    last_revision = -1
    for entry in history:
        if not isinstance(entry, dict):
            raise ValueError("Invalid review record")
        action = entry.get("action")
        revision = entry.get("revision")
        at = entry.get("at")
        if (action not in REASONS or entry.get("reason") != REASONS[action]
                or entry.get("actor") != state["owner"] or entry.get("scope") != "run"
                or entry.get("source_row") != source["source_row"]
                or entry.get("source_digest") != digest(source)
                or type(revision) is not int or not last_revision < revision < state["revision"]
                or type(at) not in (int, float) or not isfinite(at) or at < 0
                or entry.get("previous_status") not in REVIEWABLE
                or not isinstance(entry.get("previous_digest"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", entry["previous_digest"])):
            raise ValueError("Invalid review record")
        validate_payload(action, entry.get("payload"), policy)
        last_revision = revision
    if (history[0]["previous_digest"] != digest(original)
            or history[0]["previous_status"] != original["status"]
            or any(entry["action"] == "manual" for entry in history[:-1])):
        raise ValueError("Invalid review evidence")
    return history


def corrected_source(source, history):
    if not history:
        return source
    if history[-1]["action"] != "address":
        raise ValueError("Manual points must not be geocoded")
    return dict(source, address_raw=history[-1]["payload"]["address"], district="")
