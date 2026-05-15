"""
Ozon price parser  —  pure requests, no browser.

Methods (tried in order)
------------------------
1. product_api(slug)
     POST https://api.ozon.ru/entrypoint-api.bx/page/json/v2?url=/product/{slug}/
     Two-step: GET→307+cookie, GET→200+JSON
     Parses widgetStates.webPrice-* for price.

2. search_api(title)
     GET https://www.ozon.ru/api/composer-api.bx/page/json/v2?url=/search/?text={title}
     Two-step: same cookie mechanism.
     Parses widgetStates.searchResultsV2-* → first result's price atom.

3. share_parse_text(text)  [no network]
     Parses the structured text Ozon Android generates when user taps Share.
     Format: "Title\\nPRICE ₽\\nhttps://ozon.ru/t/..."
     Zero latency, 100% reliable for users sharing from the Ozon app.

IP note
-------
Ozon's antibot blocks all server/VPS IPs at nginx level (ozon-antibot:1).
Methods 1 & 2 work on residential IPs (home machines / Russian VPS).
Short-link expansion via HTTP 301 works everywhere — no antibot at that stage.

Seller API (api-seller.ozon.ru) requires Client-Id + Api-Key credentials
from an Ozon seller account — not usable without them.
"""

import json as _json
import logging
import os
import re
import urllib.parse
from typing import Optional, Tuple

import requests

logger = logging.getLogger(__name__)

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_MOBILE_HEADERS = {
    "User-Agent": "okhttp/4.11.0",
    "x-o3-app-name": "ozonapp_android",
    "x-o3-app-version": "6.72.0",
    "x-o3-device-type": "mobile",
    "Accept": "application/json",
    "Accept-Language": "ru-RU",
    "Accept-Encoding": "gzip",
}
_BROWSER_HEADERS = {
    "User-Agent": _BROWSER_UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ru-RU,ru;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
}

_PROXY_ENV_VARS = (
    "HTTP_PROXY",  "http_proxy",
    "HTTPS_PROXY", "https_proxy",
    "ALL_PROXY",   "all_proxy",
)


# ── Public API ────────────────────────────────────────────────────────────────

def normalize_url(url: str) -> str:
    url = url.strip()
    if not url.startswith("http"):
        url = "https://" + url
    if not re.search(r"ozon\.(ru|com)/t/", url, re.I):
        url = url.split("?")[0].split("#")[0].rstrip("/") + "/"
    return url


def get_product_info(url: str) -> Optional[Tuple[str, float]]:
    """Return (title, price) via API.  Works on residential IPs."""
    url = normalize_url(url)
    logger.info("Fetching: %s", url)
    with _no_proxy():
        return _fetch_by_url(url)


def get_product_info_by_title(title: str) -> Optional[Tuple[str, float]]:
    """Search by title → return (title, price) of first result."""
    logger.info("Search by title: %s", title[:50])
    with _no_proxy():
        return _search_api(title)


def share_parse_text(text: str) -> Optional[Tuple[str, str, float]]:
    """
    Parse Ozon Android share text → (ozon_url, title, price).

    Handles formats:
      • "Title\\n74 389 ₽\\nhttps://ozon.ru/t/..."
      • "Посмотри на OZON: Title\\nЦена: 74 389 ₽\\nhttps://..."
      • "Title\\n74 389 руб.\\nhttps://..."
    """
    url_m = re.search(
        r"https?://(?:www\.)?ozon\.(?:ru|com)/(?:product/[^\s]+|t/[A-Za-z0-9]+)",
        text,
    )
    if not url_m:
        return None
    ozon_url = url_m.group(0).rstrip("/") + "/"

    price_m = re.search(
        r"([\d][\d \t\xa0]*\d|\d+)[ \t\xa0]*(?:₽|р\.|руб\.?)",
        text,
    )
    if not price_m:
        return None
    try:
        price = float(re.sub(r"[ \t\xa0]", "", price_m.group(1)))
    except ValueError:
        return None
    if price <= 0:
        return None

    lines = [l.strip() for l in text.splitlines() if l.strip()]
    title_lines = []
    for line in lines:
        if re.search(r"\d[\d\s\xa0]*(?:₽|р\.|руб\.?)", line):
            break
        if re.match(r"https?://", line):
            break
        cleaned = re.sub(r"^(?:посмотри|смотри|купить|открыть).*?:\s*", "", line, flags=re.I)
        if cleaned:
            title_lines.append(cleaned)

    title = " ".join(title_lines).strip() or "Товар с Ozon"
    return (ozon_url, title, price)


# ── Internal ──────────────────────────────────────────────────────────────────

class _no_proxy:
    """Context manager: remove system proxy env-vars so requests goes direct."""
    def __enter__(self):
        self._saved = {k: os.environ.pop(k) for k in _PROXY_ENV_VARS if k in os.environ}
        return self
    def __exit__(self, *_):
        os.environ.update(self._saved)


def _fetch_by_url(url: str) -> Optional[Tuple[str, float]]:
    # Step A: expand short link
    expanded = _expand_url(url)
    if not expanded:
        return None

    slug = _extract_slug(expanded)
    if not slug:
        return None

    # Step B: direct product API
    result = _product_api(slug)
    if result:
        return result

    # Step C: search fallback using slug-derived name
    name_hint = _slug_to_hint(slug)
    if name_hint:
        result = _search_api(name_hint)
        if result:
            return result

    return None


def _expand_url(url: str) -> Optional[str]:
    """
    Follow 301/302 redirects manually, stop at 307 (antibot cookie challenge).
    ozon.ru/t/... → 301 → www.ozon.ru/product/slug/

    Uses okhttp/4.11.0 UA — browser UAs get 403 for short links on this server,
    but okhttp gets the real 301 redirect (matches Ozon Android app behavior).
    """
    import urllib.parse as _up
    session = requests.Session()
    # okhttp UA is required: browser UA gets antibot 403 for /t/ short links
    session.headers.update({"User-Agent": "okhttp/4.11.0"})
    session.trust_env = False

    current = url
    try:
        for _ in range(6):
            r = session.get(current, allow_redirects=False, timeout=12)
            if r.status_code in (301, 302):
                loc = r.headers.get("Location", "")
                if not loc:
                    break
                if loc.startswith("/"):
                    parsed = _up.urlparse(current)
                    loc = f"{parsed.scheme}://{parsed.netloc}{loc}"
                current = loc
                if "/product/" in current:
                    result = current.split("?")[0].rstrip("/") + "/"
                    logger.debug("Expanded %s → %s", url, result)
                    return result
            else:
                # 307 cookie challenge or final destination
                break
    except requests.RequestException as e:
        logger.warning("Expand error: %s", e)

    # If already a product URL, normalise it
    if "/product/" in current:
        return current.split("?")[0].rstrip("/") + "/"
    return None


def _extract_slug(url: str) -> Optional[str]:
    m = re.search(r"/product/([^/?#]+)", url)
    return m.group(1).rstrip("/") if m else None


def _slug_to_hint(slug: str) -> Optional[str]:
    """Turn 'macbook-air-m2-123456' → 'macbook air m2' for search."""
    parts = re.split(r"[-_]", slug)
    words = [p for p in parts if not p.isdigit() and len(p) > 1]
    hint = " ".join(words[:6])
    return hint if len(hint) > 4 else None


# ── Method 1: product API ─────────────────────────────────────────────────────

def _product_api(slug: str) -> Optional[Tuple[str, float]]:
    """Two-step entrypoint-api call for a specific product slug."""
    url = f"https://api.ozon.ru/entrypoint-api.bx/page/json/v2?url=/product/{slug}/"
    data = _two_step(url, _MOBILE_HEADERS)
    if data:
        result = _parse_product_states(data)
        if result:
            logger.info("product_api → %s = %.0f ₽", result[0][:40], result[1])
            return result
    return None


def _parse_product_states(data: dict) -> Optional[Tuple[str, float]]:
    states = data.get("widgetStates", {})
    title: Optional[str]  = None
    price: Optional[float] = None

    for key, raw in states.items():
        if not isinstance(raw, str):
            continue
        try:
            w = _json.loads(raw)
        except (_json.JSONDecodeError, TypeError):
            continue
        if not isinstance(w, dict):
            continue
        kl = key.lower()

        if price is None and any(t in kl for t in ("price", "webprice")):
            for field in ("finalPrice", "price", "cardPrice", "salePrice"):
                p = _to_float(w.get(field))
                if p and p > 0:
                    price = p
                    break

        if title is None and any(t in kl for t in ("heading", "title", "product")):
            for field in ("title", "name", "heading", "productTitle"):
                v = w.get(field)
                if v and isinstance(v, str) and len(v) > 3:
                    title = v.strip()
                    break

        if price and title:
            break

    if price and title:
        return (title, price)

    # catalog fallback
    cat = data.get("catalog", {})
    if isinstance(cat, dict):
        t = cat.get("title") or cat.get("name")
        p = _to_float(cat.get("salePrice") or cat.get("price") or cat.get("finalPrice"))
        if t and p and p > 0:
            return (str(t).strip(), p)

    return None


# ── Method 2: search API ──────────────────────────────────────────────────────

def _search_api(query: str) -> Optional[Tuple[str, float]]:
    """
    Search API: https://www.ozon.ru/api/composer-api.bx/page/json/v2?url=/search/?text=...
    Parses widgetStates.searchResultsV2-* → first item's price atom.
    """
    encoded = urllib.parse.quote(query)
    url = (
        f"https://www.ozon.ru/api/composer-api.bx/page/json/v2"
        f"?url=/search/?text={encoded}"
    )
    data = _two_step(url, _BROWSER_HEADERS)
    if not data:
        return None

    states = data.get("widgetStates", {})
    for key, raw in states.items():
        if "searchresults" not in key.lower() and "searchResults" not in key:
            continue
        if not isinstance(raw, str):
            continue
        try:
            w = _json.loads(raw)
        except (_json.JSONDecodeError, TypeError):
            continue

        items = w.get("items", [])
        if not items:
            continue

        for item in items[:3]:          # check first 3 results
            title: Optional[str]  = None
            price: Optional[float] = None

            for state in item.get("mainState", []) + item.get("tileState", []):
                atom = state.get("atom", {})

                # title atom
                lbl = atom.get("label", {})
                if lbl and isinstance(lbl, dict):
                    t = lbl.get("label", "") or lbl.get("title", "")
                    if t and len(t) > 5 and title is None:
                        title = t.strip()

                # price atom
                pr = atom.get("price", {})
                if pr and isinstance(pr, dict):
                    p = _to_float(pr.get("price", "") or pr.get("originalPrice", ""))
                    if p and p > 0 and price is None:
                        price = p

            if title and price:
                logger.info("search_api → %s = %.0f ₽", title[:40], price)
                return (title, price)

    return None


# ── Shared: two-step cookie request ──────────────────────────────────────────

def _two_step(url: str, headers: dict) -> Optional[dict]:
    """
    Step 1: GET → 307 + __Secure-ETC cookie
    Step 2: GET (cookie in session) → 200 + JSON   [on residential IP]
    """
    session = requests.Session()
    session.headers.update(headers)
    session.trust_env = False

    try:
        r1 = session.get(url, allow_redirects=False, timeout=12)
        logger.debug("step-1: %d  cookies=%s", r1.status_code, list(session.cookies.keys()))

        if r1.status_code == 200:
            return _safe_json(r1)

        if r1.status_code not in (301, 302, 307, 308):
            logger.warning("Unexpected step-1 status %d", r1.status_code)
            return None

        r2 = session.get(url, timeout=12)
        logger.debug("step-2: %d", r2.status_code)

        if r2.status_code == 200:
            return _safe_json(r2)

        logger.warning("step-2 returned %d — likely server/VPS IP block", r2.status_code)
        return None

    except requests.RequestException as e:
        logger.warning("Request error: %s", e)
        return None


def _safe_json(r: requests.Response) -> Optional[dict]:
    try:
        return r.json()
    except ValueError:
        logger.debug("Non-JSON response: %s", r.text[:100])
        return None


def _to_float(raw) -> Optional[float]:
    if isinstance(raw, (int, float)):
        return float(raw) if raw > 0 else None
    if not raw:
        return None
    s = re.sub(r"[^\d.]", "", str(raw).replace(" ", "").replace("\xa0", "").replace(",", "."))
    try:
        return float(s) if s else None
    except ValueError:
        return None
