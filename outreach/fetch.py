"""Polite HTTP: robots.txt respect, per-host rate limiting, retries with backoff, size cap."""
from __future__ import annotations

import ipaddress
import logging
import socket
import threading
import time
from urllib import robotparser
from urllib.parse import urlparse

import requests

from .settings import HTTP_TIMEOUT_S, MAX_PAGE_BYTES, PER_HOST_DELAY_S, USER_AGENT

log = logging.getLogger("outreach.fetch")

_session = requests.Session()
_session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "en"})
_host_lock = threading.Lock()
_host_next: dict[str, float] = {}
_robots: dict[str, robotparser.RobotFileParser | None] = {}
_robots_lock = threading.Lock()


class FetchError(Exception):
    pass


MAX_REDIRECTS = 4


def assert_public_url(url: str) -> None:
    """Refuse non-http(s) URLs and hosts that resolve to loopback/private/link-local/reserved addresses (SSRF guard)."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise FetchError(f"only public http(s) URLs are fetched: {url!r}")
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as e:
        raise FetchError(f"cannot resolve {parsed.hostname}: {e}") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
        if not ip.is_global or ip.is_multicast:  # private, loopback, link-local, CGNAT, reserved...
            raise FetchError(f"refusing to fetch a private/internal address: {parsed.hostname}")


def _wait_for_host(host: str) -> None:
    while True:
        with _host_lock:
            t = time.monotonic()
            nxt = _host_next.get(host, 0.0)
            if t >= nxt:
                _host_next[host] = t + PER_HOST_DELAY_S
                return
            sleep_for = nxt - t
        time.sleep(sleep_for)


def allowed_by_robots(url: str) -> bool:
    p = urlparse(url)
    base = f"{p.scheme}://{p.netloc}"
    with _robots_lock:
        if base not in _robots:
            rp = robotparser.RobotFileParser()
            try:
                _wait_for_host(p.netloc)
                assert_public_url(base)
                r = _session.get(base + "/robots.txt", timeout=HTTP_TIMEOUT_S, allow_redirects=False)
                if r.status_code >= 400:
                    rp = None  # no robots.txt -> allowed
                else:
                    rp.parse(r.text.splitlines())
            except requests.RequestException:
                rp = None
            _robots[base] = rp
        rp = _robots[base]
    return True if rp is None else rp.can_fetch(USER_AGENT, url)


def get(url: str, *, check_robots: bool = True, retries: int = 2, accept: str | None = None,
        timeout: float | None = None, max_bytes: int = MAX_PAGE_BYTES) -> requests.Response:
    """GET with robots check, per-host delay, retry on 429/5xx/network errors."""
    if check_robots and not allowed_by_robots(url):
        raise FetchError(f"blocked by robots.txt: {url}")
    host = urlparse(url).netloc
    headers = {"Accept": accept} if accept else {}
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        _wait_for_host(host)
        try:
            # Follow redirects by hand so every hop is re-checked against the SSRF guard.
            target = url
            for _hop in range(MAX_REDIRECTS + 1):
                assert_public_url(target)
                r = _session.get(target, timeout=timeout or HTTP_TIMEOUT_S, headers=headers, stream=True,
                                 allow_redirects=False)
                if r.is_redirect and r.headers.get("Location"):
                    target = requests.compat.urljoin(target, r.headers["Location"])
                    r.close()
                    continue
                break
            else:
                raise FetchError(f"too many redirects: {url}")
            content = r.raw.read(max_bytes, decode_content=True)
            r._content = content  # type: ignore[attr-defined]
            if r.status_code == 429 or r.status_code >= 500:
                retry_after = r.headers.get("Retry-After", "")
                delay = float(retry_after) if retry_after.isdigit() else 2 ** (attempt + 1)
                last_exc = FetchError(f"HTTP {r.status_code} for {url}")
                time.sleep(min(delay, 30))
                continue
            return r
        except requests.RequestException as e:
            last_exc = e
            time.sleep(2 ** attempt)
    raise FetchError(f"failed after {retries + 1} attempts: {url}: {last_exc}")


def get_json(url: str, **kw):
    r = get(url, accept="application/json", **kw)
    if r.status_code != 200:
        raise FetchError(f"HTTP {r.status_code} for {url}")
    return r.json()
