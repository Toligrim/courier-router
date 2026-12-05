"""Bounded JSON diagnostics. Never attach request bodies or traceback locals."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import math
import tempfile
from uuid import uuid4
import httpx
from .errors import GeocodingError
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sys
import time
import traceback
from urllib.parse import urlsplit, urlunsplit


_context: ContextVar[dict] = ContextVar("diagnostic_context", default={})
_logger = logging.getLogger("courier_router")

# Only structured, non-content fields may cross the diagnostics boundary.
# Never add free-form provider text, input values, file names, URLs or coordinates.
REASON_CODES = frozenset("""
    city_match city_mismatch region_match region_mismatch locality_match locality_mismatch
    street_match street_fuzzy_match street_mismatch street_conflict street_tokens_incomplete
    house_match house_letter_diff house_mismatch house_missing block_match block_mismatch
    block_missing structure_match structure_mismatch structure_missing litera_match litera_missing
    litera_mismatch coordinates_missing low_match_score prefix_locality_tokens_missing
    locality_tokens_missing administrative_tokens_missing candidate_selected candidate_not_house
    candidate_score_below_verified legacy_evidence_unavailable final_cache_hit alias_hit
    provider_result provider_attempt cache_refresh raw_cache_hit raw_cache_miss raw_cache_stale raw_cache_retry_miss
    not_attempted not_found timeout unavailable blocked extraction technical_error
    strong_mismatch outside_expected_area override_allowed low_confidence coarse_precision
    invalid_coordinates policy_review_required policy_unavailable_result policy_invalid_confidence policy_manual_point policy_auto_accepted policy_candidate_selected policy_details_confirmed policy_stale_confirmation policy_search_incomplete
    parse_error geocode_error matrix_error solver_error solver_infeasible geometry_error
    render_error diagnostics_error http_error transport_error internal_error
    normalization_unchanged normalization_unavailable normalization_unparsed
    normalization_unknown_locality normalization_missing_locality normalization_exact
    normalization_not_found normalization_ambiguous normalization_corrected
    v2_region_missing_request v2_region_missing_candidate v2_region_conflict
    v2_region_ambiguous v2_district_admin_missing_request v2_district_admin_missing_candidate
    v2_district_admin_conflict v2_district_admin_ambiguous v2_settlement_missing_request
    v2_settlement_missing_candidate v2_settlement_conflict v2_settlement_ambiguous
    v2_street_missing_request v2_street_missing_candidate v2_street_conflict
    v2_street_ambiguous v2_house_missing_request v2_house_missing_candidate
    v2_house_conflict v2_house_ambiguous v2_block_missing_request
    v2_block_missing_candidate v2_block_conflict v2_block_ambiguous
    v2_building_missing_request v2_building_missing_candidate v2_building_conflict
    v2_building_ambiguous v2_litera_missing_request v2_litera_missing_candidate
    v2_litera_conflict v2_litera_ambiguous v2_parent_localities_missing_request
    v2_parent_localities_missing_candidate v2_parent_localities_conflict v2_parent_localities_ambiguous
    v2_microdistrict_missing_request v2_microdistrict_missing_candidate v2_microdistrict_conflict
    v2_microdistrict_ambiguous v2_territory_missing_request v2_territory_missing_candidate
    v2_territory_conflict v2_territory_ambiguous v2_snt_missing_request
    v2_snt_missing_candidate v2_snt_conflict v2_snt_ambiguous
    v2_areas_missing_request v2_areas_missing_candidate v2_areas_conflict
    v2_areas_ambiguous v2_supported_street_correction v2_request_unresolved
    v2_candidate_unresolved v2_dictionary_uncertain v2_components_match
    v2_search_selected v2_search_ambiguous v2_search_incomplete
    v2_search_unsafe_query v2_search_request_conflict v2_search_no_verified v2_search_all_rejected
""".split())
_ENUMS = {
    "stage": set("parse pdf_conversion geocode depot routing_matrix optimization routing_geometry render_map diagnostics".split()),
    "source": set("alias cache yandex dadata nominatim yandex:cache-refresh dadata:cache-refresh nominatim:cache-refresh yandex_fallback yandex_crosscheck dadata+openai dadata+anthropic yandex+openai yandex+anthropic nominatim+openai nominatim+anthropic".split()),
    "provider": set("yandex yandex_maps dadata dadata_suggest dadata_clean nominatim ors osrm alias config stub".split()),
    "precision": set("exact nearest_house house number verified unknown street settlement city district".split()),
    "resolver_status": set("verified review strong_mismatch alias not_found ambiguous unresolved rejected technical_error".split()),
    "outcome": set("accepted review rejected not_found technical_error not_attempted".split()),
    "normalization_status": set("unchanged unavailable unparsed unknown_locality missing_locality exact not_found ambiguous corrected".split()),
    "reason": REASON_CODES,
    "stage_code": REASON_CODES,
    "method": {"GET", "POST", "HEAD", "OPTIONS", "PUT", "DELETE", "PATCH"},
    "file_type": {".xlsx", ".csv", ".pdf"},
    "resource": {"page", "context", "browser"},
}
_NUMBERS = set("""
    source_row stop_count point_count candidate_count resolver_version normalizer_version
    extractor_version score confidence elapsed_ms upload_bytes attempt status max_bytes
    backup_count failed_tiles zoom number
""".split())
_BOOLEANS = {"found", "retry", "feasible", "outside_expected_area", "requires_review"}
_IDS = {"request_id", "run_id", "expected"}
_SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_SAFE_VERSION = re.compile(r"[0-9]{8}(?:-[a-f0-9]{8,64})?\Z")
_EVENT = re.compile(r"[a-z][a-z0-9_.]{0,80}\Z")


def reason_codes(values):
    """Filter reason codes from old caches/providers; never log their raw values."""
    if not isinstance(values, (tuple, list)):
        return []
    return list(dict.fromkeys(v for v in values if isinstance(v, str) and v in REASON_CODES))[:40]


def safe_fields(fields):
    result = {}
    dropped = False
    for key, value in fields.items():
        if key == "reason_codes":
            result[key] = reason_codes(value)
        elif key in _NUMBERS and (type(value) is int and abs(value) <= 10**12
                                  or type(value) is float and key in {"score", "confidence", "elapsed_ms"}
                                  and math.isfinite(value)):
            result[key] = value
        elif key in _BOOLEANS and isinstance(value, bool):
            result[key] = value
        elif key in _ENUMS and isinstance(value, str) and value in _ENUMS[key]:
            result[key] = value
        elif key == "status" and isinstance(value, str) and value in _ENUMS["normalization_status"]:
            result[key] = value
        elif key == "redacted" and value == "[REDACTED]":
            result[key] = value
        elif key in _IDS and isinstance(value, str) and _SAFE_ID.fullmatch(value):
            result[key] = value
        elif key == "dictionary_version" and isinstance(value, str) and _SAFE_VERSION.fullmatch(value):
            result[key] = value
        elif value is None and key in (_NUMBERS | set(_ENUMS) | {"dictionary_version"}):
            result[key] = None
        else:
            dropped = True
    if dropped:
        result["redacted"] = "[REDACTED]"
    return result


def error_reason(exc):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, GeocodingError):
            return exc.code if exc.code in {"not_found", "timeout", "unavailable", "blocked", "extraction", "invalid_coordinates",
                                                  "outside_expected_area", "strong_mismatch", "policy_review_required",
                                                  "policy_unavailable_result", "policy_invalid_confidence"} else "geocode_error"
        if isinstance(exc, httpx.TimeoutException) or isinstance(exc, TimeoutError):
            return "timeout"
        if isinstance(exc, httpx.HTTPStatusError):
            return "http_error"
        if isinstance(exc, httpx.TransportError):
            return "transport_error"
        exc = exc.__cause__ or exc.__context__
    return "internal_error"


def _exception_fields(exc_info):
    """Keep exception class and frame names/line numbers, not text or source lines."""
    exc = exc_info[1]
    if exc is None:
        return {}
    parts = []
    seen = set()
    first = type(exc).__name__
    while exc is not None and id(exc) not in seen and len(parts) < 8:
        seen.add(id(exc))
        frames = traceback.extract_tb(exc.__traceback__)[-20:] if exc.__traceback__ else []
        parts.append(type(exc).__name__ + "".join(
            f"\n  {frame.name}:{frame.lineno}" for frame in frames
        ))
        exc = exc.__cause__ or exc.__context__
    return {"error_type": first, "traceback": "\nCaused by: ".join(parts)}


def correlation():
    return {key: _context.get().get(key) or uuid4().hex[:16]
            for key in ("request_id", "run_id")}


def write_diagnostic_report(path, rows, *, complete):
    """Private, content-free JSON report; replace atomically, never expose input data."""
    data = {"schema_version": 1, **correlation(), "complete": complete,
            "stops": [safe_fields(row) for row in rows]}
    write_private_json(path, data)


def write_private_json(path, data):
    """Atomic 0600 output for run artifacts; data must never be logged."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".diagnostics-", delete=False) as stream:
            temp = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def safe_url(url: str) -> str:
    """Log a destination without query strings, fragments or credentials."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.port:
        host += f":{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path, "", ""))[:1000]


def _release():
    label = os.getenv("COURIER_RELEASE", "development")
    if not re.fullmatch(r"[A-Za-z0-9_.+-]{1,128}", label):
        return "[REDACTED]"
    if any(secret and len(secret) >= 6 and secret in label
           for key, secret in os.environ.items()
           if re.search(r"password|passwd|secret|token|api[_-]?key|authorization|cookie", key, re.I)):
        return "[REDACTED]"
    return label


class JsonFormatter(logging.Formatter):
    def format(self, record):
        entry = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "release": _release(),
            "schema_version": 1,
            "event": record.getMessage() if _EVENT.fullmatch(record.getMessage()) else "unstructured.event",
            **getattr(record, "event_fields", {}),
        }
        if record.exc_info:
            entry.update(_exception_fields(record.exc_info))
        return json.dumps(entry, ensure_ascii=False, allow_nan=False)


class _FileHandler(RotatingFileHandler):
    def _open(self):
        fd = os.open(self.baseFilename, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        os.fchmod(fd, 0o600)
        return os.fdopen(fd, self.mode, encoding=self.encoding, errors=self.errors)

    def handleError(self, record):
        # The console handler still receives this event. Do not let logging stop a route.
        try:
            sys.stderr.write("Courier Router: application log write failed; use the system journal.\n")
        except Exception:
            pass


def configure_logging(path=None, *, max_bytes=5 * 1024 * 1024, backup_count=5, console=None):
    """Configure only our package; leave uvicorn and third-party HTTP logging alone."""
    for handler in _logger.handlers[:]:
        if getattr(handler, "_courier_owned", False):
            _logger.removeHandler(handler)
            handler.close()
    _logger.setLevel(logging.INFO)
    formatter = JsonFormatter()
    stream = logging.StreamHandler(console if console is not None else sys.stderr)
    stream.setFormatter(formatter)
    stream._courier_owned = True
    _logger.addHandler(stream)
    path = Path(path or os.getenv("COURIER_LOG_FILE", "data/logs/application.jsonl"))
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
        handler = _FileHandler(path, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8")
        handler.setFormatter(formatter)
        handler._courier_owned = True
        _logger.addHandler(handler)
    except OSError:
        log_event("logging.file_unavailable", level=logging.ERROR, exc_info=True)
    log_event("logging.ready", max_bytes=max_bytes, backup_count=backup_count)


def log_event(event: str, *, level=logging.INFO, exc_info=False, **fields):
    data = safe_fields({**_context.get(), **fields})
    if exc_info:
        data.update(_exception_fields(sys.exc_info()))
    # Do not attach raw exc_info to the logging record: other handlers could print it.
    _logger.log(level, event if _EVENT.fullmatch(event) else "unstructured.event",
                extra={"event_fields": data})


@contextmanager
def log_context(**fields):
    token = _context.set({**_context.get(), **fields})
    try:
        yield
    finally:
        _context.reset(token)


@contextmanager
def stage(name: str, **fields):
    started = time.monotonic()
    with log_context(stage=name, **fields):
        log_event("stage.started")
        try:
            yield
        except Exception as exc:
            code = {"parse": "parse_error", "pdf_conversion": "parse_error",
                    "geocode": "geocode_error", "depot": "geocode_error",
                    "routing_matrix": "matrix_error", "optimization": "solver_error",
                    "routing_geometry": "geometry_error", "render_map": "render_error",
                    "diagnostics": "diagnostics_error"}.get(name, "internal_error")
            row_fields = {}
            if name == "parse":
                match = re.match(r"Строка (\d{1,9})(?:\D|$)", str(exc))
                if match:
                    row_fields["source_row"] = int(match.group(1))
            log_event("stage.failed", level=logging.ERROR, exc_info=True,
                      stage_code=code, reason=error_reason(exc), **row_fields,
                      elapsed_ms=round((time.monotonic() - started) * 1000, 1))
            raise
        else:
            log_event("stage.completed", elapsed_ms=round((time.monotonic() - started) * 1000, 1))
