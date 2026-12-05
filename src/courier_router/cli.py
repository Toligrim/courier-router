from __future__ import annotations
import argparse, json, os, platform, sys
from pathlib import Path
import shutil
import tempfile
import httpx
from .config import Config
from .domain import GeoPoint, Operation, Payment, Stop, TimeWindow
from .geocode import DaDataGeocoder, PublicNominatimGeocoder, YandexMapsGeocoder, RESOLVER_VERSION
from .llm import clean_with_openai, clean_with_anthropic
from .optimizer import sequence_route, solve_single_vehicle
from .parsing import normalize_phone, parse_window, read_table
from .pdf_converter import convert_pdf_to_xlsx
from .render import render_map
from .report import itinerary_text, route_json
from .routing import ORSRouter, OSRMRouter, RETRYABLE_ROUTING_STATUS
from .storage import Storage
from .address_dictionary import AddressDictionary, NORMALIZER_VERSION
from .diagnostics import (configure_logging, log_event, log_context, stage, correlation,
                          error_reason, reason_codes, safe_fields, write_diagnostic_report, write_private_json)
from .errors import GeocodingError, TableError
from .route_policy import RoutePolicy, legacy_decision, manual_decision
from .route_edit import (route_lock, route_version, check_version, stops_by_row,
                         done_state, publish_artifacts, write_json)


def minutes(s: str) -> int:
    h,m = s.split(":")
    h, m = int(h), int(m)
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"Некорректное время старта: {s!r}")
    return h*60 + m


def get_geocoder(c: Config):
    if c.geocoder == "yandex":
        directory = getattr(c, "address_dictionary_dir", "")
        dictionary = AddressDictionary.open_current(directory) if directory else None
        return YandexMapsGeocoder(dictionary)
    if c.geocoder == "dadata":
        return DaDataGeocoder(c.dadata_token, c.dadata_secret, use_clean=c.dadata_use_clean)
    if c.geocoder == "nominatim":
        return PublicNominatimGeocoder(c.tile_user_agent)
    raise RuntimeError(f"Неизвестный GEOCODER={c.geocoder}")


def get_router(c: Config):
    if c.router == "ors":
        return ORSRouter(c.ors_api_key)
    if c.router == "osrm":
        return OSRMRouter(c.osrm_url)
    raise RuntimeError(f"Неизвестный ROUTER={c.router}")


def maybe_llm_clean(c: Config, address: str, district: str) -> str:
    if c.llm_provider == "openai":
        if not c.openai_api_key:
            raise RuntimeError("LLM_PROVIDER=openai, но OPENAI_API_KEY пуст")
        return clean_with_openai(c.openai_api_key, c.openai_model, address, district)
    if c.llm_provider == "anthropic":
        if not c.anthropic_api_key:
            raise RuntimeError("LLM_PROVIDER=anthropic, но ANTHROPIC_API_KEY пуст")
        return clean_with_anthropic(c.anthropic_api_key, c.anthropic_model, address, district)
    return address


def depot(c: Config, geocoder=None):
    if c.depot_lat or c.depot_lon:
        try:
            point = GeoPoint(float(c.depot_lat), float(c.depot_lon), "config", c.depot_address, "verified", 1.0)
        except (ValueError, TypeError):
            raise GeocodingError("invalid_coordinates", "Некорректные координаты депо") from None
        _require_route_geo(c, point, explicit_manual=True)
        return point
    if geocoder is None:
        geocoder = get_geocoder(c)
    point = geocoder.geocode(c.depot_address, "")
    _require_route_geo(c, point)
    return point


def route_geometry(router, coords):
    """Fall back to point-to-point lines when a transient outage only affects
    map geometry; the matrix-derived order, distance and ETA remain intact."""
    try:
        return router.geometry(coords), None
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status not in RETRYABLE_ROUTING_STATUS:
            raise
        detail = f"HTTP {status}"
        failure = "http_error"
    except httpx.TransportError as exc:
        detail = "сетевая ошибка"
        failure = error_reason(exc)

    warning = (
        f"Не удалось получить дорожную геометрию ({detail}); на карте показаны "
        "прямые линии между точками. Порядок и ETA рассчитаны по дорожной матрице."
    )
    log_event("routing.geometry.fallback", stage_code="geometry_error", reason=failure)
    return list(coords), warning


def _append_route_warning(text: str, warning: str | None) -> str:
    return f"{text.rstrip()}\n\n⚠ {warning}\n" if warning else text


def cmd_doctor(args):
    c = Config()
    store = Storage(c.db_path)
    print(f"platform={platform.platform()}")
    print(f"machine={platform.machine()}")
    print(f"python={sys.version.split()[0]}")
    try:
        import ortools
        print(f"ortools={ortools.__version__}")
    except Exception as e:
        print(f"ortools=ERROR {e}")
    print(f"sqlite={store.path} OK")
    print(f"geocoder={c.geocoder} {'configured' if (c.dadata_token or c.geocoder!='dadata') else 'MISSING KEY'}")
    print(f"router={c.router} {'configured' if (c.ors_api_key or c.router!='ors') else 'MISSING KEY'}")
    print(f"llm={c.llm_provider}")
    return 0


def cmd_geocode_depot(args):
    c = Config()
    g = get_geocoder(c)
    d = depot(c, g)
    print(json.dumps({
        "address": d.normalized_address, "lat": d.lat, "lon": d.lon,
        "provider": d.provider, "precision": d.precision, "confidence": d.confidence
    }, ensure_ascii=False, indent=2))


def cmd_pdf_to_xlsx(args):
    output = Path(args.output) if args.output else Path(args.pdf).with_suffix(".xlsx")
    output, rows = convert_pdf_to_xlsx(args.pdf, output, language=args.lang)
    print(f"Готово: {output.resolve()} ({len(rows)} строк)")
    return 0


def cmd_alias(args):
    """Ручное закрепление координаты за адресом (побеждает DaData и Яндекс-сверку)."""
    c = Config()
    store = Storage(c.db_path)
    if args.list:
        rows = store.list_aliases()
        if not rows:
            print("Закреплённых адресов нет")
        for alias, lat, lon, norm, note, upd in rows:
            print(f"{lat:.6f},{lon:.6f}  {alias}" + (f"  — {note}" if note else ""))
        return 0
    if args.delete:
        n = store.delete_alias(args.address, args.district)
        print(f"Удалено: {n}")
        return 0
    if args.lat is None or args.lon is None:
        raise RuntimeError("Нужны --lat и --lon (или --list / --delete)")
    _require_manual(c, args.lat, args.lon)
    store.put_alias(args.address, args.district, args.lat, args.lon,
                    normalized_address=args.normalized or args.address, note=args.note or "")
    print(f"Закреплено: {args.address!r} -> {args.lat:.6f},{args.lon:.6f}")
    return 0


def _resolver_meta(geo) -> dict:
    raw = getattr(geo, "raw", None)
    if not isinstance(raw, dict):
        return {}
    value = raw.get("_resolver")
    return value if isinstance(value, dict) else {}


def _require_manual(c, lat, lon):
    decision = manual_decision(RoutePolicy.from_config(c), lat, lon)
    if not decision.allowed:
        raise GeocodingError(decision.reason_codes[0], "Недопустимая ручная координата")


def _require_route_geo(c, geo, *, explicit_manual=False, requires_review=False, row=None):
    decision = legacy_decision(RoutePolicy.from_config(c), geo, explicit_manual=explicit_manual,
                               requires_review=requires_review)
    if not decision.allowed:
        prefix = f"Строка {row}: " if row is not None else ""
        raise GeocodingError(decision.reason_codes[0], prefix + "Точка не допущена в маршрут")


def _flag_coord(s, note: str, r: dict | None = None) -> None:
    """Единственный сигнал «эту координату стоит проверить»: coord_status + одна
    короткая фраза coord_note. В s.warnings ничего не дублируем, имя адреса не трогаем."""
    s.coord_status = "review"
    s.coord_note = note
    if r is not None:
        r["coord_status"] = "review"
        r["coord_note"] = note
        r["requires_review"] = True
        r["policy_reason_codes"] = ["policy_review_required"]


def _clear_coord_flag(s, r: dict | None = None) -> None:
    """Второй независимый источник подтвердил координату — тихо снимаем пометку."""
    s.coord_status, s.coord_note = "ok", ""
    if r is not None:
        r["coord_status"], r["coord_note"] = "ok", ""
        r["requires_review"] = False


def _cache_matches_geocoder(c, cached, geocoder=None) -> bool:
    if not cached:
        return False
    provider = str(getattr(cached, "provider", ""))
    if c.geocoder == "yandex":
        resolver = _resolver_meta(cached)
        return (provider == "yandex_maps" and resolver.get("primary") is True
                and resolver.get("version") == RESOLVER_VERSION
                and resolver.get("dictionary_version") == getattr(geocoder, "dictionary_version", None)
                and resolver.get("normalizer_version") == NORMALIZER_VERSION)
    if c.geocoder == "dadata":
        resolver = _resolver_meta(cached)
        return provider in {"dadata_suggest", "dadata_clean"} and resolver.get("version") == RESOLVER_VERSION
    return provider == c.geocoder


def _forget_rejected_yandex(store, geo):
    resolver = _resolver_meta(geo)
    if resolver.get("primary") is not True or not resolver.get("query"):
        return
    key = " ".join(resolver["query"].lower().replace("ё", "е").split())
    store.con.execute("DELETE FROM yandex_maps_cache WHERE cache_key=?", (key,))
    store.con.commit()


def _stop_diagnostic(s, source, outcome, extra_reason=None, *, geocoder=None):
    geo = getattr(s, "geo", None)
    resolver = _resolver_meta(geo)
    normalization = resolver.get("normalization")
    if not isinstance(normalization, dict):
        normalization = {}
    is_yandex = isinstance(geocoder, YandexMapsGeocoder)
    if geo is None and is_yandex:
        # Reuse completed normalization evidence; never retry the provider for logs.
        prepared = geocoder._normalizations.get(s.address_raw)
        if prepared is not None:
            normalization = prepared.as_dict()
    # Some pre-existing cache entries have no component-level evidence.
    reasons = reason_codes(resolver.get("reasons", []))
    if geo is not None and not reasons and source != "alias":
        reasons.append("legacy_evidence_unavailable")
    if source:
        reasons.append("alias_hit" if source == "alias" else "final_cache_hit" if source == "cache"
                       else "cache_refresh" if source.endswith(":cache-refresh")
                       else "provider_result" if geo is not None else "provider_attempt")
    status = normalization.get("status")
    if isinstance(status, str):
        reasons.append("normalization_" + status)
    if extra_reason:
        reasons.append(extra_reason)
    if geo is not None and outcome in {"accepted", "review"}:
        confidence = getattr(geo, "confidence", None)
        if isinstance(confidence, (int, float)) and confidence < 0.90:
            reasons.append("low_confidence")
        if geo.precision not in {"exact", "nearest_house", "house", "number", "verified"}:
            reasons.append("coarse_precision")
        if outcome == "review":
            reasons.append("policy_review_required")
    candidates = resolver.get("candidates")
    return safe_fields({
        "source_row": s.source_row, "source": source, "outcome": outcome,
        "provider": getattr(geo, "provider", "yandex" if is_yandex else None),
        "resolver_status": resolver.get("status"),
        "resolver_version": resolver.get("version", RESOLVER_VERSION if geo is None and is_yandex else None),
        "normalizer_version": resolver.get("normalizer_version", NORMALIZER_VERSION if geo is None and is_yandex else None),
        "dictionary_version": resolver.get("dictionary_version", geocoder.dictionary_version if geo is None and is_yandex else None),
        # Current raw-cache policy version, not a claim about a legacy final-cache card.
        "extractor_version": _YANDEX_EXTRACTOR_VERSION if isinstance(geocoder, YandexMapsGeocoder) else None,
        "normalization_status": status,
        "candidate_count": len(candidates) if isinstance(candidates, list) else None,
        "score": resolver.get("score"),
        "confidence": getattr(geo, "confidence", None),
        "precision": getattr(geo, "precision", None),
        "reason_codes": reasons,
    })


def _record_stop(rows, s, source, outcome, reason=None, *, geocoder=None):
    item = _stop_diagnostic(s, source, outcome, reason, geocoder=geocoder)
    if rows is not None:
        rows[s.source_row] = item
    log_event("geocoder.stop.diagnostic", **item)


def geocode_stops(c, stops, store, allow_low_confidence=False, *, geocoder=None, diagnostic_rows=None):
    """Collect provider/diagnostic rows. Review is not authorization for routing.

    allow_low_confidence is a compatibility no-op; _cmd_plan enforces admission
    after the reports have been written.
    """
    g = geocoder if geocoder is not None else get_geocoder(c)
    report = []
    get_alias = getattr(store, "get_alias", None)
    if isinstance(g, YandexMapsGeocoder):
        g.lookup = lambda jobs: _yandex_lookup_cached(c, store, jobs, retry_misses=True)
        pending = [
            (s.address_raw, s.district) for s in stops
            if not (get_alias and get_alias(s.address_raw, s.district))
            and not _cache_matches_geocoder(c, store.get_geocode(s.address_raw, s.district), g)
        ]
        g.prefetch(pending)
    for s in stops:
        source = None
        failure_reason = None
        try:
            log_event("geocoder.stop.started", source_row=s.source_row)
            alias = get_alias(s.address_raw, s.district) if get_alias else None
            cached = store.get_geocode(s.address_raw, s.district)
            cache_valid = _cache_matches_geocoder(c, cached, g)
            if alias is not None:
                s.geo = alias
                source = "alias"
            elif cached and cache_valid:
                s.geo = cached
                source = "cache"
            else:
                source = c.geocoder if not cached else f"{c.geocoder}:cache-refresh"
                try:
                    s.geo = g.geocode(s.address_raw, s.district)
                except Exception as first:
                    fallback = None
                    if c.geocoder != "yandex" and getattr(c, "yandex_crosscheck", False):
                        fallback = _yandex_geopoint(c, store, s.address_raw)
                    if fallback is not None:
                        s.geo = fallback
                        _flag_coord(s, "Координата с Яндекс Карт (адреса нет в базе DaData) — проверьте на карте.")
                        source = "yandex_fallback"
                    elif c.llm_provider == "none":
                        raise RuntimeError(f"Строка {s.source_row}, адрес {_yandex_query(s.address_raw)!r}: {first}") from first
                    else:
                        cleaned = maybe_llm_clean(c, s.address_raw, s.district)
                        s.geo = g.geocode(cleaned, s.district)
                        s.warnings.append("Адрес потребовал LLM-нормализацию")
                        source = f"{c.geocoder}+{c.llm_provider}"

            resolver = _resolver_meta(s.geo)
            resolver_status = resolver.get("status")
            decision = legacy_decision(RoutePolicy.from_config(c), s.geo,
                                       explicit_manual=source == "alias",
                                       requires_review=(getattr(s, "coord_status", "ok") == "review"
                                                        or "+" in source))
            if decision.status == "rejected":
                failure_reason = decision.reason_codes[0]
                _forget_rejected_yandex(store, s.geo)
                if failure_reason == "strong_mismatch":
                    # Keep provider evidence in the private CLI exception only;
                    # user_error and structured logs deliberately redact the text.
                    title = resolver.get("yandex_title")
                    detail = f" Найдено: {title[:1024]!r}." if isinstance(title, str) and title else ""
                    raise RuntimeError(f"Строка {s.source_row}: найденный адрес сильно расходится с исходным.{detail}")
                if failure_reason == "outside_expected_area":
                    raise RuntimeError(f"Строка {s.source_row}: геокодер вернул точку вне СПб/Ленобласти")
                raise GeocodingError(failure_reason, f"Строка {s.source_row}: недопустимая точка")

            outside_expected_area = False
            house_level = s.geo.precision in {"exact", "nearest_house", "house", "number", "verified"}
            coarse = not house_level
            requires_review = decision.status == "review"
            if requires_review and getattr(s, "coord_status", "ok") != "review":
                if coarse:
                    level = {"street": "улицы", "settlement": "посёлка",
                             "city": "города"}.get(s.geo.precision, "района")
                    _flag_coord(s, f"Адрес найден только до {level} — проверьте номер дома на карте.")
                else:
                    _flag_coord(s, "Дом не подтверждён — проверьте на карте.")

            # Cache only after all blocking validation has passed. This prevents a failed
            # route build from poisoning subsequent runs with the rejected coordinate.
            if not cache_valid and source != "alias" and "+" not in source:
                store.put_geocode(s.address_raw, s.district, s.geo)

            log_event("geocoder.stop.completed", source_row=s.source_row, source=source,
                      precision=s.geo.precision, confidence=s.geo.confidence, resolver_status=resolver_status)

            provider = str(getattr(s.geo, "provider", ""))
            report.append({
                "row": s.source_row, "order_no": s.order_no, "raw": s.address_raw,
                "normalized": s.geo.normalized_address, "lat": s.geo.lat, "lon": s.geo.lon,
                "precision": s.geo.precision, "confidence": s.geo.confidence, "source": source,
                "requires_review": requires_review,
                "policy_reason_codes": list(decision.reason_codes),
                "outside_expected_area": outside_expected_area,
                "resolver_status": resolver_status,
                "resolver_version": resolver.get("version"),
                "dictionary_version": resolver.get("dictionary_version"),
                "normalization": resolver.get("normalization"),
                "resolver_score": resolver.get("score"),
                "resolver_reasons": resolver.get("reasons", []),
                "resolver_query": resolver.get("query"),
                "resolver_candidates": resolver.get("candidates", []),
                "dadata_lat": s.geo.lat if provider.startswith("dadata") else None,
                "dadata_lon": s.geo.lon if provider.startswith("dadata") else None,
                "yandex_lat": s.geo.lat if provider == "yandex_maps" else None,
                "yandex_lon": s.geo.lon if provider == "yandex_maps" else None, "delta_m": None,
                "coord_source": (source if source in {"yandex_fallback", "alias"}
                                 else "yandex" if c.geocoder == "yandex" else c.geocoder),
                "coord_status": getattr(s, "coord_status", "ok"), "coord_note": getattr(s, "coord_note", ""),
            })
        except Exception as exc:
            reason = failure_reason or error_reason(exc)
            outcome = ("rejected" if failure_reason else "not_found" if reason == "not_found"
                       else "technical_error")
            _record_stop(diagnostic_rows, s, source, outcome, reason, geocoder=g)
            raise
        else:
            _record_stop(diagnostic_rows, s, source, "review" if requires_review else "accepted",
                         geocoder=g)

    if c.geocoder != "yandex" and getattr(c, "yandex_crosscheck", False):
        _yandex_crosscheck(c, stops, report, store)
        if diagnostic_rows is not None:
            for s, row in zip(stops, report):
                _record_stop(diagnostic_rows, s, row["source"],
                             "review" if row["requires_review"] else "accepted", geocoder=g)
    return report


_YANDEX_EXTRACTOR_VERSION = 3

_YANDEX_CACHE_SCHEMA = """CREATE TABLE IF NOT EXISTS yandex_maps_cache (
  cache_key TEXT PRIMARY KEY, lat REAL, lon REAL, title TEXT, subtitle TEXT,
  url TEXT, is_house INTEGER, found INTEGER NOT NULL,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  extractor_version INTEGER NOT NULL DEFAULT 0);"""


def _ensure_yandex_cache_schema(store) -> None:
    """Create the current raw-cache schema and add versioning to older schemas.

    A missing version is deliberately migrated as 0. Existing successful rows
    then remain available for diagnostics, but are refreshed before reuse.
    """
    con = store.con
    # Storage may already have committed user changes before this lookup. Match
    # the old executescript boundary, then serialize first-time DDL and inspect
    # the schema only after acquiring SQLite's write reservation.
    if con.in_transaction:
        con.commit()
    con.execute("BEGIN IMMEDIATE")
    try:
        con.execute(_YANDEX_CACHE_SCHEMA)
        columns = {row[1] for row in con.execute("PRAGMA table_info(yandex_maps_cache)")}
        if "extractor_version" not in columns:
            con.execute(
                "ALTER TABLE yandex_maps_cache ADD COLUMN extractor_version INTEGER NOT NULL DEFAULT 0"
            )
        con.commit()
    except BaseException:
        con.rollback()
        raise


def _yandex_query(raw: str) -> str:
    """Строка для поиска на Яндекс Картах из сырого адреса Excel (без квартиры)."""
    import re

    from .geocode import strip_apartment
    q = strip_apartment(raw or "")
    q = re.sub(r"^\s*г\s+", "", q)
    return q


def _yandex_lookup_cached(c, store, jobs, retry_misses=False):
    """jobs: [(key, query, (near_lat, near_lon))] -> {key: YResult|None}. Кэш в SQLite."""
    from . import yandex_maps as ym
    _ensure_yandex_cache_schema(store)
    result, todo = {}, []
    for key, query, near in jobs:
        ck = " ".join(query.lower().replace("ё", "е").split())
        row = store.con.execute(
            "SELECT lat,lon,title,subtitle,url,is_house,found,extractor_version "
            "FROM yandex_maps_cache WHERE cache_key=?",
            (ck,)).fetchone()
        if (row is None or row[7] != _YANDEX_EXTRACTOR_VERSION
                or (retry_misses and not row[6])):
            todo.append((key, query, near, ck))
            reason = ("raw_cache_miss" if row is None else "raw_cache_stale"
                      if row[7] != _YANDEX_EXTRACTOR_VERSION else "raw_cache_retry_miss")
            log_event("geocoder.cache.miss", reason=reason, extractor_version=_YANDEX_EXTRACTOR_VERSION)
        elif not row[6]:
            result[key] = None
            log_event("geocoder.cache.hit", reason="raw_cache_hit", found=False,
                      extractor_version=_YANDEX_EXTRACTOR_VERSION)
        else:
            result[key] = ym.YResult(row[0], row[1], row[2] or "", row[3] or "", row[4] or "", bool(row[5]))
            log_event("geocoder.cache.hit", reason="raw_cache_hit", found=True,
                      extractor_version=_YANDEX_EXTRACTOR_VERSION)
    if todo:
        fresh = ym.lookup_batch([(k, q, n) for k, q, n, _ in todo])
        for key, query, near, ck in todo:
            r = fresh.get(key)
            if isinstance(r, GeocodingError):
                # A transport/extraction failure says nothing about address existence.
                result[key] = r
                continue
            if r is None:
                store.con.execute(
                    "INSERT INTO yandex_maps_cache(cache_key,found,extractor_version) VALUES(?,0,?) "
                    "ON CONFLICT(cache_key) DO UPDATE SET found=0,extractor_version=excluded.extractor_version,"
                    "updated_at=CURRENT_TIMESTAMP", (ck, _YANDEX_EXTRACTOR_VERSION))
            else:
                store.con.execute(
                    "INSERT INTO yandex_maps_cache(cache_key,lat,lon,title,subtitle,url,is_house,found,extractor_version) "
                    "VALUES(?,?,?,?,?,?,?,1,?) ON CONFLICT(cache_key) DO UPDATE SET lat=excluded.lat,"
                    "lon=excluded.lon,title=excluded.title,subtitle=excluded.subtitle,url=excluded.url,"
                    "is_house=excluded.is_house,found=1,extractor_version=excluded.extractor_version,"
                    "updated_at=CURRENT_TIMESTAMP",
                    (ck, r.lat, r.lon, r.title, r.subtitle, r.url, int(r.is_house), _YANDEX_EXTRACTOR_VERSION))
            result[key] = r
        store.con.commit()
    return result


def _yandex_geopoint(c, store, address):
    """Координата от Яндекс Карт как основной источник — когда DaData вообще не нашла адрес."""
    from . import yandex_maps as ym
    try:
        found = _yandex_lookup_cached(c, store, [("x", _yandex_query(address), None)])
    except ym.Unavailable:
        return None
    y = found.get("x")
    if not isinstance(y, ym.YResult) or not y.is_house:
        return None
    if RoutePolicy.from_config(c).coordinate_reason(y.lat, y.lon):
        return None
    if ym._match_score(address, y.title, y.subtitle) < 0.55:
        return None  # Яндекс нашёл не тот адрес (улица/дом не совпали)
    return GeoPoint(
        lat=y.lat, lon=y.lon, provider="yandex_maps",
        normalized_address=address,          # адрес — как в таблице, без DOM-мусора Яндекса
        precision="house", confidence=0.85, provider_ref=None,
        raw={"_resolver": {"status": "review", "source": "yandex_maps", "yandex_title": y.title}},
    )


def _yandex_crosscheck(c, stops, report, store):
    """Второй источник координат — Яндекс Карты через headless-браузер.

    Для каждой точки: расхождение с DaData считается по haversine. Если оно больше
    порога и Яндекс дал дом — координаты берутся с Яндекса (он в этой задаче точнее),
    точка помечается на сверку, но маршрут всё равно строится.
    """
    from . import yandex_maps as ym
    from .navlinks import haversine_m

    jobs = [(str(s.source_row), _yandex_query(s.address_raw), (s.geo.lat, s.geo.lon))
            for s, r in zip(stops, report) if r.get("coord_source") == "dadata"]
    if not jobs:
        return
    try:
        found = _yandex_lookup_cached(c, store, jobs)
    except ym.Unavailable as e:
        log_event("geocoder.crosscheck.unavailable", reason=error_reason(e))
        return

    warn_m = c.yandex_xcheck_warn_m
    for s, r in zip(stops, report):
        if r.get("coord_source") != "dadata":
            continue  # координата уже от Яндекса (fallback) — сверять не с чем
        y = found.get(str(s.source_row))
        if not isinstance(y, ym.YResult):
            continue  # второй источник промолчал — координата DaData как была
        if RoutePolicy.from_config(c).coordinate_reason(y.lat, y.lon):
            _flag_coord(s, "Координата ненадёжна — проверьте адрес на карте.", r)
            continue
        delta = haversine_m((s.geo.lat, s.geo.lon), (y.lat, y.lon))
        r["yandex_lat"], r["yandex_lon"], r["delta_m"] = round(y.lat, 6), round(y.lon, 6), round(delta, 1)
        if delta <= warn_m:
            # Proximity alone cannot establish missing address components.
            continue
        y_matches = ym._match_score(s.address_raw, y.title, y.subtitle) >= 0.55
        if not y.is_house or not y_matches:
            # Яндекс расходится, но его результат сам сомнителен (не дом или другая
            # улица) — координату DaData не трогаем, просто помечаем на сверку.
            _flag_coord(s, "Источники расходятся — проверьте адрес на карте.", r)
            continue
        # Яндекс дал тот же адрес с другой координатой — доверяем ему, помечаем на сверку.
        s.geo.lat, s.geo.lon = y.lat, y.lon
        r["lat"], r["lon"], r["coord_source"] = y.lat, y.lon, "yandex_crosscheck"
        _flag_coord(s, "Координата с Яндекс Карт — проверьте адрес на карте.", r)
        log_event("geocoder.crosscheck.selected", source_row=s.source_row, source="yandex_crosscheck")


def cmd_plan(args):
    with log_context(**correlation()):
        return _cmd_plan(args)


def _cmd_plan(args):
    c = Config()
    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    safe_path = out / "geocoding-diagnostics.json"
    diagnostic_rows = {}
    store = None
    try:
        try:
            with stage("parse", file_type=Path(args.xlsx).suffix.lower()):
                try:
                    stops = read_table(args.xlsx, c.default_service_min)
                except ValueError as exc:
                    raise TableError(str(exc)) from exc
                diagnostic_rows = {s.source_row: {"source_row": s.source_row,
                                   "outcome": "not_attempted", "reason_codes": ["not_attempted"]}
                                   for s in stops}
                log_event("table.parsed", stop_count=len(stops))
            with stage("geocode", provider=c.geocoder):
                store = Storage(c.db_path)
                owner = getattr(args, "alias_owner", None)
                if owner is not None:
                    store.alias_owner = owner
                g = get_geocoder(c)
                report = geocode_stops(c, stops, store, allow_low_confidence=args.allow_low_confidence,
                                       geocoder=g, diagnostic_rows=diagnostic_rows)
        except Exception:
            # Preserve the original exception if saving a failed attempt also fails.
            try:
                write_diagnostic_report(safe_path, diagnostic_rows.values(), complete=False)
            except Exception:
                log_event("diagnostics.report.failed", level=40, exc_info=True, stage_code="diagnostics_error")
            raise
        with stage("diagnostics"):
            write_diagnostic_report(safe_path, diagnostic_rows.values(), complete=True)
            # Original private report remains compatible with V1 consumers.
            write_private_json(out/"geocoding-report.json", report)
        # A diagnostic review is not route permission, irrespective of the old flag.
        with stage("geocode", provider=c.geocoder):
            if len(stops) != len(report) or any(s.source_row != row["row"] for s, row in zip(stops, report)):
                raise GeocodingError("policy_unavailable_result", "Неполный отчёт геокодирования")
            for s, row in zip(stops, report):
                _require_route_geo(c, s.geo, explicit_manual=row["source"] == "alias",
                                   requires_review=row["requires_review"], row=s.source_row)
        # Yandex depot lookup still needs the same open cache connection.
        with stage("depot", provider=c.geocoder):
            d = depot(c, g)
    finally:
        if store is not None:
            store.con.close()
    coords = [(d.lat,d.lon)] + [(s.geo.lat,s.geo.lon) for s in stops]
    with stage("routing_matrix", provider=c.router, point_count=len(coords)):
        router = get_router(c)
        durations, distances = router.matrix(coords)
    with stage("optimization", stop_count=len(stops)):
        sol = solve_single_vehicle(
            stops, durations, distances, minutes(args.depart),
            end_mode=args.end, time_limit_sec=c.solver_time_limit_sec
        )
        log_event("solver.completed", feasible=sol.feasible)

    if not sol.feasible:
        log_event("solver.infeasible", level=40, stage_code="solver_error", reason="solver_infeasible")
        (out/"route.json").write_text(json.dumps({"feasible":False,"warnings":sol.warnings}, ensure_ascii=False, indent=2), encoding="utf-8")
        raise RuntimeError("Solver не нашёл допустимый маршрут. См. route.json")

    ordered_stops = [stops[v.stop_index] for v in sol.visits]
    route_coords = [(d.lat,d.lon)] + [(s.geo.lat,s.geo.lon) for s in ordered_stops]
    if args.end == "depot":
        route_coords.append((d.lat,d.lon))
    with stage("routing_geometry", provider=c.router):
        geometry, geometry_warning = route_geometry(router, route_coords)

    text = itinerary_text(args.date, stops, sol, d.normalized_address, minutes(args.depart), args.end)
    text = _append_route_warning(text, geometry_warning)
    (out/"itinerary.txt").write_text(text, encoding="utf-8")
    route_data = route_json(stops, sol, geometry)
    if geometry_warning:
        route_data["warnings"].append(geometry_warning)
    (out/"route.json").write_text(json.dumps(route_data, ensure_ascii=False, indent=2), encoding="utf-8")

    markers = [(s.geo.lat,s.geo.lon,s.operation.value) for s in ordered_stops]
    with stage("render_map"):
        render_map(out/"route.png", (d.lat,d.lon), markers, geometry, c.tile_url, c.tile_user_agent)

    log_event("route.artifacts.saved", stop_count=len(stops))
    if not getattr(args, "quiet", False):
        print(text)
        print(f"\nГотово: {out.resolve()}")
    return 0


# --- ручное редактирование готового маршрута (веб-интерфейс) ---------------------

def _stop_from_json(d: dict, default_service_min: int) -> Stop:
    """Восстановить Stop из объекта visit.stop в route.json (без повторного геокодирования)."""
    win = None
    if d.get("window"):
        try:
            win = parse_window(d["window"])
        except Exception:
            win = None
    s = Stop(
        source_row=int(d.get("source_row") or 0),
        operation=Operation(d.get("operation") or "delivery"),
        order_no=int(d.get("order_no") or 0),
        phone=normalize_phone(d.get("phone") or ""),
        district=d.get("district") or "",
        address_raw=d.get("address_raw") or "",
        access=d.get("access") or "",
        window=win,
        payment=Payment(raw=d.get("payment") or ""),
        comment=d.get("comment") or "",
        service_min=int(d.get("service_min") or default_service_min),
    )
    s.coord_status = d.get("coord_status") or "ok"
    s.coord_note = d.get("coord_note") or ""
    s.geo = GeoPoint(
        lat=float(d["lat"]), lon=float(d["lon"]),
        provider=d.get("geocoder") or "cache",
        normalized_address=d.get("address_normalized") or d.get("address_raw") or "",
        precision=d.get("geocode_precision") or "unknown",
        confidence=float(d.get("geocode_confidence") or 0.0),
    )
    return s


def recompute_route(c: Config, folder: Path, order_rows: list[int],
                    deleted_rows: set[int], coord_overrides: dict[int, tuple[float, float]],
                    store: Storage | None = None, *, pin_scope: str = "route",
                    expected_version: int | None = None) -> dict:
    """Recalculate a route under its lock; default coordinates are run-local."""
    with route_lock(folder):
        return _recompute_locked(c, folder, order_rows, deleted_rows, coord_overrides,
                                 store, pin_scope, expected_version)


def _recompute_locked(c, folder, order_rows, deleted_rows, coord_overrides,
                      store, pin_scope, expected_version):
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    route = json.loads((folder / "route.json").read_text(encoding="utf-8"))
    check_version(route, expected_version)
    by_row = stops_by_row(route)
    all_rows = set(by_row)
    kept = set(order_rows)
    if (not order_rows or any(type(row) is not int for row in
            [*order_rows, *deleted_rows, *coord_overrides])
            or len(kept) != len(order_rows) or kept & deleted_rows
            or kept | deleted_rows != all_rows or not set(coord_overrides) <= kept):
        raise ValueError("Invalid stop order, deletion or coordinate identity")
    if pin_scope not in ("route", "personal", "global"):
        raise ValueError("Invalid pin scope")
    if pin_scope != "route" and (not coord_overrides or store is None):
        raise ValueError("Pinning requires coordinates and storage")
    if pin_scope == "personal" and not store.alias_owner:
        raise ValueError("Personal pin requires authenticated owner")

    ordered = [_stop_from_json(by_row[r], c.default_service_min) for r in order_rows]
    pins = {}
    for stop in ordered:
        if stop.source_row in coord_overrides:
            lat, lon = coord_overrides[stop.source_row]
            _require_manual(c, lat, lon)
            if pin_scope != "route":
                key = store.key(stop.address_raw, stop.district)
                if key in pins and pins[key][1:] != (lat, lon):
                    raise ValueError("Conflicting coordinates for the same pin")
                pins[key] = (stop, lat, lon)
            stop.geo.lat, stop.geo.lon = lat, lon
            stop.geo.provider, stop.geo.precision, stop.geo.confidence = "manual", "verified", 1.0
            _clear_coord_flag(stop)
        else:
            _require_route_geo(c, stop.geo, explicit_manual=stop.geo.provider in ("alias", "manual"),
                               requires_review=stop.coord_status != "ok", row=stop.source_row)

    end_mode = meta.get("end", "depot")
    depart_min = minutes(meta.get("depart", "10:00"))
    d = depot(c, get_geocoder(c))
    pts = [(d.lat, d.lon)] + [(s.geo.lat, s.geo.lon) for s in ordered]
    if end_mode == "depot":
        pts.append((d.lat, d.lon))

    router = get_router(c)
    durations, distances = router.matrix(pts)
    n = len(ordered)
    leg_dur = [durations[k][k + 1] for k in range(n)]
    leg_dist = [distances[k][k + 1] for k in range(n)]
    return_leg = (durations[n][n + 1], distances[n][n + 1]) if end_mode == "depot" else None
    sol = sequence_route(ordered, leg_dur, leg_dist, depart_min, end_mode, return_leg)
    geometry, geometry_warning = route_geometry(router, pts)
    if not sol.feasible:
        raise RuntimeError("Manual route is infeasible")

    text = itinerary_text(meta.get("date", ""), ordered, sol, d.normalized_address, depart_min, end_mode)
    text = _append_route_warning(text, geometry_warning)
    rj = route_json(ordered, sol, geometry)
    if geometry_warning:
        rj["warnings"].append(geometry_warning)
    rj["manually_edited"] = True
    rj["edit_version"] = route_version(route) + 1
    state = done_state(route, by_row)
    rj["edit_done"] = state
    for visit in rj["visits"]:
        stop = visit["stop"]
        if state.get(str(stop["source_row"])):
            stop["done"] = True

    # Render and serialize every artifact before touching either live files or DB.
    with tempfile.TemporaryDirectory(prefix=".edit-stage-", dir=folder) as directory:
        work = Path(directory)
        staged = {}
        if not (folder / "route.original.json").exists():
            for name in ("route.json", "itinerary.txt", "route.png"):
                src = folder / name
                if src.exists():
                    backup_name = f"{src.stem}.original{src.suffix}"
                    shutil.copy2(src, work / backup_name)
                    staged[backup_name] = work / backup_name
        (work / "itinerary.txt").write_text(text, encoding="utf-8")
        markers = [(s.geo.lat, s.geo.lon, s.operation.value) for s in ordered]
        render_map(work / "route.png", (d.lat, d.lon), markers, geometry, c.tile_url, c.tile_user_agent)
        write_json(work / "route.json", rj)
        staged.update({name: work / name for name in ("itinerary.txt", "route.png", "route.json")})
        if any(not path.is_file() for path in staged.values()):
            raise RuntimeError("Incomplete staged route")
        if pins:
            if store.con.in_transaction:
                raise RuntimeError("Unexpected pending alias transaction")
            try:
                store.con.execute("BEGIN IMMEDIATE")
                for stop, lat, lon in pins.values():
                    store.stage_alias(stop.address_raw, stop.district, lat, lon,
                                      normalized_address=stop.geo.normalized_address,
                                      note="Исправлено вручную на карте", scope=pin_scope)
                with publish_artifacts(folder, staged):
                    store.con.commit()
            except BaseException:
                store.con.rollback()
                raise
        else:
            with publish_artifacts(folder, staged):
                pass
    return rj


def restore_route(folder: Path, *, expected_version: int | None = None) -> bool:
    """Restore the initial structure, preserving completion and explicit pins."""
    with route_lock(folder):
        current = json.loads((folder / "route.json").read_text(encoding="utf-8"))
        check_version(current, expected_version)
        original = folder / "route.original.json"
        if not original.exists():
            return False
        state = done_state(current, stops_by_row(current))
        route = json.loads(original.read_text(encoding="utf-8"))
        for row, stop in stops_by_row(route).items():
            if str(row) in state:
                stop["done"] = state[str(row)]
        route.pop("manually_edited", None)
        route["edit_version"] = route_version(current) + 1
        route["edit_done"] = state
        with tempfile.TemporaryDirectory(prefix=".edit-stage-", dir=folder) as directory:
            work = Path(directory)
            staged = {}
            for name in ("itinerary.txt", "route.png"):
                target = folder / name
                backup = folder / f"{target.stem}.original{target.suffix}"
                if backup.exists():
                    shutil.copy2(backup, work / name)
                    staged[name] = work / name
                    staged[backup.name] = None
                else:
                    staged[name] = None
            write_json(work / "route.json", route)
            staged["route.json"] = work / "route.json"
            staged[original.name] = None
            with publish_artifacts(folder, staged):
                pass
        return True


def cmd_dictionary(args):
    from . import fns_update
    from .geocode import normalize_address_input
    directory = args.root if args.root is not None else Config().address_dictionary_dir
    if not directory:
        raise ValueError("Задайте ADDRESS_DICTIONARY_DIR или --root")
    root = Path(directory)
    if args.dictionary_action == "update":
        result = fns_update.update(root, source=args.archive, version=args.version)
    elif args.dictionary_action == "rollback":
        result = fns_update.rollback(root)
    elif args.dictionary_action == "normalize":
        snapshot = AddressDictionary.open_current(root)
        if snapshot is None:
            raise ValueError("Справочник ещё не загружен: dictionary update")
        result = snapshot.normalize(normalize_address_input(args.address)).as_dict()
    else:
        result = fns_update.status(root)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def build_parser():
    p = argparse.ArgumentParser(prog="courier-route")
    sub = p.add_subparsers(dest="cmd", required=True)
    dictionary = sub.add_parser("dictionary", help="Адресный справочник ФНС: загрузка, статус, откат")
    actions = dictionary.add_subparsers(dest="dictionary_action", required=True)
    for action in ("update", "status", "rollback", "normalize"):
        command = actions.add_parser(action)
        command.add_argument("--root", help="Каталог версий (по умолчанию ADDRESS_DICTIONARY_DIR)")
        command.set_defaults(func=cmd_dictionary)
        if action == "update":
            command.add_argument("--archive", help="Локальная полная выгрузка ГАР ZIP вместо сети")
            command.add_argument("--version", help="Версия локальной выгрузки")
        elif action == "normalize":
            command.add_argument("address")
    d = sub.add_parser("doctor", help="Проверить окружение")
    d.set_defaults(func=cmd_doctor)
    gd = sub.add_parser("geocode-depot", help="Геокодировать фиксированную базу")
    gd.set_defaults(func=cmd_geocode_depot)
    pdf = sub.add_parser("pdf-to-xlsx", help="Конвертировать маршрутный PDF в XLSX без заголовка")
    pdf.add_argument("pdf", help="Маршрутный PDF партнёра")
    pdf.add_argument("output", nargs="?", help="Выходной XLSX (по умолчанию рядом с PDF)")
    pdf.add_argument("--lang", default="rus+eng", help="Языки Tesseract (по умолчанию rus+eng)")
    pdf.set_defaults(func=cmd_pdf_to_xlsx)
    al = sub.add_parser("alias", help="Закрепить координату за адресом вручную")
    al.add_argument("address", nargs="?", default="")
    al.add_argument("--district", default="")
    al.add_argument("--lat", type=float)
    al.add_argument("--lon", type=float)
    al.add_argument("--normalized", default="", help="как показывать адрес (по умолчанию — как в аргументе)")
    al.add_argument("--note", default="")
    al.add_argument("--list", action="store_true", help="показать все закрепления")
    al.add_argument("--delete", action="store_true", help="удалить закрепление для address")
    al.set_defaults(func=cmd_alias)
    plan = sub.add_parser("plan", help="Построить маршрут из XLSX/CSV/PDF")
    plan.add_argument("xlsx", help="Маршрутный лист .xlsx, .csv или .pdf")
    plan.add_argument("--date", required=True)
    plan.add_argument("--depart", default=os.getenv("DEPART_TIME","10:00"))
    plan.add_argument("--end", choices=["depot","open"], default=os.getenv("END_MODE","depot"))
    plan.add_argument("--output", required=True)
    plan.add_argument(
        "--allow-low-confidence", action="store_true",
        help="Устаревший флаг (не влияет на допуск координат)",
    )
    plan.set_defaults(func=cmd_plan)
    return p


def main():
    configure_logging()
    args = build_parser().parse_args()
    ids = correlation()
    with log_context(**ids):
        try:
            return args.func(args) or 0
        except KeyboardInterrupt:
            return 130
        except Exception as exc:
            log_event("cli.failed", level=40, exc_info=True, reason=error_reason(exc))
            print(f"ERROR: операция не выполнена. Номер ошибки: {ids['request_id']}", file=sys.stderr)
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
