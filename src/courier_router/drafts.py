"""Opt-in persisted run workflow with explicit run-local review actions.

Structured candidate search/confirmation remains inactive. A run owns its
immutable source rows and private evidence. All state transitions hold the
COD-105 run lock; the client never supplies an admission decision.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
import time
from dataclasses import asdict
from datetime import date
from pathlib import Path
from uuid import uuid4

from . import cli, draft_review
from .diagnostics import (error_reason, log_event, reason_codes,
                          write_diagnostic_report, write_private_json)
from .domain import GeoPoint, Operation, Payment, Stop, TimeWindow
from .geocode import YandexMapsGeocoder
from .route_edit import RouteRecoveryRequired, publish_artifacts, route_lock
from .route_policy import POLICY_VERSION, RoutePolicy, legacy_decision, manual_decision
from .storage import Storage

SCHEMA_VERSION = 1
TTL_SECONDS = 7 * 24 * 60 * 60
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_STOPS = 200
MAX_ACTIVE_DRAFTS = 20
MAX_SOURCE_BYTES = 2 * 1024 * 1024
MAX_RESULT_BYTES = 64 * 1024
MAX_DRAFT_BYTES = 32 * 1024 * 1024
RETRY_ROWS = frozenset({"pending", "not_found", "technical_error"})
ROW_STATES = RETRY_ROWS | {"accepted", "review", "rejected"}
STATES = frozenset({"parsed", "geocoding", "needs_review", "ready",
                    "routing", "completed", "failed"})


class DraftNotFound(RuntimeError):
    pass


class DraftExpired(RuntimeError):
    pass


class DraftConflict(RuntimeError):
    pass


class DraftLimit(RuntimeError):
    pass


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _digest(value):
    return hashlib.sha256(_json_bytes(value)).hexdigest()


def _policy_stamp(c):
    return {"policy": POLICY_VERSION, "resolver": cli.RESOLVER_VERSION,
            "normalizer": cli.NORMALIZER_VERSION,
            "region": asdict(RoutePolicy.from_config(c)), "geocoder": c.geocoder,
            "crosscheck": bool(getattr(c, "yandex_crosscheck", False)),
            "llm_provider": c.llm_provider,
            "settings_digest": _digest([
                c.depot_address, c.depot_lat, c.depot_lon, c.default_service_min,
                getattr(c, "address_dictionary_dir", ""),
                getattr(c, "yandex_xcheck_warn_m", 75),
            ])}


def _validate_parameters(day, depart, end):
    if (date.fromisoformat(day).isoformat() != day
            or not re.fullmatch(r"[0-9]{2}:[0-9]{2}", depart)
            or end not in ("open", "depot")):
        raise ValueError("Invalid draft parameters")
    cli.minutes(depart)


def _pretty_size(value):
    return len(json.dumps(value, ensure_ascii=False, indent=2,
                          allow_nan=False).encode("utf-8")) + 1


def _save(folder, state):
    if _pretty_size(state) > MAX_DRAFT_BYTES:
        raise DraftLimit("Draft size limit exceeded")
    write_private_json(folder / "draft.json", state)


def _load(folder, owner, *, check_expiry=True):
    try:
        meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        if meta.get("uploaded_by") != owner:
            raise DraftNotFound()
        path = folder / "draft.json"
        if path.stat().st_size > MAX_DRAFT_BYTES:
            raise DraftConflict("Oversized persisted draft")
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise DraftNotFound() from None
    if (state.get("schema_version") != SCHEMA_VERSION or state.get("state") not in STATES
            or state.get("owner") != owner or state.get("source_digest") != _digest(state["source"])
            or state.get("phase") not in ("parse", "geocode", "routing")
            or type(state.get("total")) is not int
            or not isinstance(state.get("fingerprint"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", state["fingerprint"])
            or type(state.get("revision")) is not int or state["revision"] < 0
            or any(state.get(key) != meta.get(key) for key in ("date", "depart", "end"))
            or state.get("total") != len(state["source"]) or len(state["source"]) > MAX_STOPS
            or state["total"] != len(state["rows"])):
        raise DraftConflict("Invalid persisted draft")
    source_ids = [row["source_row"] for row in state["source"]]
    result_ids = [row["source_row"] for row in state["rows"]]
    if (source_ids != result_ids or len(set(source_ids)) != len(source_ids)
            or any(type(i) is not int or i <= 0 for i in source_ids)
            or any(row["status"] not in ROW_STATES for row in state["rows"])):
        raise DraftConflict("Invalid persisted stop identities")
    if check_expiry and state["state"] != "completed" and time.time() >= state["expires_at"]:
        raise DraftExpired()
    return state


def read_draft(folder, owner):
    with route_lock(folder):
        return _load(folder, owner)


def _cleanup_and_count(root, owner, fingerprint):
    """Only this owner's incomplete, expired draft folders; never completed runs."""
    active = 0
    existing = None
    for folder in root.iterdir():
        if folder.is_symlink() or not folder.is_dir():
            continue
        if folder.name.startswith(".draft-init-"):
            # This scan holds the user creation lock; no live importer owns it.
            if time.time() - folder.stat().st_mtime >= TTL_SECONDS:
                shutil.rmtree(folder)
            continue
        if not re.fullmatch(r"[0-9a-f]{32}", folder.name):
            continue
        if not (folder / "draft.json").is_file():
            continue
        try:
            with route_lock(folder):
                state = _load(folder, owner, check_expiry=False)
                if state["state"] == "completed":
                    if state["fingerprint"] == fingerprint:
                        existing = folder
                    continue
                if time.time() >= state["expires_at"]:
                    # Do not delete unexpected published artifacts.
                    if (folder / "route.json").exists():
                        active += 1
                    else:
                        shutil.rmtree(folder)
                else:
                    active += 1
                    if state["fingerprint"] == fingerprint:
                        existing = folder
        except (DraftNotFound, DraftConflict, RouteRecoveryRequired, OSError, ValueError, KeyError, TypeError):
            # Preserve unknown/corrupt/recovery evidence and count against quota.
            active += 1
    return active, existing


def create_draft(c, root: Path, owner: str, payload: bytes, suffix: str,
                 filename: str, day: str, depart: str, end: str):
    """Identical input and parameters in an owner's namespace reuse one run."""
    _validate_parameters(day, depart, end)
    if c.llm_provider != "none":
        raise DraftConflict("Draft workflow requires LLM_PROVIDER=none")
    if len(payload) > MAX_UPLOAD_BYTES:
        raise DraftLimit("Draft upload too large")
    if suffix not in (".xlsx", ".csv", ".pdf"):
        raise ValueError("Invalid draft file type")
    fingerprint = _digest([hashlib.sha256(payload).hexdigest(), suffix, day, depart, end])
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with route_lock(root / ".draft-create"):
        active, existing = _cleanup_and_count(root, owner, fingerprint)
        if existing is not None:
            with route_lock(existing):
                if existing.exists():
                    _load(existing, owner)
                    return existing.name
        if active >= MAX_ACTIVE_DRAFTS:
            raise DraftLimit("Too many active drafts")
        # Never reuse an expired/deleted run identity: stale action forms must
        # not target a replacement draft even for identical source bytes.
        key = uuid4().hex
        folder = root / key
        with route_lock(folder):
            if folder.exists():
                raise DraftConflict("Run identity collision")
            # Atomic directory publication: a second upload cannot see a half import.
            with tempfile.TemporaryDirectory(prefix=".draft-init-", dir=root) as directory:
                work = Path(directory) / "run"
                work.mkdir(mode=0o700)
                original = work / ("input" + suffix)
                original.write_bytes(payload)
                original.chmod(0o600)
                write_private_json(work / "meta.json", {
                    "date": day, "depart": depart, "end": end,
                    "uploaded_by": owner, "filename": filename[:255],
                })
                now = time.time()
                state = {"schema_version": SCHEMA_VERSION, "owner": owner,
                         "fingerprint": fingerprint,
                         "created_at": now, "expires_at": now + TTL_SECONDS,
                         "state": "parsed", "phase": "geocode", "retryable": True, "revision": 0,
                         "reason_codes": [], "policy_stamp": _policy_stamp(c),
                         "dictionary_version": None, "dictionary_set": False,
                         "date": day, "depart": depart, "end": end,
                         "total": 0, "source": [], "rows": []}
                try:
                    table = original
                    if suffix == ".pdf":
                        table, _ = cli.convert_pdf_to_xlsx(original, work / "input.xlsx")
                        table.chmod(0o600)
                    stops = cli.read_table(table, c.default_service_min)
                    source = [asdict(stop) for stop in stops]
                    ids = [row["source_row"] for row in source]
                    if (not source or len(source) > MAX_STOPS
                            or len(set(ids)) != len(ids)
                            or any(type(i) is not int or i <= 0 for i in ids)
                            or _pretty_size(source) > MAX_SOURCE_BYTES):
                        raise DraftLimit("Draft stop or input size limit")
                    state["source"] = source
                    state["total"] = len(source)
                    state["rows"] = [{"source_row": i, "status": "pending", "attempts": 0,
                                      "reason_codes": ["not_attempted"]} for i in ids]
                except Exception:
                    # No partial parse is ever presented as an accepted subset.
                    state.update(state="failed", phase="parse", retryable=False,
                                 reason_codes=["parse_error"])
                    log_event("draft.parse.failed", level=40, exc_info=True)
                state["source_digest"] = _digest(state["source"])
                _save(work, state)
                work.rename(folder)
    return key


def _stop(source):
    data = dict(source)
    data["operation"] = Operation(data["operation"])
    data["payment"] = Payment(**data["payment"])
    data["window"] = TimeWindow(**data["window"]) if data["window"] else None
    data["geo"] = None
    return Stop(**data)


def _policy(c, geo, report, coord_status):
    return legacy_decision(RoutePolicy.from_config(c), geo,
                           explicit_manual=report.get("source") == "alias",
                           requires_review=coord_status != "ok" or bool(report.get("requires_review")))


def _check_stamp(c, state):
    if state["policy_stamp"] != _policy_stamp(c):
        raise DraftConflict("Draft policy changed; import a new draft")


def _geocode_row(c, store, geocoder, source, prior):
    stop = _stop(source)
    diagnostics = {}
    report = None
    try:
        reports = cli.geocode_stops(c, [stop], store, geocoder=geocoder,
                                    diagnostic_rows=diagnostics)
        if len(reports) != 1 or reports[0]["row"] != stop.source_row:
            raise ValueError("Incomplete stop report")
        report = reports[0]
        decision = _policy(c, stop.geo, report, stop.coord_status)
        status = decision.status
        codes = list(decision.reason_codes)
    except Exception as exc:
        # Some failures (prefetch/crosscheck/DB) happen outside the per-stop
        # diagnostic handler. A preceding accepted diagnostic is not admission.
        entry = diagnostics.get(stop.source_row, {})
        status = entry.get("outcome")
        if status not in ("rejected", "not_found", "technical_error"):
            status = "not_found" if error_reason(exc) == "not_found" else "technical_error"
        codes = list(entry.get("reason_codes", [])) if entry.get("outcome") == status else []
        if not codes:
            codes = [error_reason(exc)]
        store.con.rollback()
        log_event("draft.stop.failed", level=40, source_row=stop.source_row, exc_info=True)
    entry = diagnostics.get(stop.source_row, {})
    try:
        result = {"source_row": stop.source_row, "status": status,
                  "attempts": prior["attempts"] + 1,
                  "reason_codes": reason_codes([*codes, *entry.get("reason_codes", [])]),
                  "diagnostic": entry, "report": report,
                  "geo": asdict(stop.geo) if stop.geo is not None else None,
                  "coord_status": stop.coord_status, "coord_note": stop.coord_note,
                  "warnings": stop.warnings}
        if _pretty_size(result) > MAX_RESULT_BYTES:
            raise ValueError("Oversized evidence")
    except (ValueError, TypeError, OverflowError, RecursionError):
        # Keep a known rejection (e.g. NaN) blocked with its actual reason.
        # Other unpersistable evidence becomes a retryable extraction failure,
        # never a truncated, usable candidate.
        rejected = status == "rejected"
        result = {"source_row": stop.source_row,
                  "status": "rejected" if rejected else "technical_error",
                  "attempts": prior["attempts"] + 1,
                  "reason_codes": reason_codes([*codes, "extraction"]) if rejected else ["extraction"]}
    return result


def _diagnostics(folder, state):
    rows = []
    for row in state["rows"]:
        diagnostic = dict(row.get("diagnostic", {}))
        diagnostic.update(source_row=row["source_row"],
                          outcome="not_attempted" if row["status"] == "pending" else row["status"],
                          reason_codes=row["reason_codes"])
        rows.append(diagnostic)
    write_diagnostic_report(folder / "geocoding-diagnostics.json", rows,
                            complete=all(row["status"] != "pending" for row in state["rows"]))


def _close_client(obj):
    client = getattr(obj, "client", None)
    if client is not None:
        try:
            client.close()
        except Exception:
            log_event("draft.client.close.failed", level=40, exc_info=True)


def _is_replay(state, revision):
    if type(revision) is not int or revision < 0 or revision > state["revision"]:
        raise DraftConflict("Invalid draft revision")
    return revision < state["revision"]


def geocode_draft(c, folder, owner, revision):
    with route_lock(folder):
        state = _load(folder, owner)
        if _is_replay(state, revision):
            return state
        if state["state"] in ("ready", "completed") or state["phase"] in ("parse", "routing"):
            return state
        if state["state"] == "failed" and not state["retryable"]:
            raise DraftConflict("Draft requires a new import")
        _check_stamp(c, state)
        targets = [i for i, row in enumerate(state["rows"]) if row["status"] in RETRY_ROWS]
        if not targets and state["state"] == "needs_review":
            return state
        state["revision"] += 1
        if not targets:
            # A worker may have died after its final row checkpoint but before
            # publishing the aggregate state. Recover without a provider call.
            _diagnostics(folder, state)
            ready = all(row["status"] == "accepted" for row in state["rows"])
            state.update(state="ready" if ready else "needs_review", retryable=False,
                         reason_codes=[])
            _save(folder, state)
            return state
        state.update(state="geocoding", phase="geocode", retryable=True, reason_codes=[])
        _save(folder, state)
        store = geocoder = None
        try:
            store = Storage(c.db_path)
            store.alias_owner = owner
            geocoder = cli.get_geocoder(c)
            dictionary = getattr(geocoder, "dictionary_version", None)
            if state["dictionary_set"] and state["dictionary_version"] != dictionary:
                raise DraftConflict("Draft dictionary version changed")
            state.update(dictionary_version=dictionary, dictionary_set=True)
            _save(folder, state)
            for i in targets:
                source, prior = state["source"][i], state["rows"][i]
                history = _review_history(c, state, source, prior)
                effective = draft_review.corrected_source(source, history)
                result = _geocode_row(c, store, geocoder, effective, prior)
                if history:
                    result.update(review_history=history, review_original=prior["review_original"])
                state["rows"][i] = result
                _save(folder, state)
            _diagnostics(folder, state)
            ready = all(row["status"] == "accepted" for row in state["rows"])
            state.update(state="ready" if ready else "needs_review",
                         retryable=any(row["status"] in RETRY_ROWS for row in state["rows"]))
        except DraftConflict:
            state.update(state="failed", retryable=False, reason_codes=["policy_stale_confirmation"])
            _save(folder, state)
            raise
        except Exception as exc:
            state.update(state="failed", retryable=True, reason_codes=[error_reason(exc)])
            log_event("draft.geocode.failed", level=40, exc_info=True)
            try:
                _diagnostics(folder, state)
            except Exception:
                log_event("draft.diagnostics.failed", level=40, exc_info=True)
        finally:
            if store is not None:
                store.con.close()
            if geocoder is not None:
                _close_client(geocoder)
        _save(folder, state)
        return state


def _review_history(c, state, source, row):
    try:
        return draft_review.checked_history(state, source, row, RoutePolicy.from_config(c), _digest)
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        raise DraftConflict("Invalid persisted review decision") from exc


def _review_geocode(c, state, owner, effective, prior):
    store = geocoder = None
    try:
        store = Storage(c.db_path)
        store.alias_owner = owner
        geocoder = cli.get_geocoder(c)
        if (not state["dictionary_set"]
                or getattr(geocoder, "dictionary_version", None) != state["dictionary_version"]):
            raise DraftConflict("Draft dictionary version changed")
        return _geocode_row(c, store, geocoder, effective, prior)
    finally:
        if store is not None:
            store.con.close()
        if geocoder is not None:
            _close_client(geocoder)


def apply_review(c, folder, owner, revision, source_row, action, fields):
    """Persist an explicit, run-only correction. No candidate/pin/admission from the client."""
    with route_lock(folder):
        state = _load(folder, owner)
        replay = _is_replay(state, revision)
        index = next((i for i, source in enumerate(state["source"])
                      if source["source_row"] == source_row), None)
        if index is None:
            raise DraftNotFound()
        source, prior = state["source"][index], state["rows"][index]
        policy = RoutePolicy.from_config(c)
        value = draft_review.payload(action, fields, policy)
        history = _review_history(c, state, source, prior)
        if replay:
            if any(entry["revision"] == revision and entry["action"] == action
                   and entry["payload"] == value for entry in history):
                return state
            raise DraftConflict("Stale review action")
        if not draft_review.can_apply(state, prior):
            raise DraftConflict("Review action unavailable")
        _check_stamp(c, state)
        record = {"action": action, "scope": "run", "actor": owner,
                  "at": time.time(), "source_row": source_row, "source_digest": _digest(source),
                  "revision": revision, "payload": value, "reason": draft_review.REASONS[action],
                  "previous_status": prior["status"], "previous_digest": _digest(draft_review.bare(prior))}
        new_history = [*history, record]
        original = prior["review_original"] if history else draft_review.bare(prior)
        if action == "manual":
            point = draft_review.manual_geo(source, value, history)
            result = {"source_row": source_row, "status": "accepted", "attempts": prior["attempts"],
                      "reason_codes": ["policy_manual_point"], "geo": asdict(point),
                      "coord_status": "ok", "coord_note": "", "warnings": [draft_review.MANUAL_NOTE],
                      "report": {"source": "manual"}, "diagnostic": {}}
        else:
            effective = draft_review.corrected_source(source, new_history)
            result = _review_geocode(c, state, owner, effective, prior)
        result.update(review_history=new_history, review_original=original)
        state["rows"][index] = result
        state["revision"] += 1
        ready = all(row["status"] == "accepted" for row in state["rows"])
        state.update(state="ready" if ready else "needs_review",
                     retryable=any(row["status"] in RETRY_ROWS for row in state["rows"]),
                     reason_codes=[])
        # One atomic draft checkpoint owns both the action audit and admission.
        _save(folder, state)
        try:
            _diagnostics(folder, state)
        except Exception:
            # Finalization regenerates diagnostics before any routing call.
            log_event("draft.diagnostics.failed", level=40, exc_info=True)
        return state


def _admitted_stops(c, state):
    if not state["source"] or any(row["status"] != "accepted" for row in state["rows"]):
        raise DraftConflict("Unresolved stops")
    stops = []
    for source, row in zip(state["source"], state["rows"]):
        stop = _stop(source)
        stop.geo = GeoPoint(**row["geo"])
        stop.coord_status = row["coord_status"]
        stop.coord_note = row["coord_note"]
        stop.warnings = row["warnings"]
        history = _review_history(c, state, source, row)
        last = history[-1] if history else None
        if last and last["action"] == "manual":
            point = draft_review.manual_geo(source, last["payload"], history[:-1])
            if (row["geo"] != asdict(point) or row["report"] != {"source": "manual"}
                    or row["reason_codes"] != ["policy_manual_point"]
                    or stop.coord_status != "ok" or stop.coord_note != ""
                    or stop.warnings != [draft_review.MANUAL_NOTE]
                    or not manual_decision(RoutePolicy.from_config(c), point.lat, point.lon).allowed):
                raise DraftConflict("Stored manual point no longer admitted")
        else:
            if last:
                report = row.get("report")
                if (not isinstance(report, dict) or report.get("row") != source["source_row"]
                        or report.get("raw") != last["payload"]["address"]
                        or report.get("lat") != stop.geo.lat or report.get("lon") != stop.geo.lon):
                    raise DraftConflict("Stored corrected address no longer matches evidence")
            if not _policy(c, stop.geo, row["report"], stop.coord_status).allowed:
                raise DraftConflict("Stored stop no longer admitted")
        stops.append(stop)
    return stops


def _depot(c, state, owner):
    if state.get("depot") is not None:
        point = GeoPoint(**state["depot"])
        cli._require_route_geo(c, point, explicit_manual=point.provider == "config")
        return point
    store = Storage(c.db_path)
    geocoder = None
    try:
        store.alias_owner = owner
        geocoder = cli.get_geocoder(c)
        if getattr(geocoder, "dictionary_version", None) != state["dictionary_version"]:
            raise DraftConflict("Draft dictionary version changed")
        if isinstance(geocoder, YandexMapsGeocoder):
            geocoder.lookup = lambda jobs: cli._yandex_lookup_cached(c, store, jobs, retry_misses=True)
        return cli.depot(c, geocoder)
    finally:
        store.con.close()
        if geocoder is not None:
            _close_client(geocoder)


def finalize_draft(c, folder, owner, revision):
    with route_lock(folder):
        state = _load(folder, owner)
        if _is_replay(state, revision) or state["state"] == "completed":
            return state
        if state["state"] != "ready" and not (state["phase"] == "routing"
                                                and state["state"] in ("routing", "failed")
                                                and state["retryable"]):
            raise DraftConflict("Draft is not ready")
        _check_stamp(c, state)
        stops = _admitted_stops(c, state)
        state.update(state="routing", phase="routing", retryable=True, reason_codes=[])
        state["revision"] += 1
        _save(folder, state)
        router = None
        try:
            # Write diagnostics for every row before any routing provider call.
            _diagnostics(folder, state)
            d = _depot(c, state, owner)
            depot_data = asdict(d)
            if _pretty_size(depot_data) > MAX_RESULT_BYTES:
                raise DraftLimit("Depot evidence too large")
            state["depot"] = depot_data
            _save(folder, state)
            depart_min = cli.minutes(state["depart"])
            end = state["end"]
            coords = [(d.lat, d.lon)] + [(s.geo.lat, s.geo.lon) for s in stops]
            router = cli.get_router(c)
            durations, distances = router.matrix(coords)
            sol = cli.solve_single_vehicle(stops, durations, distances, depart_min,
                                           end_mode=end, time_limit_sec=c.solver_time_limit_sec)
            indices = [v.stop_index for v in sol.visits]
            if (not sol.feasible or any(type(i) is not int for i in indices)
                    or sorted(indices) != list(range(len(stops)))):
                raise RuntimeError("Incomplete route solution")
            ordered = [stops[i] for i in indices]
            points = [(d.lat, d.lon)] + [(s.geo.lat, s.geo.lon) for s in ordered]
            if end == "depot":
                points.append((d.lat, d.lon))
            geometry, warning = cli.route_geometry(router, points)
            data = cli.route_json(stops, sol, geometry)
            if warning:
                data["warnings"].append(warning)
            text = cli.itinerary_text(state["date"], stops, sol, d.normalized_address,
                                      depart_min, end)
            text = cli._append_route_warning(text, warning)
            with tempfile.TemporaryDirectory(prefix=".draft-route-", dir=folder) as directory:
                work = Path(directory)
                write_private_json(work / "route.json", data)
                (work / "itinerary.txt").write_text(text, encoding="utf-8")
                (work / "itinerary.txt").chmod(0o600)
                cli.render_map(work / "route.png", (d.lat, d.lon),
                               [(s.geo.lat, s.geo.lon, s.operation.value) for s in ordered],
                               geometry, c.tile_url, c.tile_user_agent)
                (work / "route.png").chmod(0o600)
                completed = dict(state, state="completed", retryable=False, reason_codes=[])
                _save(work, completed)
                names = ("itinerary.txt", "route.png", "route.json", "draft.json")
                with publish_artifacts(folder, {name: work / name for name in names}):
                    pass
                return completed
        except DraftConflict:
            state.update(state="failed", retryable=False, reason_codes=["policy_stale_confirmation"])
            _save(folder, state)
            raise
        except Exception as exc:
            # COD-105 compensation failure must remain fail-closed. Never
            # overwrite recovery evidence or publish a completed draft.
            if any(folder.glob(".edit-rollback-*")):
                raise RouteRecoveryRequired() from None
            state.update(state="failed", retryable=True, reason_codes=[error_reason(exc)])
            _save(folder, state)
            log_event("draft.routing.failed", level=40, exc_info=True)
            return state
        finally:
            if router is not None:
                _close_client(router)
