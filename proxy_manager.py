"""
Proxy manager for Ozon parsing.

Fetches free Russian HTTP/SOCKS5 proxies from proxyscrape.com,
validates them in two stages, and rotates through working ones.

Validation pipeline
-------------------
Stage 1 — connectivity probe (requests, 8 s):
    GET https://www.ozon.ru/robots.txt through the proxy.
    Any HTTP response (incl. 403 antibot) = proxy tunnel is alive.
    Timeout / connection error = dead, skip immediately.

Stage 2 — Ozon page check (Playwright Chromium, 35 s):
    Actually load the product page.  If Playwright returns the real
    Ozon page (not captcha) the proxy bypasses the antibot and goes
    into the working pool.

The working pool is checked first on every parse request.
The full list refreshes automatically every hour.
"""

import logging
import random
import threading
import time
import urllib3
from concurrent.futures import ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED
from typing import Dict, List, Optional, Tuple

import requests

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)

# ── Proxy sources ─────────────────────────────────────────────────────────────
_SOURCES: List[Tuple[str, str]] = [
    # (url, protocol_prefix)
    (
        "https://api.proxyscrape.com/v2/?request=getproxies"
        "&protocol=http&country=RU&timeout=10000&simplified=true",
        "http",
    ),
    (
        "https://api.proxyscrape.com/v2/?request=getproxies"
        "&protocol=socks5&country=RU&timeout=10000&simplified=true",
        "socks5",
    ),
    # Broader pool (all countries) as fallback
    (
        "https://api.proxyscrape.com/v2/?request=getproxies"
        "&protocol=http&timeout=5000&simplified=true",
        "http",
    ),
]

REFRESH_INTERVAL = 3600    # seconds between list refreshes
PROBE_TIMEOUT    = 8       # requests connectivity probe timeout
PW_TIMEOUT       = 35_000  # Playwright page load timeout (ms) via proxy
MAX_PROBE_BATCH  = 30      # how many proxies to probe concurrently per call
MAX_PW_ATTEMPTS  = 5       # max Playwright attempts before giving up


class ProxyManager:
    """Thread-safe rotating proxy manager."""

    def __init__(self):
        self._all:    Dict[str, str] = {}   # addr → protocol ("http" | "socks5")
        self._working: List[str]     = []   # confirmed working (ordered: best first)
        self._failed:  set           = set()
        self._lock          = threading.Lock()
        self._refresh_lock  = threading.Lock()
        self._last_refresh  = 0.0

    # ── Public API ────────────────────────────────────────────────────────────

    def ensure_fresh(self):
        """Refresh if the list is older than REFRESH_INTERVAL."""
        if time.monotonic() - self._last_refresh > REFRESH_INTERVAL:
            self.refresh()

    def refresh(self):
        """Blocking fetch of fresh proxy lists from all sources."""
        with self._refresh_lock:
            if time.monotonic() - self._last_refresh < 60:
                return  # another thread already refreshed recently

            new_all: Dict[str, str] = {}
            for src_url, proto in _SOURCES:
                try:
                    resp = requests.get(src_url, timeout=15)
                    resp.raise_for_status()
                    for line in resp.text.strip().splitlines():
                        addr = line.strip()
                        if addr and ":" in addr:
                            new_all[addr] = proto
                except Exception as e:
                    logger.warning("Proxy source %s failed: %s", src_url[:60], e)

            with self._lock:
                self._all    = new_all
                self._failed = set()
                # Keep working proxies still in the new list
                self._working = [p for p in self._working if p in new_all]

            self._last_refresh = time.monotonic()
            logger.info("Proxy list refreshed: %d proxies total", len(new_all))

    def get_working(self) -> Optional[str]:
        """Return a random working proxy, or None if pool is empty."""
        with self._lock:
            candidates = [p for p in self._working if p not in self._failed]
        return random.choice(candidates) if candidates else None

    def get_untested(self, n: int = MAX_PROBE_BATCH) -> List[str]:
        """Return up to n proxies not yet tested this session, shuffled."""
        with self._lock:
            tested = self._failed | set(self._working)
            pool   = [p for p in self._all if p not in tested]
        random.shuffle(pool)
        return pool[:n]

    def proxy_url(self, addr: str) -> str:
        """Convert raw 'ip:port' → full URL ('http://...' or 'socks5://...')."""
        with self._lock:
            proto = self._all.get(addr, "http")
        if addr.startswith(("http://", "https://", "socks")):
            return addr
        return f"{proto}://{addr}"

    def mark_working(self, addr: str):
        with self._lock:
            if addr not in self._working:
                self._working.insert(0, addr)
            logger.info("Proxy working: %s  (pool=%d)", addr, len(self._working))

    def mark_failed(self, addr: str):
        with self._lock:
            self._failed.add(addr)
            self._working = [p for p in self._working if p != addr]
        logger.debug("Proxy failed: %s", addr)

    def stats(self) -> str:
        with self._lock:
            return (
                f"total={len(self._all)}  "
                f"working={len(self._working)}  "
                f"failed={len(self._failed)}"
            )


# ── Stage-1 probe (fast, concurrent) ─────────────────────────────────────────

def probe_proxy(addr: str, proxy_url: str) -> bool:
    """
    Stage 1: verify the proxy can open an HTTPS tunnel to ozon.ru.
    Both HTTP CONNECT and SOCKS5 are supported.
    Returns True for any HTTP response (even 403) — the tunnel works.
    """
    # Pass both keys so SOCKS5 proxies don't raise InvalidSchema
    proxies = {"http": proxy_url, "https": proxy_url}
    try:
        r = requests.get(
            "https://www.ozon.ru/robots.txt",
            proxies=proxies,
            timeout=PROBE_TIMEOUT,
            verify=False,
            allow_redirects=False,
        )
        ok = r.status_code < 600
        logger.debug("Probe %s  %s → %d", "OK  " if ok else "FAIL", addr, r.status_code)
        return ok
    except Exception as exc:
        logger.debug("Probe DEAD %s: %s", addr, type(exc).__name__)
        return False


def find_alive_proxies(
    candidates: List[str],
    proxy_url_fn,
    max_workers: int = 10,
    limit: int = 8,
) -> List[str]:
    """
    Run Stage-1 probe on `candidates` concurrently.
    Returns up to `limit` alive proxy addresses.
    """
    alive: List[str] = []
    with ThreadPoolExecutor(max_workers=max_workers) as exe:
        futures = {
            exe.submit(probe_proxy, addr, proxy_url_fn(addr)): addr
            for addr in candidates
        }
        for fut in as_completed(futures):
            addr = futures[fut]
            try:
                if fut.result():
                    alive.append(addr)
                    if len(alive) >= limit:
                        break
            except Exception:
                pass
    return alive


# Module-level singleton
proxy_manager = ProxyManager()
