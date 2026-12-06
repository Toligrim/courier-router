"""Private address review, non-mutating previews and explicit run-local actions.

Legacy candidate evidence is not a structured DecisionContext. Only the
server-side draft worker authorizes and persists a correction.
"""
from __future__ import annotations

import html
import re
from collections import Counter

from . import draft_review
from .diagnostics import reason_codes
from .geocode import strip_apartment
from .review_map import HEIGHT, WIDTH, WORLD, build_review_map
from .route_policy import RoutePolicy, manual_decision

LABELS = {
    "parsed": "Импорт завершён", "geocoding": "Проверка адресов не завершена",
    "needs_review": "Требуется проверка адресов", "ready": "Готов к расчёту",
    "routing": "Расчёт не завершён", "completed": "Готовый маршрут",
    "failed": "Ошибка", "pending": "Не проверен", "accepted": "Допущен",
    "review": "Нужно подтверждение", "rejected": "Адрес отклонён",
    "not_found": "Не найден", "technical_error": "Ошибка поиска",
}
RETRY_ROWS = frozenset({"pending", "not_found", "technical_error"})
PREPARE_ROWS = frozenset({"review", "rejected", "not_found", "technical_error"})
MAX_CANDIDATES = 12
MAX_ADDRESS = draft_review.MAX_ADDRESS

_REASON_GROUPS = (
    ({"city_mismatch", "region_mismatch", "locality_mismatch", "prefix_locality_tokens_missing",
      "locality_tokens_missing"}, "Не совпадает населённый пункт или регион."),
    ({"street_mismatch", "street_conflict"}, "Найдена другая улица."),
    ({"house_mismatch", "block_mismatch", "structure_mismatch", "litera_mismatch"},
     "Не совпадает дом, корпус, строение или литера."),
    ({"house_missing", "block_missing", "structure_missing", "litera_missing",
      "house_letter_diff", "candidate_not_house", "coarse_precision"},
     "Дом или его детали не подтверждены."),
    ({"administrative_tokens_missing", "street_tokens_incomplete"},
     "В ответе отсутствует часть адреса."),
    ({"strong_mismatch", "low_match_score", "v2_search_request_conflict",
      "v2_search_all_rejected"}, "Найденный объект противоречит исходному адресу."),
    ({"outside_expected_area"}, "Точка вне разрешённой зоны доставки."),
    ({"invalid_coordinates", "coordinates_missing"}, "Нет допустимых координат."),
    ({"not_found"}, "По этому запросу объект не найден."),
    ({"timeout"}, "Сервис поиска не ответил вовремя. Повторите поиск позже."),
    ({"unavailable", "http_error", "transport_error", "technical_error",
      "geocode_error", "internal_error"}, "Сервис поиска временно недоступен или произошёл технический сбой."),
    ({"blocked"}, "Сервис поиска ограничил доступ. Повторите позже."),
    ({"extraction"}, "Не удалось надёжно прочитать результат поиска."),
    ({"v2_search_incomplete", "policy_search_incomplete", "v2_search_ambiguous",
      "v2_search_no_verified"}, "Поиск не завершён или есть неоднозначные варианты."),
    ({"v2_search_unsafe_query", "v2_request_unresolved", "v2_candidate_unresolved",
      "normalization_ambiguous", "normalization_unparsed"},
     "Не удалось однозначно разобрать адрес."),
    ({"policy_review_required", "low_confidence", "candidate_score_below_verified",
      "policy_invalid_confidence"}, "Недостаточно данных для автоматического допуска."),
    ({"policy_manual_point"}, "Ручная точка допущена для этого маршрута; адрес не проверен."),
    ({"policy_stale_confirmation"}, "Изменился контекст проверки. Нужен новый импорт."),
    ({"parse_error"}, "Не удалось разобрать весь маршрутный лист."),
    ({"matrix_error", "solver_error", "solver_infeasible", "geometry_error", "render_error"},
     "Не удалось завершить расчёт маршрута."),
)
_FIELDS = {
    "region": "регион", "district_admin": "административный район",
    "settlement": "населённый пункт", "street": "улица", "house": "дом",
    "block": "корпус", "building": "строение", "litera": "литера",
    "parent_localities": "родительский населённый пункт",
    "microdistrict": "микрорайон", "territory": "территория",
    "snt": "СНТ", "areas": "дополнительная территория",
}
_STATUS_REASON = {
    "accepted": "Точка допущена действующей серверной политикой.",
    "review": "Достоверность адреса недостаточна для расчёта.",
    "rejected": "Точка отклонена. Использовать её в маршруте нельзя.",
    "not_found": "Результат не найден. Можно повторить поиск.",
    "technical_error": "Поиск не завершился успешно. Можно повторить поиск.",
    "pending": "Поиск ещё не выполнялся.",
    "failed": "Операция не завершена. Проверьте состояние черновика.",
}

CSS = """
.review-page, .review-page * { min-width: 0; overflow-wrap: anywhere; }
.review-page h1, .review-page h2 { margin-top: 16px; }
.review-sr { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0,0,0,0); white-space: nowrap; border: 0; }
.review-counts { display: grid; grid-template-columns: repeat(3, minmax(0,1fr)); gap: 8px; margin: 12px 0; }
.review-count { border: 1px solid var(--line); background: var(--surface-2); padding: 10px; border-radius: 12px; }
.review-count strong { display: block; font-size: 21px; }
.review-list { list-style: none; padding: 0; margin: 0; display: grid; gap: 10px; grid-template-columns: repeat(2,minmax(0,1fr)); }
.review-row, .review-candidate { border: 1px solid var(--line); border-radius: 12px; padding: 12px; background: var(--surface-2); }
.review-row h3, .review-candidate h3 { margin: 0 0 6px; font-size: 15px; }
.review-row p, .review-candidate p { margin: 6px 0; }
.review-badge { display: inline-block; padding: 4px 8px; border-radius: 8px; font-weight: 680; margin-bottom: 6px; background: var(--surface-3); }
.review-badge.accepted { color: var(--ok); background: var(--ok-soft); }
.review-badge.review, .review-badge.not_found, .review-badge.technical_error { color: var(--warn); background: var(--warn-soft); }
.review-badge.rejected { color: var(--danger); background: var(--danger-soft); }
.review-warning { border-left: 3px solid var(--warn); background: var(--warn-soft); color: var(--ink); padding: 12px; border-radius: 8px; }
.review-page form { margin: 10px 0; }
.review-page .btn { max-width: 100%; min-height: 44px; white-space: normal; }
.review-page summary { display: list-item; min-height: 44px; padding: 10px 0; cursor: pointer; }
.review-page summary:focus-visible, .review-page input:focus-visible { outline: 3px solid var(--focus); outline-offset: 2px; }
.review-address { white-space: pre-wrap; }
.review-forms { display: grid; gap: 12px; grid-template-columns: repeat(2,minmax(0,1fr)); }
.review-form { border: 1px solid var(--line); border-radius: 12px; padding: 12px; }
.review-form .field { margin-bottom: 8px; }
.review-coords { display: grid; grid-template-columns: repeat(2,minmax(0,1fr)); gap: 8px; }
.review-map { max-width: 640px; margin: 12px 0; }
.review-map svg { display: block; width: 100%; height: auto; border: 1px solid var(--line); border-radius: 10px; background: var(--surface-2); }
.review-map svg[data-pick="yes"] { cursor: crosshair; touch-action: manipulation; }
.review-map-grid { stroke: var(--line); stroke-width: 1; }
.review-map-text { fill: var(--ink); font-size: 14px; }
.review-map-pin { fill: #b45309; stroke: white; stroke-width: 2; }
.review-map-pin.accepted { fill: #18794a; }
.review-map-pin.rejected { fill: #c53131; }
.review-map-proposed { fill: #2563eb; stroke: white; stroke-width: 2; }
.review-page .review-map figcaption { margin-top: 6px; font-size: 13px; }
.review-page details { margin-top: 10px; }
.review-page .review-delete { margin-top: 20px; border-top: 1px solid var(--line); }
@media (max-width: 640px) {
  .review-page { padding: 14px; }
  .review-counts { grid-template-columns: repeat(2,minmax(0,1fr)); }
  .review-list, .review-forms { grid-template-columns: minmax(0,1fr); }
  .review-page .btn { width: 100%; }
}
@media (max-width: 360px) {
  .review-page { padding: 12px; }
  .review-coords { grid-template-columns: minmax(0,1fr); }
}
"""

# No fetch, external dependencies, storage or implicit submission. The
# browser's map click only fills the accessible coordinate inputs.
MAP_JS = """
(() => {
  const map = document.querySelector('svg[data-pick="yes"]');
  const lat = document.getElementById('review-lat');
  const lon = document.getElementById('review-lon');
  const dot = document.getElementById('review-proposed-dot');
  const notice = document.getElementById('review-map-notice');
  if (!map || !lat || !lon || !dot || !notice) return;
  map.addEventListener('click', event => {
    const matrix = map.getScreenCTM();
    if (!matrix) return;
    const point = map.createSVGPoint();
    point.x = event.clientX;
    point.y = event.clientY;
    const p = point.matrixTransform(matrix.inverse());
    const bounds = map.viewBox.baseVal;
    if (p.x < 0 || p.y < 0 || p.x > bounds.width || p.y > bounds.height) return;
    const world = Number(map.dataset.world);
    const x = Number(map.dataset.left) + p.x;
    const y = Number(map.dataset.top) + p.y;
    const lng = ((x / world * 360) % 360 + 360) % 360 - 180;
    const phi = Math.atan(Math.sinh(Math.PI * (1 - 2 * y / world))) * 180 / Math.PI;
    lat.value = phi.toFixed(7);
    lon.value = lng.toFixed(7);
    dot.setAttribute('cx', p.x);
    dot.setAttribute('cy', p.y);
    dot.removeAttribute('visibility');
    notice.textContent = 'Предложенная точка выбрана. Проверьте координаты и нажмите «Проверить точку». Она ещё не сохранена.';
  });
})();
"""


class PreviewError(ValueError):
    """Only static, non-sensitive user messages."""


def esc(value):
    return html.escape(str(value), quote=True)


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _url(run_id):
    if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9]{1,64}", run_id):
        raise ValueError("Invalid run identity")
    return "/routes/" + run_id + "/draft"


def _revision(state):
    return f'<input type="hidden" name="revision" value="{int(state["revision"])}">'


def _badge(status):
    return f'<span class="review-badge {esc(status)}">{esc(LABELS.get(status, "Неизвестный статус"))}</span>'


def explanations(status, codes):
    codes = reason_codes(codes)
    code_set = set(codes)
    messages = [message for group, message in _REASON_GROUPS if group & code_set]
    if status == "rejected" and not any(code in code_set for code in ("strong_mismatch", "outside_expected_area", "invalid_coordinates")):
        messages.insert(0, _STATUS_REASON["rejected"])
    for code in codes:
        for field, label in _FIELDS.items():
            for kind, prefix in (("conflict", "Не совпадает"), ("missing_request", "В исходном адресе отсутствует"),
                                 ("missing_candidate", "В найденном адресе отсутствует"), ("ambiguous", "Неоднозначный компонент")):
                if code == f"v2_{field}_{kind}":
                    messages.append(f"{prefix}: {label}.")
    if not messages and status in _STATUS_REASON:
        messages.append(_STATUS_REASON[status])
    return list(dict.fromkeys(messages))


def _reason_html(status, codes, *, technical=False):
    messages = explanations(status, codes)
    result = "".join(f'<p>{esc(message)}</p>' for message in messages)
    safe = reason_codes(codes)
    if technical and safe:
        result += f'<details><summary>Технические причины</summary><p class="muted">{esc(", ".join(safe))}</p></details>'
    return result


def find_row(state, source_row):
    for source, row in zip(state["source"], state["rows"]):
        if source["source_row"] == source_row:
            return source, row
    return None


def can_prepare(state, row):
    return (state["phase"] == "geocode"
            and state["state"] in ("geocoding", "needs_review", "failed")
            and not (state["state"] == "failed" and not state["retryable"])
            and row["status"] in PREPARE_ROWS)


def candidate_cards(row):
    geo = _mapping(row.get("geo"))
    resolver = _mapping(_mapping(geo.get("raw")).get("_resolver"))
    raw = resolver.get("candidates")
    if not isinstance(raw, list):
        return [], 0
    cards = []
    for index, value in enumerate(raw[:MAX_CANDIDATES]):
        value = _mapping(value)
        label = _text(value.get("value")) or _text(value.get("title"))
        if not label:
            continue
        cards.append({
            "index": index,
            "label": label,
            "subtitle": _text(value.get("subtitle")),
            "conflict": value.get("strong_mismatch") is True,
            "reason_codes": reason_codes(value.get("reasons")),
        })
    return cards, len(raw)


def _found_address(row):
    geo = _mapping(row.get("geo"))
    if geo.get("provider") == "manual" and row.get("review_history"):
        return "Адрес для курьера (ручная точка, не проверен)", _text(geo.get("normalized_address"))
    resolver = _mapping(_mapping(geo.get("raw")).get("_resolver"))
    title = _text(resolver.get("yandex_title"))
    subtitle = _text(resolver.get("yandex_subtitle"))
    if title:
        return "Карточка геокодера", ", ".join(filter(None, (title, subtitle)))
    normalized = _text(geo.get("normalized_address"))
    return "Нормализованный адрес (не доказательство совпадения)", normalized


def _row_card(base, source, row):
    source_row = int(source["source_row"])
    return f"""<li class="review-row" data-source-row="{source_row}">
<h3>Строка {source_row}, заказ №{esc(source["order_no"])}</h3>
{_badge(row["status"])}
<p class="review-address">{esc(source["address_raw"])}</p>
{_reason_html(row["status"], row["reason_codes"])}
<a class="btn secondary" href="{base}/review/{source_row}">Проверить адрес<span class="review-sr">, строка {source_row}</span></a>
</li>"""


def dashboard(run_id, state):
    base = _url(run_id)
    rows = state["rows"]
    counts = Counter(row["status"] for row in rows)
    accepted = counts["accepted"]
    total = state["total"]
    phase = state["phase"]
    action = ""
    if phase == "geocode" and state["retryable"] and (
            any(row["status"] in RETRY_ROWS for row in rows) or state["state"] in ("parsed", "geocoding", "failed")):
        retry_count = sum(counts[status] for status in RETRY_ROWS)
        action = (f'<form method="post" action="{base}/geocode">{_revision(state)}'
                  '<button class="btn" type="submit">Проверить непроверенные адреса</button>'
                  f'<p class="muted">К повторному поиску: {retry_count}. Допущенные и конфликтующие точки не пересчитываются.</p></form>')
    if (accepted == total and total > 0 and
            (state["state"] == "ready" or phase == "routing" and state["retryable"]
             and state["state"] in ("failed", "routing"))):
        action = (f'<form method="post" action="{base}/finalize">{_revision(state)}'
                  '<button class="btn" type="submit">Рассчитать маршрут</button></form>')
    if phase == "parse":
        summary = "Файл сохранён, но таблица не разобрана. Число заказов не установлено. Загрузите исправленный файл."
        count_html = ""
    else:
        summary = f"Всего заказов: {total}. Допущено: {accepted}. Не допущено: {total - accepted}."
        count_html = '<div class="review-counts">' + "".join(
            f'<div class="review-count"><strong>{counts[status]}</strong>{esc(LABELS[status])}</div>'
            for status in ("accepted", "review", "rejected", "not_found", "technical_error", "pending")
        ) + "</div>"
    warning = ""
    if phase != "parse" and total > accepted:
        warning = ('<p class="review-warning">Расчёт заблокирован, пока не допущены все заказы. '
                   'Можно исправить адрес дома, повторить неудачный поиск или отдельно сохранить ручную точку. '
                   'Старые варианты нельзя подтверждать без проверенных данных.</p>')
    if state["state"] == "failed" and phase != "parse" and not state["retryable"]:
        warning += '<p class="review-warning">Изменился контекст проверки. Нужен новый импорт.</p>'
    problems, admitted = [], []
    for source, row in zip(state["source"], rows):
        (admitted if row["status"] == "accepted" else problems).append(_row_card(base, source, row))
    problem_html = f'<h2>Требуют внимания ({len(problems)})</h2><ul class="review-list">{"".join(problems)}</ul>' if problems else ""
    accepted_html = (f'<details><summary>Допущенные заказы ({len(admitted)})</summary>'
                     f'<ul class="review-list">{"".join(admitted)}</ul></details>') if admitted else ""
    delete_url = base.removesuffix("/draft") + "/delete"
    if phase == "routing" and state["state"] == "failed":
        state_reason = ('<p class="review-warning">Расчёт маршрута не завершён. Проверенные адреса сохранены. '
                        'Если доступен повтор расчёта, проверять адреса заново не нужно.</p>')
        safe = reason_codes(state["reason_codes"])
        if safe:
            state_reason += f'<details><summary>Технические причины</summary><p class="muted">{esc(", ".join(safe))}</p></details>'
    else:
        state_reason = _reason_html(state["state"], state["reason_codes"], technical=True)
    return f"""<section class="card review-page">
<h1>Черновик маршрута</h1>
<p>{esc(LABELS[state["state"]])}</p>
<p>{esc(summary)}</p>
{count_html}
{warning}
{state_reason}
{action}
{problem_html}
{accepted_html}
<div class="toolbar"><a class="btn secondary" href="/">К списку маршрутов</a></div>
<details class="review-delete"><summary>Удалить черновик</summary>
<p>Будет удалён весь черновик и исходный файл. Отдельные заказы здесь не удаляются.</p>
<form method="post" action="{delete_url}">{_revision(state)}
<label class="check-row"><input type="checkbox" required name="delete_all" value="yes">Удалить весь черновик</label>
<button class="btn secondary" type="submit">Удалить черновик целиком</button>
</form></details>
</section>"""


def _coordinate(value):
    try:
        return draft_review.coordinate(value)
    except ValueError as exc:
        raise PreviewError("Введите числовые широту и долготу.") from exc


def prepare_preview(state, source, row, policy, form):
    """Return display-only proposal; no mutation, lookup, cache or admission."""
    if not can_prepare(state, row):
        raise PreviewError("Для этой строки подготовка исправления недоступна.")
    action = form.get("action")
    if action == "address" and set(form) == {"revision", "action", "address"}:
        try:
            address = draft_review.canonical_address(form["address"])
        except ValueError as exc:
            raise PreviewError("Не удалось однозначно разобрать адрес дома (до 512 символов). Укажите регион, населённый пункт, улицу и дом.") from exc
        return {"action": "address", "address": address}
    if action == "manual" and set(form) == {"revision", "action", "lat", "lon"}:
        lat, lon = _coordinate(form["lat"]), _coordinate(form["lon"])
        decision = manual_decision(policy, lat, lon)
        if not decision.allowed:
            raise PreviewError("Координаты вне допустимого диапазона или зоны доставки.")
        return {"action": "manual", "lat": lat, "lon": lon}
    if action == "candidate" and set(form) == {"revision", "action", "candidate"}:
        raw = form["candidate"]
        if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,2}", raw):
            raise PreviewError("Вариант не найден.")
        cards, _ = candidate_cards(row)
        for card in cards:
            if card["index"] == int(raw):
                return {"action": "candidate", "card": card}
        raise PreviewError("Вариант не найден.")
    raise PreviewError("Некорректное действие. Обновите страницу.")


def _map_html(policy, row, directory, proposal, editable):
    geo = _mapping(row.get("geo"))
    manual = proposal is not None and proposal["action"] == "manual"
    lat, lon = (proposal["lat"], proposal["lon"]) if manual else (geo.get("lat"), geo.get("lon"))
    view = build_review_map(policy, lat, lon, directory)
    if view is None:
        return '<p class="muted">Карта недоступна: нет точки внутри разрешённой зоны. Можно ввести координаты вручную, если доступна подготовка исправления.</p>'
    status = row["status"]
    marker = "Предложенная точка (не сохранена)" if manual else (
        "Допущенная точка" if status == "accepted" else "Отклонённая точка (не используется)" if status == "rejected"
        else "Неподтверждённая точка (не используется)")
    pick = editable and view.has_streets
    if view.has_streets:
        bg = f'<image href="data:image/png;base64,{view.png}" width="{WIDTH}" height="{HEIGHT}"/>'
        detail = "Локальная карта. © OpenStreetMap contributors (openstreetmap.org/copyright)."
        if pick:
            detail += " Нажмите на карту, чтобы подготовить новую точку, или введите координаты вручную."
    else:
        bg = "".join(f'<path class="review-map-grid" d="M{x} 0V{HEIGHT}"/>' for x in range(0, WIDTH, 64))
        bg += "".join(f'<path class="review-map-grid" d="M0 {y}H{WIDTH}"/>' for y in range(0, HEIGHT, 64))
        detail = "Схема координат без улиц: локальные тайлы отсутствуют. Не используйте схему как карту домов."
    if proposal is not None and proposal["action"] == "candidate":
        detail = "Маркер относится к исходному ответу, а не к выбранному варианту. " + detail
    pin_class = "review-map-proposed" if manual else f"review-map-pin {esc(status)}"
    return f"""<figure class="review-map">
<svg viewBox="0 0 {WIDTH} {HEIGHT}" role="img" aria-label="{esc(marker)}" data-pick="{"yes" if pick else "no"}"
 data-left="{view.left:.8f}" data-top="{view.top:.8f}" data-world="{WORLD}">
<title>{esc(marker)}</title>{bg}
<text x="12" y="22" class="review-map-text">Север ↑</text>
<circle class="{pin_class}" cx="{view.marker_x:.4f}" cy="{view.marker_y:.4f}" r="8"/>
<circle id="review-proposed-dot" class="review-map-proposed" cx="0" cy="0" r="8" visibility="hidden"/>
</svg>
<figcaption>{esc(marker)}. {view.lat:.7f}, {view.lon:.7f}. {esc(detail)}</figcaption>
</figure>
<p id="review-map-notice" class="muted" role="status" aria-live="polite"></p>"""


def _proposal_html(proposal, save_target, state):
    if proposal is None:
        return ""
    if proposal["action"] == "manual":
        value = f'Широта {proposal["lat"]:.10f}, долгота {proposal["lon"]:.10f}. Точка в разрешённой зоне; адрес не проверен.'
    elif proposal["action"] == "address":
        value = f'Предлагаемый адрес дома: {proposal["address"]}. Поиск ещё не выполнялся.'
    else:
        value = f'Выбран для просмотра: {proposal["card"]["label"]}. Принадлежность координат этому варианту не подтверждена.'
    controls = '<button class="btn secondary" type="button" disabled>Сохранить исправление</button>'
    if proposal.get("save_token") and proposal["action"] in ("manual", "address"):
        fields = {"action": proposal["action"], **draft_review.fields_for(proposal),
                  "token": proposal["save_token"]}
        hidden = "".join(f'<input type="hidden" name="{esc(key)}" value="{esc(value)}">'
                         for key, value in fields.items())
        if proposal["action"] == "manual":
            explanation = "Вы сохраняете выбранную вами точку только для этого маршрута. Это не подтверждение найденного дома и не закрепление адреса."
            button = "Сохранить ручную точку для маршрута"
        else:
            explanation = "Будет выполнен новый поиск исправленного адреса дома. Допуск возможен только по серверной политике; исходная строка сохранится."
            button = "Сохранить исправленный адрес и выполнить поиск"
        controls = (f'<p>{esc(explanation)}</p><form method="post" action="{esc(save_target)}">'
                    f'{_revision(state)}{hidden}<button class="btn" type="submit">{esc(button)}</button></form>')
    return (f'<div class="review-warning" role="status"><h2>Предпросмотр — не сохранено</h2><p>{esc(value)}</p>'
            '<p>Статус заказа не изменён. Маршрут не будет рассчитан по этому предложению.</p>'
            f'{controls}</div>')


def detail(run_id, state, source, row, policy: RoutePolicy, directory="", *, proposal=None, error=""):
    base = _url(run_id)
    row_id = int(source["source_row"])
    target = f"{base}/review/{row_id}/preview"
    editable = can_prepare(state, row)
    cards, count = candidate_cards(row)
    found_label, found = _found_address(row)
    found_html = (f'<p class="review-address">{esc(found)}</p>' if found
                  else '<p>Адрес в ответе не сохранён.</p>')
    candidates = []
    for card in cards:
        button = ""
        if editable:
            button = (f'<form method="post" action="{target}">{_revision(state)}'
                      '<input type="hidden" name="action" value="candidate">'
                      f'<button class="btn secondary" name="candidate" value="{card["index"]}" type="submit">Просмотреть вариант {card["index"] + 1}</button></form>')
        verdict = "В ответе указан конфликт" if card["conflict"] else "Не подтверждён для отдельного выбора"
        candidates.append(f"""<li class="review-candidate">
<h3>Вариант {card["index"] + 1}</h3><p class="review-address">{esc(card["label"])}</p>
<p>{esc(card["subtitle"])}</p><p class="muted">{esc(verdict)}</p>
{_reason_html("rejected" if card["conflict"] else "", card["reason_codes"], technical=True)}
{button}</li>""")
    candidate_html = f'<ul class="review-list">{"".join(candidates)}</ul>' if candidates else "<p>Сохранённых вариантов нет.</p>"
    if count > MAX_CANDIDATES:
        candidate_html += f'<p>Показаны данные из первых {MAX_CANDIDATES} вариантов ответа; всего записей: {count}.</p>'
    elif count > len(cards):
        candidate_html += '<p>Часть записей ответа не содержит названия адреса и не может быть выбрана.</p>'
    controls = ""
    if editable:
        history = row.get("review_history", [])
        corrected = (history[-1]["payload"]["address"] if history and history[-1]["action"] == "address"
                     else strip_apartment(source["address_raw"]))
        address = proposal["address"] if proposal and proposal["action"] == "address" else corrected
        # The source remains fully visible above even when too long to suggest.
        if len(address) > MAX_ADDRESS:
            address = ""
        lat = f'{proposal["lat"]:.10f}' if proposal and proposal["action"] == "manual" else ""
        lon = f'{proposal["lon"]:.10f}' if proposal and proposal["action"] == "manual" else ""
        confirm = ('<button class="btn secondary" type="button" disabled>Подтвердить найденный адрес</button>'
                   if row["status"] == "review" else "")
        controls = f"""<h2>Подготовить исправление</h2>
<p id="review-save-note">Сначала проверьте предложение, затем явно сохраните его для этого маршрута. Старые варианты поиска нельзя подтверждать.</p>
{confirm}
<div class="review-forms">
<form class="review-form" method="post" action="{target}">
{_revision(state)}<input type="hidden" name="action" value="address">
<div class="field"><label for="review-address">Исправленный адрес дома</label>
<input id="review-address" name="address" maxlength="{MAX_ADDRESS}" value="{esc(address)}" required autocomplete="off" spellcheck="false"></div>
<p class="muted">Квартира и детали доставки не отправляются. Предпросмотр выполняется без сети.</p>
<button class="btn" type="submit" aria-describedby="review-save-note">Проверить адрес</button>
</form>
<form class="review-form" method="post" action="{target}">
{_revision(state)}<input type="hidden" name="action" value="manual">
<div class="review-coords">
<div class="field"><label for="review-lat">Широта</label><input id="review-lat" name="lat" inputmode="decimal" maxlength="16" value="{lat}" required autocomplete="off"></div>
<div class="field"><label for="review-lon">Долгота</label><input id="review-lon" name="lon" inputmode="decimal" maxlength="16" value="{lon}" required autocomplete="off"></div>
</div><p class="muted">Ручная точка не означает, что дом проверен. Она действует только в этом маршруте.</p>
<button class="btn" type="submit" aria-describedby="review-save-note">Проверить точку</button>
</form></div>"""
    retry = ""
    if state["phase"] == "geocode" and state["retryable"] and row["status"] in RETRY_ROWS:
        retry = (f'<form method="post" action="{base}/geocode">{_revision(state)}'
                 '<button class="btn" type="submit">Повторить поиск неудачных адресов</button>'
                 '<p class="muted">Успешные точки и сохранённые конфликты не пересчитываются.</p></form>')
    error_html = f'<p class="review-warning" role="alert">{esc(error)}</p>' if error else ""
    history = row.get("review_history", [])
    saved = ""
    if history:
        last = history[-1]
        if last["action"] == "manual":
            saved = f'<p class="review-warning">{esc(draft_review.MANUAL_NOTE)}</p>'
        else:
            saved = f'<p>Исправленный адрес для поиска: {esc(last["payload"]["address"])}. Исходная строка сохранена.</p>'
        original = row["review_original"]
        label, previous = _found_address(original)
        saved += (f'<details><summary>Первоначальный результат поиска</summary><p>{esc(label)}: {esc(previous)}</p>'
                  f'{_reason_html(original["status"], original["reason_codes"], technical=True)}</details>')
    if editable and len(history) >= draft_review.MAX_ACTIONS:
        saved += '<p class="review-warning">Достигнут лимит сохранённых исправлений этой строки. Нужен новый импорт.</p>'
    return f"""<section class="card review-page">
<a class="btn secondary" href="{base}">Ко всем заказам ({int(state["total"])})</a>
<h1>Строка {row_id}, заказ №{esc(source["order_no"])}</h1>
{_badge(row["status"])}
{_reason_html(row["status"], row["reason_codes"], technical=True)}
{error_html}
{_proposal_html(proposal, f'{base}/review/{row_id}/save', state)}
{saved}
<h2>Исходный адрес</h2>
<p class="review-address">{esc(source["address_raw"])}</p>
<h2>{esc(found_label)}</h2>{found_html}
{_map_html(policy, row, directory, proposal, editable)}
<h2>Варианты ответа</h2>
<p class="muted">Показаны сохранённые варианты старого поиска, не полный список проверенных домов. Нельзя подтвердить конфликтующий или непроверенный вариант.</p>
{candidate_html}
{retry}
{controls}
</section>"""


def head(nonce=""):
    script = ""
    # Run after the document is parsed; no external JavaScript.
    if nonce:
        script = f'<script nonce="{esc(nonce)}">document.addEventListener("DOMContentLoaded", () => {{ {MAP_JS} }});</script>'
    return f"<style>{CSS}</style>{script}"
