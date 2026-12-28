"""Shared SSRF-safe HTTP client with bounded body size, retries with jitter, and per-host cooldown."""

from datetime import datetime, timedelta, timezone
import http.client
import ipaddress
import logging
import random
import socket
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, OpenerDirector, Request, build_opener

from app.services.correlation import log_event

logger = logging.getLogger("freelance_mvc")

DEFAULT_MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB ceiling per HTTP response


def is_public_http_url(url: str | None, *, resolve_dns: bool = False) -> bool:
    """Validate http/https URL, blocking localhost, private, loopback, and link-local destinations."""
    if not isinstance(url, str):
        return False
    cleaned = url.strip()
    if not cleaned or "\r" in cleaned or "\n" in cleaned:
        return False
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        return False

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None

    if ip is not None:
        return bool(ip.is_global) and not ip.is_multicast

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme.lower() == "https" else 80), type=socket.SOCK_STREAM)
        except OSError:
            return False
        if not infos:
            return False
        for info in infos:
            resolved_ip_raw = info[4][0].split("%", 1)[0]
            try:
                resolved_ip = ipaddress.ip_address(resolved_ip_raw)
            except ValueError:
                return False
            if not resolved_ip.is_global or resolved_ip.is_multicast:
                return False
    return True


class _SafeRedirectHandler(HTTPRedirectHandler):
    """Reject HTTP redirects pointing at internal, loopback, or cloud-metadata targets."""

    def redirect_request(self, req: Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Request | None:
        if not is_public_http_url(newurl, resolve_dns=True):
            raise URLError(f"Blocked redirect to unsafe destination: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _build_safe_opener() -> OpenerDirector:
    return build_opener(_SafeRedirectHandler())


class HostCooldownTracker:
    """Thread-safe cooldown tracker preventing hammer retries against flaky hosts."""

    def __init__(self, cooldown_seconds: int = 120) -> None:
        self._lock = threading.Lock()
        self._cooldowns: dict[str, datetime] = {}
        self._seconds = cooldown_seconds

    def check(self, url: str) -> None:
        host = (urlparse(url).hostname or url).lower()
        with self._lock:
            until = self._cooldowns.get(host)
            if until and until > datetime.now(timezone.utc):
                raise RuntimeError(f"Host {host} cooldown active until {until.isoformat(timespec='seconds')}")

    def record_failure(self, url: str) -> None:
        host = (urlparse(url).hostname or url).lower()
        with self._lock:
            self._cooldowns[host] = datetime.now(timezone.utc) + timedelta(seconds=self._seconds)


def safe_http_request(
    url: str,
    timeout_seconds: int = 15,
    max_attempts: int = 2,
    *,
    user_agent: str = "FreelanceOutreachMVC/0.1 (personal research tool)",
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    cooldown: HostCooldownTracker | None = None,
) -> str:
    """Execute bounded-size, SSRF-checked HTTP request with backoff + jitter on transient failures."""
    if not is_public_http_url(url, resolve_dns=True):
        raise ValueError(f"Blocked non-public HTTP URL: {url}")
    if cooldown is not None:
        cooldown.check(url)

    hdrs = {"Accept": "text/html,application/xml,application/json", "User-Agent": user_agent}
    if headers:
        hdrs.update(headers)
    req = Request(url, data=data, headers=hdrs, method=method)
    opener = _build_safe_opener()

    for attempt in range(max_attempts):
        try:
            with opener.open(req, timeout=timeout_seconds) as response:
                raw = response.read(max_bytes)
                return raw.decode("utf-8", errors="replace")
        except HTTPError as error:
            retryable = error.code == 429 or 500 <= error.code < 600
            if retryable and cooldown is not None and attempt == max_attempts - 1:
                cooldown.record_failure(url)
            if not retryable or attempt == max_attempts - 1:
                log_event(logger, "http_client_error", level=logging.WARNING, url=url, status_code=error.code)
                raise
        except (URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            if attempt == max_attempts - 1:
                if cooldown is not None:
                    cooldown.record_failure(url)
                log_event(logger, "http_client_failed", level=logging.WARNING, url=url, error=type(exc).__name__)
                raise
        time.sleep((2**attempt) + random.uniform(0.1, 0.45))

    raise RuntimeError(f"Source {url} could not be reached after retries.")
