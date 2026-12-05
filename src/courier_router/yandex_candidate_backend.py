"""COD-102: opt-in Playwright backend for the bounded V2 selector.

The existing V1 lookup_batch remains unchanged. A supplied browser context owns
browser lifetime (COD-110). Each search/open uses a fresh page, never a stale
snippet element, old coordinates or a snippet text fallback.
"""
from __future__ import annotations

import re
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

from .address_validation import ProviderCard
from .candidate_search import MAX_SNIPPETS, SearchBatch, SearchQuery, Snippet
from .errors import GeocodingError
from . import yandex_maps as ym

_HOST = "yandex.ru"
_OBJECT = re.compile(r"/maps/(?:[0-9]+/[^/?#]+/)?(house|geo|org)/[^/?#]+(?:/[^/?#]+)*/?\Z")
_EMPTY = re.compile(r"(?:по вашему запросу\s+)?ничего не найдено", re.I)
_BLOCKED = re.compile(r"captcha|showcaptcha", re.I)


def _maps_url(raw: str) -> bool:
    try:
        url = urlsplit(raw)
        return (url.scheme == "https" and url.netloc == _HOST
                and (url.path == "/maps" or url.path.startswith("/maps/")))
    except ValueError:
        return False


def _object_url(raw: str, *, base: str = "https://yandex.ru/maps/") -> str | None:
    try:
        if not isinstance(raw, str) or not raw or len(raw) > 2048 or "\\" in raw or any(ord(c) < 32 for c in raw):
            return None
        full = urljoin(base, raw)
        if not _maps_url(full):
            return None
        url = urlsplit(full)
        if not _OBJECT.fullmatch(url.path):
            return None
        # Reject encoded path separators/dots; a direct object path is enough.
        if re.search(r"%(?:2f|5c|2e|25)|(?:^|/)\.{1,2}(?:/|$)", url.path, re.I):
            return None
        return urlunsplit(("https", _HOST, url.path.rstrip("/"), "", ""))
    except (ValueError, TypeError):
        return None


def _kind(ref: str) -> str:
    match = _OBJECT.fullmatch(urlsplit(ref).path)
    return match[1] if match else "unknown"


def _check_page(page):
    if _BLOCKED.search(urlsplit(page.url).path):
        raise GeocodingError("blocked", "Yandex CAPTCHA")
    if not _maps_url(page.url):
        raise GeocodingError("unavailable", "unexpected Yandex navigation")


def _card(page) -> ProviderCard:
    _check_page(page)
    ref = _object_url(page.url)
    # A /geo/ or /org/ path alone does not establish a house. Until live
    # extraction is validated, only explicit /house/ paths qualify.
    if ref is None:
        raise GeocodingError("extraction", "missing stable card identity")
    lat, lon = ym._coords_from_card(page)
    _check_page(page)
    if _object_url(page.url) != ref:
        raise GeocodingError("extraction", "card changed during extraction")
    title_el = page.query_selector(ym._TITLE_SEL)
    if title_el is None or not title_el.is_visible():
        raise GeocodingError("extraction", "missing visible card title")
    title = title_el.inner_text().strip()
    if not title:
        raise GeocodingError("extraction", "empty card title")
    subtitle_el = page.query_selector(ym._SUB_SEL)
    subtitle = (subtitle_el.inner_text().strip()
                if subtitle_el is not None and subtitle_el.is_visible() else "")
    if _object_url(page.url) != ref:
        raise GeocodingError("extraction", "card changed during extraction")
    kind = _kind(ref)
    return ProviderCard(title, subtitle, kind == "house", lat, lon, ref,
                        "house" if kind == "house" else "organization" if kind == "org" else "unknown")


def _snippet(element, page_url) -> Snippet:
    try:
        lines = element.inner_text().strip().splitlines()
        title = lines[0].strip() if lines else ""
        subtitle = "\n".join(lines[1:]).strip()
    except Exception:
        title = subtitle = ""
    # No guessing an ID or selecting an arbitrary link from mixed snippet
    # content. If no single stable address/object link exists, opening this
    # candidate will fail closed; this is a live DOM compatibility gate.
    links = set()
    try:
        nodes = [element, *element.query_selector_all("a[href]")]
        for node in nodes[:16]:
            href = node.get_attribute("href")
            token = _object_url(href, base=page_url)
            if token:
                links.add(token)
        if len(nodes) > 16:
            links.clear()
    except Exception:
        links.clear()
    token = next(iter(links)) if len(links) == 1 else None
    house = bool(token and _kind(token) == "house")
    # No truncation of text into apparent exact evidence. The validator
    # treats overlong provider fields as unresolved.
    return Snippet(title, subtitle, token, house)


class YandexCandidateBackend:
    def __init__(self, context):
        self.context = context

    def search(self, query: SearchQuery) -> SearchBatch:
        page = self.context.new_page()
        try:
            url = "https://yandex.ru/maps/?mode=search&text=" + quote(query.text, safe="")
            page.goto(url, wait_until="domcontentloaded", timeout=40000)
            _check_page(page)
            try:
                page.wait_for_selector(f"{ym._TITLE_SEL}, {ym._SNIPPET_SEL}",
                                       state="visible", timeout=20000)
            except Exception:
                _check_page(page)
                body = page.locator("body").inner_text(timeout=2000)
                if (_EMPTY.search(body) and not page.query_selector_all(ym._SNIPPET_SEL)
                        and page.query_selector(ym._TITLE_SEL) is None):
                    return SearchBatch()
                raise
            _check_page(page)
            elements = page.query_selector_all(ym._SNIPPET_SEL)
            if elements:
                # The limit covers inspected DOM nodes, not an unbounded
                # scroll, and cannot prove that all global results were seen.
                return SearchBatch(tuple(_snippet(e, page.url) for e in elements[:MAX_SNIPPETS]),
                                   complete=len(elements) <= MAX_SNIPPETS)
            return SearchBatch(direct=_card(page))
        finally:
            ym._close_browser_resource(page, "page")

    def open_candidate(self, snippet: Snippet) -> ProviderCard:
        token = _object_url(snippet.token or "")
        if token is None or token != snippet.token:
            raise GeocodingError("extraction", "missing stable snippet identity")
        page = self.context.new_page()
        try:
            page.goto(token, wait_until="domcontentloaded", timeout=40000)
            _check_page(page)
            if _object_url(page.url) != token:
                raise GeocodingError("extraction", "candidate identity changed")
            page.wait_for_selector(ym._TITLE_SEL, state="visible", timeout=20000)
            card = _card(page)
            if card.provider_ref != token:
                raise GeocodingError("extraction", "candidate identity changed")
            return card
        finally:
            ym._close_browser_resource(page, "page")
