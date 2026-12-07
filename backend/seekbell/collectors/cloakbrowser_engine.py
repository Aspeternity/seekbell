"""External CloakBrowser (cloakserve CDP) collection engine via Playwright Async API."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import time
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import suppress
from urllib.parse import urljoin, urlsplit

import httpx

from seekbell.collectors.base import (
    CLEANUP_GRACE_SECONDS,
    ENGINE_CLOAKBROWSER,
    ENGINE_LABELS,
    OUTER_TIMEOUT_SLACK,
    CollectionEngine,
    EngineCapabilities,
    EngineCheckResult,
    FetchRequest,
    FetchResult,
    default_engine_config,
    extract_headers,
    installed_package_version,
    is_json_content_type,
    is_rss_content_type,
    looks_like_challenge_html,
    looks_like_html,
    strip_utf8_bom,
    unwrap_browser_document,
    validate_engine_config,
)
from seekbell.domain.errors import SourceFailure
from seekbell.domain.http import retry_after_seconds

logger = logging.getLogger(__name__)

MAX_DISCOVERY_BYTES = 64 * 1024
DEFAULT_QUEUE_WAIT = 2.0
MAX_CLIENT_NAV_HOPS = 12
LIFECYCLE_POLL_INTERVAL = 0.25
REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
MAX_DIAG_STATUS_EVENTS = 16
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_META_REFRESH_RE = re.compile(rb'<meta\b[^>]*http-equiv\s*=\s*["\']?refresh["\']?', re.IGNORECASE)
_CLIENT_NAV_SCRIPT_RE = re.compile(
    rb"(?:window|document|top|self)?\.?location(?:\.href|\.replace|\.assign)?\s*[=(]",
    re.IGNORECASE,
)
CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
NUMERIC_HOST_LABEL_RE = re.compile(r"^(?:0x[0-9a-f]+|[0-9]+)$", re.IGNORECASE)
LICENSE_LIMIT_MARKERS = (
    "session limit",
    "concurrent",
    "exit code 76",
    "exit 76",
    "license",
    "seat limit",
    "too many sessions",
)


def _remaining(deadline: float) -> float:
    return deadline - time.monotonic()


def _extract_raw_header(headers: Mapping[str, str] | None, name: str) -> str | None:
    if not headers:
        return None
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target and isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
    return None


def _is_http_redirect(
    status: int | None,
    location: str | None,
    *,
    req=None,
    raw_headers: Mapping[str, str] | None = None,
) -> bool:
    if status is None or status not in REDIRECT_STATUS_CODES:
        return False
    if location:
        return True
    if _extract_raw_header(raw_headers, "non-authoritative-reason"):
        return True
    return getattr(req, "redirected_to", None) is not None


def _sanitize_url_for_log(raw_url: str | None) -> str:
    if not raw_url:
        return "-"
    cleaned = re.sub(r"[\r\n\t]+", " ", str(raw_url)).strip()
    if not cleaned:
        return "-"
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return "<invalid-url>"
    if parsed.scheme and parsed.scheme.lower() not in ("http", "https"):
        return f"{parsed.scheme.lower()}:<redacted>"
    host = (parsed.hostname or "").lower()
    port = None
    with suppress(ValueError):
        port = parsed.port
    netloc = ""
    if host:
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        default_port = (
            443
            if parsed.scheme.lower() == "https"
            else (80 if parsed.scheme.lower() == "http" else None)
        )
        netloc = f"{host}:{port}" if (port and port != default_port) else host
    path = parsed.path or ("/" if netloc else "")
    if parsed.scheme and netloc:
        prefix = f"{parsed.scheme.lower()}://{netloc}"
    elif netloc and cleaned.startswith("//"):
        prefix = f"//{netloc}"
    else:
        prefix = netloc
    suffix = "?<redacted>" if parsed.query else ""
    result = f"{prefix}{path}{suffix}"
    return result[:200] if result else "-"


def _sanitize_header_for_log(value: str | None, *, max_len: int = 80) -> str:
    if not value:
        return "-"
    cleaned = re.sub(r"[\r\n\t]+", " ", str(value)).strip()
    return cleaned[:max_len] if cleaned else "-"


def _sanitize_nav_error_for_log(raw: object) -> str:
    if raw is None:
        return "-"
    if isinstance(raw, Mapping):
        text = str(raw.get("errorText") or raw.get("message") or "")
    else:
        text = str(raw)
    cleaned = re.sub(r"[\r\n\t]+", " ", text).strip()
    if "Call log:" in cleaned:
        cleaned = cleaned.split("Call log:", 1)[0].strip()
    if not cleaned:
        return "-"
    cleaned = _URL_IN_TEXT_RE.sub(lambda match: _sanitize_url_for_log(match.group(0)), cleaned)
    return cleaned[:160]


def _parse_ip_address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    raw = host.strip("[]")
    try:
        ip = ipaddress.ip_address(raw)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        return ip
    except ValueError:
        pass
    # Catch integer / hex / octal IPv4 obfuscation (e.g., 2130706433, 0x7f000001, 0177.0.0.1).
    labels = raw.split(".")
    if labels and len(labels) <= 4 and all(NUMERIC_HOST_LABEL_RE.match(p) for p in labels):
        try:
            values = [int(p, 0) for p in labels]
        except ValueError:
            return ipaddress.ip_address("127.0.0.1")
        if len(values) == 1 and 0 <= values[0] <= 0xFFFFFFFF:
            return ipaddress.IPv4Address(values[0])
        if len(values) == 4 and all(0 <= v <= 255 for v in values):
            return ipaddress.IPv4Address(
                (values[0] << 24) | (values[1] << 16) | (values[2] << 8) | values[3]
            )
        # Non-standard 2/3-part numeric IP (e.g., 127.1): treat conservatively as local/blocked.
        return ipaddress.ip_address("127.0.0.1")
    return None


def _is_private_or_local_host(hostname: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    if not host:
        return True
    # Single-label hostnames (e.g. localhost, cloakbrowser, metadata) are always internal.
    if "." not in host:
        return True
    if host in ("localhost", "ip6-localhost", "ip6-loopback") or host.endswith(
        (".local", ".internal", ".localhost", ".localdomain", ".home.arpa")
    ):
        return True
    ip = _parse_ip_address(host)
    if ip is None:
        return False
    if isinstance(ip, ipaddress.IPv4Address) and ip in CGNAT_NETWORK:
        return True
    return bool(
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _validate_ws_url(cdp_base: str, ws_url: str) -> str:
    """Ensure the CDP WebSocket URL stays on the exact configured CloakBrowser host/port."""
    base = urlsplit(cdp_base)
    parsed = urlsplit(ws_url)
    expected_scheme = "wss" if base.scheme == "https" else "ws"
    base_port = base.port or (443 if base.scheme == "https" else 80)
    ws_port = parsed.port or (443 if parsed.scheme == "wss" else 80)
    if (
        parsed.scheme != expected_scheme
        or (parsed.hostname or "").lower() != (base.hostname or "").lower()
        or ws_port != base_port
        or parsed.username is not None
        or parsed.password is not None
        or not (parsed.path.startswith("/devtools/") or parsed.path.startswith("/fingerprint/"))
    ):
        raise SourceFailure("cdp_connect_failed", engine=ENGINE_CLOAKBROWSER)
    return ws_url


def _looks_like_license_error(text: str) -> bool:
    lower = text.lower()
    return any(marker in lower for marker in LICENSE_LIMIT_MARKERS)


async def _read_bounded_json(response: httpx.Response, limit: int = MAX_DISCOVERY_BYTES) -> dict:
    try:
        declared = int(response.headers.get("content-length", "0"))
    except ValueError:
        declared = 0
    if declared > limit:
        raise ValueError("discovery_too_large")
    if response.is_stream_consumed:
        raw = response.content
        if len(raw) > limit:
            raise ValueError("discovery_too_large")
    else:
        chunks, size = [], 0
        async for chunk in response.aiter_raw(chunk_size=16 * 1024):
            size += len(chunk)
            if size > limit:
                raise ValueError("discovery_too_large")
            chunks.append(chunk)
        raw = b"".join(chunks)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("invalid_json_object")
    return data


async def _default_playwright_start():
    from playwright.async_api import async_playwright

    manager = async_playwright()
    return await manager.start()


async def _await_shielded(task: asyncio.Task, max_wait: float) -> bool:
    """Wait for `task` to finish (up to `max_wait`), absorbing CancelledError so teardown completes.

    Returns True if the caller was cancelled (once or repeatedly) while waiting. Callers MUST
    re-raise asyncio.CancelledError once their own critical teardown (e.g. slot release) finishes.
    """
    cancelled = False
    end = time.monotonic() + max(0.05, max_wait)

    async def _drain_after_cancel() -> None:
        nonlocal cancelled
        drain_end = time.monotonic() + 0.2
        while not task.done():
            drain_left = drain_end - time.monotonic()
            if drain_left <= 0:
                break
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=drain_left)
            except asyncio.CancelledError:
                cancelled = True
            except (TimeoutError, Exception):
                break

    while not task.done():
        left = end - time.monotonic()
        if left <= 0:
            task.cancel()
            await _drain_after_cancel()
            break
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=left)
        except TimeoutError:
            task.cancel()
            await _drain_after_cancel()
            break
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break

    if task.done():
        if not task.cancelled():
            with suppress(Exception):
                task.exception()
    else:

        def _consume_later(done_task: asyncio.Task) -> None:
            if not done_task.cancelled():
                with suppress(Exception):
                    done_task.exception()

        task.add_done_callback(_consume_later)
    return cancelled


async def _reap_tasks(tasks: tuple[asyncio.Task, ...], max_wait: float) -> bool:
    """Cancel and reap any still-pending child tasks while preserving caller cancellation."""
    pending_children = [t for t in tasks if not t.done()]
    for child in pending_children:
        child.cancel()
    reap_cancelled = False
    if pending_children:

        async def _reap_pending() -> None:
            await asyncio.gather(*pending_children, return_exceptions=True)

        reap = asyncio.create_task(_reap_pending())
        reap_cancelled = await _await_shielded(reap, max_wait)
    for child in tasks:
        if child.done() and not child.cancelled():
            with suppress(Exception):
                child.exception()
    return reap_cancelled


class CloakBrowserEngine(CollectionEngine):
    """Connects to an external cloakserve CDP endpoint with isolated temporary contexts."""

    id = ENGINE_CLOAKBROWSER
    capabilities = EngineCapabilities(
        engine_id=ENGINE_CLOAKBROWSER,
        label=ENGINE_LABELS[ENGINE_CLOAKBROWSER],
        builtin=False,
        formats=("rss", "json"),
        geoip=True,
        concurrency_limit=True,
    )

    def __init__(
        self,
        *,
        transport=None,
        playwright_factory: Callable | None = None,
        clock: Callable[[], float] = time.time,
        queue_wait_timeout: float = DEFAULT_QUEUE_WAIT,
        cleanup_grace: float = CLEANUP_GRACE_SECONDS,
        allow_local_targets: bool = False,
    ):
        self.clock = clock
        self._transport = transport
        self._http_client: httpx.AsyncClient | None = None
        self._playwright_factory = playwright_factory or _default_playwright_start
        self._playwright = None
        self._pw_lock = asyncio.Lock()
        self._active = 0
        self._waiters: deque[asyncio.Future[None]] = deque()
        self._closed = False
        self._queue_wait_timeout = queue_wait_timeout
        self._cleanup_grace = cleanup_grace
        self._allow_local_targets = allow_local_targets
        self.last_browser_version: str | None = None

    @property
    def _http(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                transport=self._transport,
                trust_env=False,
                follow_redirects=False,
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
            )
        return self._http_client

    def total_timeout(self, config: Mapping | None) -> float:
        merged = {**default_engine_config(self.id), **dict(config or {})}
        try:
            fetch_timeout = int(merged.get("fetch_timeout", 60))
        except (TypeError, ValueError):
            fetch_timeout = 60
        fetch_timeout = max(10, min(120, fetch_timeout))
        return float(fetch_timeout) + self._cleanup_grace + OUTER_TIMEOUT_SLACK

    def _classify_browser_error(
        self,
        error: Exception,
        *,
        phase: str,
        started: float,
        connect_ms: int | None = None,
        page_started: float | None = None,
    ) -> SourceFailure:
        total_ms = max(0, int((time.monotonic() - started) * 1000))
        page_ms = (
            max(0, int((time.monotonic() - page_started) * 1000))
            if page_started is not None
            else None
        )
        text = str(error).lower()
        if _looks_like_license_error(text):
            code = "license_concurrency_limit"
        elif isinstance(error, TimeoutError) or "timeout" in text:
            code = "engine_unreachable" if phase == "connect" else "page_load_timeout"
        else:
            code = "cdp_connect_failed"
        return SourceFailure(
            code,
            engine=self.id,
            duration_ms=total_ms,
            connect_ms=connect_ms,
            page_ms=page_ms,
        )

    async def _ensure_playwright(self, connect_deadline: float, started: float):
        if self._playwright is not None:
            return self._playwright
        left = _remaining(connect_deadline)
        if left <= 0:
            raise SourceFailure(
                "engine_unreachable",
                engine=self.id,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            )
        try:
            await asyncio.wait_for(self._pw_lock.acquire(), timeout=max(0.05, left))
        except TimeoutError:
            raise SourceFailure(
                "engine_unreachable",
                engine=self.id,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            ) from None
        try:
            if self._closed:
                raise SourceFailure("task_cancelled", engine=self.id)
            if self._playwright is None:
                left = _remaining(connect_deadline)
                if left <= 0:
                    raise SourceFailure(
                        "engine_unreachable",
                        engine=self.id,
                        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                    )
                try:
                    self._playwright = await asyncio.wait_for(
                        self._playwright_factory(), timeout=max(0.05, left)
                    )
                except SourceFailure:
                    raise
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    raise self._classify_browser_error(
                        error, phase="connect", started=started
                    ) from None
            return self._playwright
        finally:
            self._pw_lock.release()

    async def _acquire_slot(self, max_concurrency: int, wait_budget: float, started: float) -> None:
        wait_deadline = time.monotonic() + max(0.0, wait_budget)
        loop = asyncio.get_running_loop()
        while self._active >= max_concurrency:
            if self._closed:
                raise SourceFailure("task_cancelled", engine=self.id)
            left = wait_deadline - time.monotonic()
            if left <= 0:
                raise SourceFailure(
                    "browser_busy",
                    engine=self.id,
                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                )
            waiter: asyncio.Future[None] = loop.create_future()
            self._waiters.append(waiter)
            try:
                await asyncio.wait_for(waiter, timeout=left)
            except TimeoutError:
                raise SourceFailure(
                    "browser_busy",
                    engine=self.id,
                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                ) from None
            finally:
                with suppress(ValueError):
                    self._waiters.remove(waiter)
        if self._closed:
            raise SourceFailure("task_cancelled", engine=self.id)
        self._active += 1

    def _release_slot(self) -> None:
        """Synchronous, uncancellable slot release called strictly after cleanup finishes."""
        self._active = max(0, self._active - 1)
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)
                break

    async def _probe_root(self, cdp_url: str, timeout: float) -> dict | None:
        """Non-destructive cloakserve GET /: inspect status without launching Chrome."""
        if timeout <= 0:
            return None
        try:
            async with asyncio.timeout(max(0.1, timeout)):
                async with self._http.stream(
                    "GET",
                    cdp_url + "/",
                    timeout=httpx.Timeout(timeout, connect=timeout),
                    headers={"Accept": "application/json", "Accept-Encoding": "identity"},
                ) as response:
                    if response.status_code != 200:
                        return None
                    return await _read_bounded_json(response)
        except Exception:
            return None

    async def _discover_cdp(
        self, cdp_url: str, *, geoip: bool, connect_deadline: float, started: float
    ) -> tuple[str, str | None]:
        """Call /json/version (with ?geoip=true per official cloakserve protocol)."""
        left = _remaining(connect_deadline)
        if left <= 0:
            raise SourceFailure(
                "engine_unreachable",
                engine=self.id,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            )
        url = f"{cdp_url}/json/version" + ("?geoip=true" if geoip else "")
        try:
            async with asyncio.timeout(max(0.05, left)):
                async with self._http.stream(
                    "GET",
                    url,
                    timeout=httpx.Timeout(left, connect=left),
                    headers={"Accept": "application/json", "Accept-Encoding": "identity"},
                ) as response:
                    elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
                    if response.status_code != 200:
                        if response.is_stream_consumed:
                            text_body = response.content[:4096].decode("utf-8", errors="ignore")
                        else:
                            sample = bytearray()
                            async for chunk in response.aiter_raw(chunk_size=4096):
                                sample.extend(chunk[: 4096 - len(sample)])
                                if len(sample) >= 4096:
                                    break
                            text_body = sample.decode("utf-8", errors="ignore")
                        code = (
                            "license_concurrency_limit"
                            if response.status_code in (402, 429, 502, 503)
                            and _looks_like_license_error(text_body)
                            else "cdp_connect_failed"
                        )
                        raise SourceFailure(
                            code,
                            engine=self.id,
                            http_status=response.status_code,
                            duration_ms=elapsed_ms,
                        )
                    payload = await _read_bounded_json(response)
        except SourceFailure:
            raise
        except asyncio.CancelledError:
            raise
        except (TimeoutError, httpx.TimeoutException, httpx.HTTPError, OSError):
            raise SourceFailure(
                "engine_unreachable",
                engine=self.id,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            ) from None
        except Exception:
            raise SourceFailure(
                "cdp_connect_failed",
                engine=self.id,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            ) from None

        ws_raw = payload.get("webSocketDebuggerUrl")
        browser_ver = payload.get("Browser") if isinstance(payload.get("Browser"), str) else None
        if not isinstance(ws_raw, str) or not ws_raw:
            raise SourceFailure(
                "cdp_connect_failed",
                engine=self.id,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            )
        ws_url = _validate_ws_url(cdp_url, ws_raw)
        if browser_ver:
            self.last_browser_version = browser_ver
        return ws_url, browser_ver

    async def _connect_cdp(self, ws_url: str, connect_deadline: float, started: float):
        pw = await self._ensure_playwright(connect_deadline, started)
        left = _remaining(connect_deadline)
        if left <= 0:
            raise SourceFailure(
                "engine_unreachable",
                engine=self.id,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            )
        timeout_ms = max(200, int(left * 1000))
        try:
            return await asyncio.wait_for(
                pw.chromium.connect_over_cdp(ws_url, timeout=timeout_ms),
                timeout=max(0.05, left),
            )
        except SourceFailure:
            raise
        except asyncio.CancelledError:
            raise
        except Exception as error:
            raise self._classify_browser_error(error, phase="connect", started=started) from None

    def _route_allowed(
        self,
        target_url: str,
        req_url: str,
        *,
        is_nav: bool,
        res_type: str,
        is_main_frame: bool = True,
    ) -> bool:
        target = urlsplit(target_url)
        current = urlsplit(req_url)
        if not self._allow_local_targets and current.scheme != "https":
            return False
        if current.scheme not in ("http", "https"):
            return False
        if not current.hostname or current.username is not None or current.password is not None:
            return False
        target_host = (target.hostname or "").lower().rstrip(".")
        current_host = current.hostname.lower().rstrip(".")
        target_port = target.port or (443 if target.scheme == "https" else 80)
        current_port = current.port or (443 if current.scheme == "https" else 80)
        if is_nav and is_main_frame:
            if not self._allow_local_targets and _is_private_or_local_host(current_host):
                return False
            return (
                current.scheme == target.scheme
                and current_host == target_host
                and current_port == target_port
            )
        if (
            self._allow_local_targets
            and current_host == target_host
            and current_port == target_port
        ):
            return True
        # Allow normal public browser subresources and subframes while strictly blocking
        # private, loopback, link-local, metadata, and internal hosts (SSRF boundary).
        return not _is_private_or_local_host(current_host)

    @staticmethod
    def _has_client_redirect_cue(body: bytes) -> bool:
        sample = body[:65536]
        return bool(_META_REFRESH_RE.search(sample) or _CLIENT_NAV_SCRIPT_RE.search(sample))

    async def fetch(self, request: FetchRequest, config: Mapping | None) -> FetchResult:
        started = time.monotonic()
        try:
            validated = validate_engine_config(self.id, dict(config or {}), enabled=True)
        except ValueError:
            raise SourceFailure("engine_not_configured", engine=self.id, duration_ms=0) from None

        cdp_url = validated["cdp_url"]
        geoip = validated["geoip"]
        connect_timeout = float(validated["connect_timeout"])
        fetch_timeout = float(validated["fetch_timeout"])
        max_concurrency = int(validated["max_concurrency"])
        deadline = started + fetch_timeout

        wait_budget = min(self._queue_wait_timeout, connect_timeout, max(0.0, _remaining(deadline)))
        await self._acquire_slot(max_concurrency, wait_budget, started)

        browser = context = page = cdp = None
        popup_tasks: set[asyncio.Task] = set()
        connect_ms: int | None = None
        page_ms: int | None = None
        page_started: float | None = None
        try:
            left = _remaining(deadline)
            if left <= 0:
                raise SourceFailure(
                    "page_load_timeout",
                    engine=self.id,
                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                )
            connect_started = time.monotonic()
            # Discovery, Playwright startup, and CDP handshake share ONE strict connect deadline.
            connect_deadline = min(deadline, connect_started + connect_timeout)
            ws_url, _ = await self._discover_cdp(
                cdp_url, geoip=geoip, connect_deadline=connect_deadline, started=started
            )
            browser = await self._connect_cdp(ws_url, connect_deadline, started)
            connect_ms = max(0, int((time.monotonic() - connect_started) * 1000))

            page_started = time.monotonic()
            nav_responses: list[object] = []
            nav_response_event = asyncio.Event()
            nav_failed_event = asyncio.Event()
            nav_failed_reason: list[str | None] = [None]
            pending_redirect: list[dict[str, object] | None] = [None]
            diag_status_trail: list[str] = []
            diag_state: dict[str, object] = {
                "status": None,
                "location": None,
                "content_type": None,
                "final_url": request.url,
                "nav_failure": None,
                "hop": 0,
            }
            # Best-effort early abort on redirect/oversize via CDP Network events & buffer caps;
            # authoritative size enforcement also runs after response.body().
            oversize = asyncio.Event()
            unsafe_redirect = asyncio.Event()
            doc_request_id: list[str | None] = [None]
            received_bytes = [0]
            main_frame_id: str | None = None

            def _record_status_event(
                *,
                source: str,
                status: int | None,
                url: str | None = None,
                location: str | None = None,
                content_type: str | None = None,
            ) -> None:
                if status is not None:
                    diag_state["status"] = status
                    token = f"{source}:{status}"
                    if len(diag_status_trail) < MAX_DIAG_STATUS_EVENTS:
                        diag_status_trail.append(token)
                    elif diag_status_trail and not diag_status_trail[-1].startswith("...+"):
                        diag_status_trail.append("...+truncated")
                if url:
                    diag_state["final_url"] = url
                diag_state["location"] = location
                diag_state["content_type"] = content_type
                logger.debug(
                    "CloakBrowser nav event website=%s source=%s status=%s location=%s "
                    "content_type=%s url=%s",
                    request.website_id,
                    source,
                    status,
                    _sanitize_url_for_log(location),
                    _sanitize_header_for_log(content_type),
                    _sanitize_url_for_log(url),
                )

            def _log_fetch_outcome(
                *,
                level: int,
                code: str,
                stage: str,
                status: int | None = None,
                location: str | None = None,
                content_type: str | None = None,
                final_url: str | None = None,
                nav_failure: object = None,
                hop: int | None = None,
                use_state_meta: bool = True,
            ) -> None:
                eff_status = status if status is not None else diag_state["status"]
                eff_location = (
                    location
                    if (location is not None or not use_state_meta)
                    else diag_state["location"]
                )
                eff_ct = (
                    content_type
                    if (content_type is not None or not use_state_meta)
                    else diag_state["content_type"]
                )
                eff_url = final_url if final_url is not None else diag_state["final_url"]
                eff_nav_fail = nav_failure if nav_failure is not None else diag_state["nav_failure"]
                eff_hop = hop if hop is not None else diag_state["hop"]
                cur_total_ms = max(0, int((time.monotonic() - started) * 1000))
                cur_page_ms = (
                    max(0, int((time.monotonic() - page_started) * 1000))
                    if page_started is not None
                    else None
                )
                trail = "->".join(diag_status_trail) if diag_status_trail else "-"
                logger.log(
                    level,
                    "CloakBrowser fetch outcome website=%s code=%s stage=%s hop=%s status=%s "
                    "status_trail=%s location=%s content_type=%s final_url=%s nav_failure=%s "
                    "duration_ms=%d page_ms=%s",
                    request.website_id,
                    code,
                    stage,
                    eff_hop,
                    eff_status,
                    trail,
                    _sanitize_url_for_log(eff_location if isinstance(eff_location, str) else None),
                    _sanitize_header_for_log(eff_ct if isinstance(eff_ct, str) else None),
                    _sanitize_url_for_log(eff_url if isinstance(eff_url, str) else None),
                    _sanitize_nav_error_for_log(eff_nav_fail),
                    cur_total_ms,
                    cur_page_ms,
                )

            try:
                # Preserve the external browser's native window/viewport configuration instead of
                # forcing Playwright's synthetic 1280x720 viewport override.
                try:
                    context = await browser.new_context(
                        ignore_https_errors=False,
                        no_viewport=True,
                    )
                except TypeError:
                    context = await browser.new_context(
                        ignore_https_errors=False,
                    )

                def _is_main_frame_request(req, *, fail_closed: bool = True) -> bool:
                    main_frame = getattr(page, "main_frame", None) if page is not None else None
                    if main_frame is None:
                        return True
                    try:
                        req_frame = req.frame
                    except Exception:
                        # Playwright raises when a popup's initial navigation arrives before
                        # its Frame object is created. Route checks fail closed, while
                        # response/failure listeners ignore unowned frames.
                        return fail_closed
                    if req_frame is None:
                        return fail_closed
                    return req_frame == main_frame

                async def handle_route(route):
                    req = route.request
                    is_main = _is_main_frame_request(req, fail_closed=True)
                    allowed = self._route_allowed(
                        request.url,
                        req.url,
                        is_nav=req.is_navigation_request(),
                        res_type=req.resource_type,
                        is_main_frame=is_main,
                    )
                    with suppress(Exception):
                        if allowed:
                            await route.continue_()
                        else:
                            await route.abort("blockedbyclient")

                if hasattr(context, "route"):
                    await context.route("**/*", handle_route)
                page = await context.new_page()
                if not hasattr(context, "route") and hasattr(page, "route"):
                    await page.route("**/*", handle_route)

                # Attach popup guard AFTER creating `page` and guard explicit ownership so
                # Playwright's own `context.on("page")` emission for `new_page()` never closes
                # the primary collection page.
                closed_extras: set[int] = set()

                def _close_extra_page(extra_page):
                    if extra_page is None or extra_page is page:
                        return
                    key = id(extra_page)
                    if key in closed_extras:
                        return
                    closed_extras.add(key)

                    async def _close_popup():
                        with suppress(Exception):
                            await extra_page.close()

                    t = asyncio.create_task(_close_popup())
                    popup_tasks.add(t)
                    t.add_done_callback(popup_tasks.discard)

                def _on_page_response(resp):
                    req = getattr(resp, "request", None)
                    if req is None:
                        return
                    is_nav = getattr(req, "is_navigation_request", None)
                    if callable(is_nav) and not is_nav():
                        return
                    if not _is_main_frame_request(req, fail_closed=False):
                        return
                    raw_headers = getattr(resp, "headers", None)
                    status = None
                    with suppress(TypeError, ValueError):
                        raw_status = getattr(resp, "status", None)
                        if raw_status is not None:
                            status = int(raw_status)
                    location = _extract_raw_header(raw_headers, "location")
                    content_type = _extract_raw_header(raw_headers, "content-type")
                    resp_url = getattr(resp, "url", None)
                    is_redirect = _is_http_redirect(
                        status, location, req=req, raw_headers=raw_headers
                    )
                    _record_status_event(
                        source="redirect" if is_redirect else "response",
                        status=status,
                        url=resp_url,
                        location=location,
                        content_type=content_type,
                    )
                    if is_redirect:
                        # Intermediate HTTP 3xx redirect hop: browser is actively following
                        # Location. Track for diagnostics/waiters without waking final-response
                        # selection prematurely.
                        pending_redirect[0] = {
                            "status": status,
                            "url": resp_url,
                            "location": location,
                            "content_type": content_type,
                            "request": req,
                        }
                        return
                    pending_redirect[0] = None
                    nav_failed_event.clear()
                    nav_failed_reason[0] = None
                    nav_responses.append(resp)
                    nav_response_event.set()

                def _on_page_request_failed(req):
                    if req is None:
                        return
                    is_nav = getattr(req, "is_navigation_request", None)
                    if callable(is_nav) and not is_nav():
                        return
                    if not _is_main_frame_request(req, fail_closed=False):
                        return
                    raw_failure = getattr(req, "failure", None)
                    if callable(raw_failure):
                        with suppress(Exception):
                            raw_failure = raw_failure()
                    reason = _sanitize_nav_error_for_log(raw_failure)
                    if reason == "-":
                        return
                    diag_state["nav_failure"] = reason
                    logger.debug(
                        "CloakBrowser nav request failed website=%s url=%s reason=%s",
                        request.website_id,
                        _sanitize_url_for_log(getattr(req, "url", None)),
                        reason,
                    )
                    upper = reason.upper()
                    if "ERR_ABORTED" not in upper and "ERR_BLOCKED_BY_CLIENT" not in upper:
                        nav_failed_reason[0] = reason
                        nav_failed_event.set()

                if hasattr(context, "on"):
                    context.on("page", _close_extra_page)
                if hasattr(page, "on"):
                    page.on("popup", _close_extra_page)
                    page.on("response", _on_page_response)
                    page.on("requestfailed", _on_page_request_failed)
                for existing in list(getattr(context, "pages", ()) or ()):
                    if existing is not page:
                        _close_extra_page(existing)
            except SourceFailure:
                raise
            except asyncio.CancelledError:
                raise
            except Exception as error:
                raise self._classify_browser_error(
                    error,
                    phase="page",
                    started=started,
                    connect_ms=connect_ms,
                    page_started=page_started,
                ) from None

            if hasattr(context, "new_cdp_session"):
                try:
                    cdp = await context.new_cdp_session(page)
                    try:
                        await cdp.send(
                            "Network.enable",
                            {
                                "maxResourceBufferSize": request.max_bytes + 65536,
                                "maxTotalBufferSize": max(
                                    request.max_bytes * 2, request.max_bytes + 262144
                                ),
                            },
                        )
                    except TypeError:
                        await cdp.send("Network.enable")
                    with suppress(Exception):
                        tree = await cdp.send("Page.getFrameTree")
                        if isinstance(tree, Mapping):
                            fid = (tree.get("frameTree") or {}).get("frame", {}).get("id")
                            if isinstance(fid, str) and fid:
                                main_frame_id = fid
                    with suppress(TypeError):
                        await cdp.send(
                            "Fetch.enable",
                            {
                                "patterns": [
                                    {
                                        "resourceType": "Document",
                                        "requestStage": "Response",
                                    }
                                ]
                            },
                        )
                except SourceFailure:
                    raise
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    raise self._classify_browser_error(
                        error,
                        phase="page",
                        started=started,
                        connect_ms=connect_ms,
                        page_started=page_started,
                    ) from None

                def _is_main_cdp_frame(params) -> bool:
                    if main_frame_id is None:
                        return True
                    fid = params.get("frameId")
                    return fid is None or fid == main_frame_id

                def on_fetch_paused(params):
                    req_id = params.get("requestId")
                    if not req_id:
                        return
                    is_main = _is_main_cdp_frame(params)
                    status_code = int(params.get("responseStatusCode") or 0)
                    resp_headers = {
                        str(h.get("name", "")).lower(): str(h.get("value", ""))
                        for h in (params.get("responseHeaders") or ())
                        if isinstance(h, Mapping)
                    }
                    origin_url = (params.get("request") or {}).get("url") or request.url
                    location = (resp_headers.get("location") or "").strip() or None
                    resp_ct = (resp_headers.get("content-type") or "").strip() or None
                    fail_reason: str | None = None
                    if 300 <= status_code < 400 and location:
                        next_url = urljoin(origin_url, location)
                        if not self._route_allowed(
                            request.url,
                            next_url,
                            is_nav=True,
                            res_type="document",
                            is_main_frame=is_main,
                        ):
                            if is_main:
                                unsafe_redirect.set()
                            fail_reason = "BlockedByClient"
                    if fail_reason is None and is_main and "content-length" in resp_headers:
                        try:
                            if int(resp_headers["content-length"]) > request.max_bytes:
                                oversize.set()
                                fail_reason = "BlockedByClient"
                        except (TypeError, ValueError):
                            pass
                    if is_main:
                        _record_status_event(
                            source="cdp_fetch",
                            status=status_code or None,
                            url=origin_url,
                            location=location,
                            content_type=resp_ct,
                        )
                        if (
                            fail_reason is None
                            and status_code in REDIRECT_STATUS_CODES
                            and location
                        ):
                            pending_redirect[0] = {
                                "status": status_code,
                                "url": origin_url,
                                "location": location,
                                "content_type": resp_ct,
                                "request": None,
                            }

                    async def _resume_fetch():
                        with suppress(Exception):
                            if fail_reason is not None:
                                await cdp.send(
                                    "Fetch.failRequest",
                                    {"requestId": req_id, "errorReason": fail_reason},
                                )
                            else:
                                await cdp.send("Fetch.continueResponse", {"requestId": req_id})

                    t = asyncio.create_task(_resume_fetch())
                    popup_tasks.add(t)
                    t.add_done_callback(popup_tasks.discard)

                def on_request_will_be_sent(params):
                    if params.get("type") != "Document" or not _is_main_cdp_frame(params):
                        return
                    req_id = params.get("requestId")
                    target_hop = (params.get("request") or {}).get("url") or ""
                    redir_resp = params.get("redirectResponse")
                    if redir_resp:
                        if not self._route_allowed(
                            request.url,
                            target_hop,
                            is_nav=True,
                            res_type="document",
                            is_main_frame=True,
                        ):
                            unsafe_redirect.set()
                        elif isinstance(redir_resp, Mapping):
                            redir_status = None
                            with suppress(TypeError, ValueError):
                                if redir_resp.get("status") is not None:
                                    redir_status = int(redir_resp["status"])
                            redir_headers = (
                                redir_resp.get("headers")
                                if isinstance(redir_resp.get("headers"), Mapping)
                                else None
                            )
                            redir_loc = _extract_raw_header(redir_headers, "location") or (
                                target_hop or None
                            )
                            redir_ct = _extract_raw_header(redir_headers, "content-type")
                            if redir_status in REDIRECT_STATUS_CODES:
                                pending_redirect[0] = {
                                    "status": redir_status,
                                    "url": redir_resp.get("url") or request.url,
                                    "location": redir_loc,
                                    "content_type": redir_ct,
                                    "request": None,
                                }
                        if doc_request_id[0] is None or req_id == doc_request_id[0]:
                            doc_request_id[0] = req_id
                            received_bytes[0] = 0
                    else:
                        if target_hop and not self._route_allowed(
                            request.url,
                            target_hop,
                            is_nav=True,
                            res_type="document",
                            is_main_frame=True,
                        ):
                            unsafe_redirect.set()
                        if doc_request_id[0] != req_id:
                            doc_request_id[0] = req_id
                            received_bytes[0] = 0

                def on_response_received(params):
                    if not _is_main_cdp_frame(params):
                        return
                    req_id = params.get("requestId")
                    if params.get("type") != "Document" and (
                        doc_request_id[0] is None or req_id != doc_request_id[0]
                    ):
                        return
                    if doc_request_id[0] != req_id:
                        doc_request_id[0] = req_id
                        received_bytes[0] = 0
                    headers = params.get("response", {}).get("headers") or {}
                    for key, value in headers.items():
                        if str(key).lower() == "content-length":
                            try:
                                if int(value) > request.max_bytes:
                                    oversize.set()
                            except (TypeError, ValueError):
                                pass

                def on_data_received(params):
                    if (
                        doc_request_id[0] is not None
                        and params.get("requestId") != doc_request_id[0]
                    ):
                        return
                    delta = max(
                        int(params.get("dataLength") or 0),
                        int(params.get("encodedDataLength") or 0),
                    )
                    received_bytes[0] += delta
                    if received_bytes[0] > request.max_bytes:
                        oversize.set()

                def on_loading_finished(params):
                    if (
                        doc_request_id[0] is not None
                        and params.get("requestId") != doc_request_id[0]
                    ):
                        return
                    # CDP loadingFinished.encodedDataLength includes HTTP response headers, so
                    # allow 64 KiB header headroom here while dataReceived/body() enforce exact
                    # request.max_bytes.
                    if int(params.get("encodedDataLength") or 0) > request.max_bytes + 65536:
                        oversize.set()

                def on_loading_failed(params):
                    if doc_request_id[0] is None or params.get("requestId") != doc_request_id[0]:
                        return
                    error_text = _sanitize_nav_error_for_log(params.get("errorText"))
                    canceled = bool(params.get("canceled"))
                    if error_text != "-":
                        diag_state["nav_failure"] = error_text
                        logger.debug(
                            "CloakBrowser CDP loadingFailed website=%s canceled=%s reason=%s",
                            request.website_id,
                            canceled,
                            error_text,
                        )
                    upper = error_text.upper()
                    if (
                        not canceled
                        and error_text != "-"
                        and "ERR_ABORTED" not in upper
                        and "ERR_BLOCKED_BY_CLIENT" not in upper
                    ):
                        nav_failed_reason[0] = error_text
                        nav_failed_event.set()

                cdp.on("Fetch.requestPaused", on_fetch_paused)
                cdp.on("Network.requestWillBeSent", on_request_will_be_sent)
                cdp.on("Network.responseReceived", on_response_received)
                cdp.on("Network.dataReceived", on_data_received)
                cdp.on("Network.loadingFinished", on_loading_finished)
                cdp.on("Network.loadingFailed", on_loading_failed)

            left = _remaining(deadline)
            if left <= 0:
                raise SourceFailure(
                    "page_load_timeout",
                    engine=self.id,
                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                    connect_ms=connect_ms,
                )

            goto_task = asyncio.create_task(
                page.goto(
                    request.url,
                    wait_until="domcontentloaded",
                    timeout=max(500, int(left * 1000)),
                )
            )
            oversize_task = asyncio.create_task(oversize.wait())
            redirect_task = asyncio.create_task(unsafe_redirect.wait())
            all_tasks = (goto_task, oversize_task, redirect_task)
            try:
                done, _ = await asyncio.wait(
                    set(all_tasks),
                    timeout=left + 0.25,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if unsafe_redirect.is_set():
                    _log_fetch_outcome(level=logging.WARNING, code="http_302", stage="goto")
                    raise SourceFailure(
                        "http_302",
                        engine=self.id,
                        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                        connect_ms=connect_ms,
                        page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                    )
                if oversize.is_set() or received_bytes[0] > request.max_bytes:
                    _log_fetch_outcome(
                        level=logging.WARNING, code="response_too_large", stage="goto"
                    )
                    raise SourceFailure(
                        "response_too_large",
                        engine=self.id,
                        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                        connect_ms=connect_ms,
                        page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                    )
                if goto_task not in done:
                    _log_fetch_outcome(
                        level=logging.WARNING, code="page_load_timeout", stage="goto"
                    )
                    raise SourceFailure(
                        "page_load_timeout",
                        engine=self.id,
                        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                        connect_ms=connect_ms,
                        page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                    )
                response = goto_task.result()
            except SourceFailure:
                raise
            except asyncio.CancelledError:
                raise
            except Exception as error:
                if unsafe_redirect.is_set():
                    _log_fetch_outcome(
                        level=logging.WARNING,
                        code="http_302",
                        stage="goto",
                        nav_failure=error,
                    )
                    raise SourceFailure(
                        "http_302",
                        engine=self.id,
                        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                        connect_ms=connect_ms,
                        page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                    ) from None
                if oversize.is_set() or received_bytes[0] > request.max_bytes:
                    _log_fetch_outcome(
                        level=logging.WARNING,
                        code="response_too_large",
                        stage="goto",
                        nav_failure=error,
                    )
                    raise SourceFailure(
                        "response_too_large",
                        engine=self.id,
                        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                        connect_ms=connect_ms,
                        page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                    ) from None
                if "ERR_TOO_MANY_REDIRECTS" in str(error).upper() and (
                    pending_redirect[0] is not None
                ):
                    redir_info = pending_redirect[0]
                    redir_status = int(redir_info.get("status") or 302)
                    _log_fetch_outcome(
                        level=logging.WARNING,
                        code=f"http_{redir_status}",
                        stage="goto_redirect_loop",
                        status=redir_status,
                        location=(
                            redir_info.get("location")
                            if isinstance(redir_info.get("location"), str)
                            else None
                        ),
                        content_type=(
                            redir_info.get("content_type")
                            if isinstance(redir_info.get("content_type"), str)
                            else None
                        ),
                        final_url=(
                            redir_info.get("url")
                            if isinstance(redir_info.get("url"), str)
                            else None
                        ),
                        nav_failure=error,
                    )
                    raise SourceFailure(
                        f"http_{redir_status}",
                        engine=self.id,
                        http_status=redir_status,
                        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                        connect_ms=connect_ms,
                        page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                    ) from None
                classified = self._classify_browser_error(
                    error,
                    phase="page",
                    started=started,
                    connect_ms=connect_ms,
                    page_started=page_started,
                )
                _log_fetch_outcome(
                    level=logging.WARNING,
                    code=classified.code,
                    stage="goto",
                    nav_failure=error,
                )
                raise classified from None
            finally:
                # Guarantee child tasks are cancelled/reaped and preserve first-time cancellation.
                if await _reap_tasks(all_tasks, min(1.0, self._cleanup_grace)):
                    raise asyncio.CancelledError

            if response is None:
                _log_fetch_outcome(
                    level=logging.WARNING,
                    code="cdp_connect_failed",
                    stage="goto_no_response",
                )
                raise SourceFailure(
                    "cdp_connect_failed",
                    engine=self.id,
                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                    connect_ms=connect_ms,
                    page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                )

            async def _follow_redirected_to(resp):
                req = getattr(resp, "request", None)
                if req is None:
                    return resp
                tail = req
                hops = 0
                while (
                    getattr(tail, "redirected_to", None) is not None and hops < MAX_CLIENT_NAV_HOPS
                ):
                    tail = tail.redirected_to
                    hops += 1
                if tail is not req and hasattr(tail, "response"):
                    rem = _remaining(deadline)
                    if rem > 0.05:
                        with suppress(Exception):
                            final_resp = await asyncio.wait_for(tail.response(), timeout=rem)
                            if final_resp is not None:
                                return final_resp
                return resp

            response = await _follow_redirected_to(response)
            if not hasattr(page, "on"):
                pending_redirect[0] = None
            nav_failed_event.clear()
            nav_failed_reason[0] = None

            seen_response_ids: set[int] = {id(response)}
            nav_cursor = [0]
            for idx, recorded in enumerate(nav_responses):
                if recorded is response:
                    nav_cursor[0] = idx + 1
                    for earlier in nav_responses[: idx + 1]:
                        seen_response_ids.add(id(earlier))
                    break
            anc_req = getattr(getattr(response, "request", None), "redirected_from", None)
            while anc_req is not None:
                for idx, recorded in enumerate(nav_responses):
                    if getattr(recorded, "request", None) is anc_req:
                        seen_response_ids.add(id(recorded))
                        if idx + 1 > nav_cursor[0]:
                            nav_cursor[0] = idx + 1
                anc_req = getattr(anc_req, "redirected_from", None)

            def _take_next_response():
                """Return newest strictly-forward non-redirect main-frame response."""
                start = nav_cursor[0]
                for offset in range(len(nav_responses) - 1, start - 1, -1):
                    candidate = nav_responses[offset]
                    if id(candidate) in seen_response_ids:
                        continue
                    cand_req = getattr(candidate, "request", None)
                    cand_headers = getattr(candidate, "headers", None)
                    cand_status = None
                    with suppress(TypeError, ValueError):
                        raw_cand_status = getattr(candidate, "status", None)
                        if raw_cand_status is not None:
                            cand_status = int(raw_cand_status)
                    cand_loc = _extract_raw_header(cand_headers, "location")
                    if _is_http_redirect(
                        cand_status, cand_loc, req=cand_req, raw_headers=cand_headers
                    ):
                        seen_response_ids.add(id(candidate))
                        continue
                    nav_cursor[0] = offset + 1
                    for skipped in nav_responses[start : offset + 1]:
                        seen_response_ids.add(id(skipped))
                    return candidate
                return None

            async def _await_next_nav_event(max_wait: float) -> None:
                if max_wait <= 0.05:
                    return
                nav_t = asyncio.create_task(nav_response_event.wait())
                fail_t = asyncio.create_task(nav_failed_event.wait())
                ov_t = asyncio.create_task(oversize.wait())
                rd_t = asyncio.create_task(unsafe_redirect.wait())
                group = (nav_t, fail_t, ov_t, rd_t)
                try:
                    await asyncio.wait(
                        set(group),
                        timeout=max_wait,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    if await _reap_tasks(group, min(1.0, self._cleanup_grace)):
                        raise asyncio.CancelledError

            async def _read_checked_response(target_resp):
                # Check both final URL and any recorded redirect hops.
                hop_req = getattr(getattr(target_resp, "request", None), "redirected_from", None)
                while hop_req is not None:
                    hop_url = getattr(hop_req, "url", "")
                    if hop_url and not self._route_allowed(
                        request.url,
                        hop_url,
                        is_nav=True,
                        res_type="document",
                        is_main_frame=True,
                    ):
                        _log_fetch_outcome(
                            level=logging.WARNING,
                            code="http_302",
                            stage="read_headers",
                            status=int(getattr(target_resp, "status", 302)),
                            final_url=hop_url,
                        )
                        raise SourceFailure(
                            "http_302",
                            engine=self.id,
                            http_status=int(getattr(target_resp, "status", 302)),
                            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                            connect_ms=connect_ms,
                            page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                        )
                    hop_req = getattr(hop_req, "redirected_from", None)

                final_url = getattr(target_resp, "url", request.url) or request.url
                if unsafe_redirect.is_set() or not self._route_allowed(
                    request.url,
                    final_url,
                    is_nav=True,
                    res_type="document",
                    is_main_frame=True,
                ):
                    _log_fetch_outcome(
                        level=logging.WARNING,
                        code="http_302",
                        stage="read_headers",
                        status=int(getattr(target_resp, "status", 302)),
                        final_url=final_url,
                    )
                    raise SourceFailure(
                        "http_302",
                        engine=self.id,
                        http_status=int(getattr(target_resp, "status", 302)),
                        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                        connect_ms=connect_ms,
                        page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                    )

                try:
                    raw_headers = (
                        await asyncio.wait_for(
                            target_resp.all_headers(), timeout=max(0.2, _remaining(deadline))
                        )
                        if hasattr(target_resp, "all_headers")
                        else (target_resp.headers or {})
                    )
                except SourceFailure:
                    raise
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    classified = self._classify_browser_error(
                        error,
                        phase="page",
                        started=started,
                        connect_ms=connect_ms,
                        page_started=page_started,
                    )
                    _log_fetch_outcome(
                        level=logging.WARNING,
                        code=classified.code,
                        stage="read_headers",
                        final_url=final_url,
                        nav_failure=error,
                    )
                    raise classified from None

                headers = extract_headers(raw_headers)
                location = _extract_raw_header(raw_headers, "location")
                status = int(target_resp.status)
                cur_page_ms = max(0, int((time.monotonic() - page_started) * 1000))
                cur_total_ms = max(0, int((time.monotonic() - started) * 1000))
                content_type = headers.get("content-type")
                req = getattr(target_resp, "request", None)
                is_redirect = _is_http_redirect(status, location, req=req, raw_headers=raw_headers)
                diag_state["status"] = status
                diag_state["location"] = location
                diag_state["content_type"] = content_type
                diag_state["final_url"] = final_url

                try:
                    declared = int(headers.get("content-length", "0"))
                except ValueError:
                    declared = 0
                if (
                    declared > request.max_bytes
                    or oversize.is_set()
                    or received_bytes[0] > request.max_bytes
                ):
                    _log_fetch_outcome(
                        level=logging.WARNING,
                        code="response_too_large",
                        stage="read_headers",
                        status=status,
                        location=location,
                        content_type=content_type,
                        final_url=final_url,
                        use_state_meta=False,
                    )
                    raise SourceFailure(
                        "response_too_large",
                        engine=self.id,
                        http_status=status,
                        duration_ms=cur_total_ms,
                        connect_ms=connect_ms,
                        page_ms=cur_page_ms,
                    )

                if is_redirect:
                    if location:
                        next_url = urljoin(final_url, location)
                        if not self._route_allowed(
                            request.url,
                            next_url,
                            is_nav=True,
                            res_type="document",
                            is_main_frame=True,
                        ):
                            _log_fetch_outcome(
                                level=logging.WARNING,
                                code="http_302",
                                stage="redirect_blocked",
                                status=status,
                                location=location,
                                content_type=content_type,
                                final_url=final_url,
                                use_state_meta=False,
                            )
                            raise SourceFailure(
                                "http_302",
                                engine=self.id,
                                http_status=status,
                                duration_ms=cur_total_ms,
                                connect_ms=connect_ms,
                                page_ms=cur_page_ms,
                            )
                    followed = await _follow_redirected_to(target_resp)
                    if followed is not target_resp and id(followed) not in seen_response_ids:
                        seen_response_ids.add(id(followed))
                        return None, None, followed, None, False, final_url
                    candidate = _take_next_response()
                    if candidate is not None:
                        return None, None, candidate, None, False, final_url
                    return status, headers, b"", location, True, final_url

                # Non-200 non-redirect responses with an explicit non-HTML media type cannot
                # transition through a browser HTML lifecycle; skip body buffering and classify
                # the HTTP error.
                if status != 200 and content_type and "html" not in content_type.lower():
                    return status, headers, b"", location, False, final_url

                rem = _remaining(deadline)
                if rem <= 0:
                    _log_fetch_outcome(
                        level=logging.WARNING,
                        code="page_load_timeout",
                        stage="read_body",
                        status=status,
                        location=location,
                        content_type=content_type,
                        final_url=final_url,
                        use_state_meta=False,
                    )
                    raise SourceFailure(
                        "page_load_timeout",
                        engine=self.id,
                        http_status=status,
                        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                        connect_ms=connect_ms,
                        page_ms=cur_page_ms,
                    )
                # Race response.body() against ongoing CDP oversize events so late/chunked
                # DataReceived frames abort body reading instead of waiting for unbounded buffering.
                body_task = asyncio.create_task(target_resp.body())
                oversize_body_task = asyncio.create_task(oversize.wait())
                body_tasks = (body_task, oversize_body_task)
                try:
                    done, _ = await asyncio.wait(
                        set(body_tasks),
                        timeout=max(0.2, rem),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if oversize.is_set() or received_bytes[0] > request.max_bytes:
                        _log_fetch_outcome(
                            level=logging.WARNING,
                            code="response_too_large",
                            stage="read_body",
                            status=status,
                            location=location,
                            content_type=content_type,
                            final_url=final_url,
                            use_state_meta=False,
                        )
                        raise SourceFailure(
                            "response_too_large",
                            engine=self.id,
                            http_status=status,
                            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                            connect_ms=connect_ms,
                            page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                        )
                    if body_task not in done:
                        _log_fetch_outcome(
                            level=logging.WARNING,
                            code="page_load_timeout",
                            stage="read_body",
                            status=status,
                            location=location,
                            content_type=content_type,
                            final_url=final_url,
                            use_state_meta=False,
                        )
                        raise SourceFailure(
                            "page_load_timeout",
                            engine=self.id,
                            http_status=status,
                            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                            connect_ms=connect_ms,
                            page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                        )
                    body = body_task.result()
                except SourceFailure:
                    raise
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    if unsafe_redirect.is_set():
                        _log_fetch_outcome(
                            level=logging.WARNING,
                            code="http_302",
                            stage="read_body",
                            status=status,
                            location=location,
                            content_type=content_type,
                            final_url=final_url,
                            nav_failure=error,
                            use_state_meta=False,
                        )
                        raise SourceFailure(
                            "http_302",
                            engine=self.id,
                            http_status=status,
                            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                            connect_ms=connect_ms,
                            page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                        ) from None
                    if (
                        oversize.is_set()
                        or received_bytes[0] > request.max_bytes
                        or "evicted" in str(error).lower()
                    ):
                        _log_fetch_outcome(
                            level=logging.WARNING,
                            code="response_too_large",
                            stage="read_body",
                            status=status,
                            location=location,
                            content_type=content_type,
                            final_url=final_url,
                            nav_failure=error,
                            use_state_meta=False,
                        )
                        raise SourceFailure(
                            "response_too_large",
                            engine=self.id,
                            http_status=status,
                            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                            connect_ms=connect_ms,
                            page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                        ) from None
                    # Fast <meta refresh content="0"> or inline JS location.replace() can supersede
                    # the initial response before response.body() completes; hand off to the new
                    # main-frame navigation response (waiting across any in-flight 3xx redirect).
                    err_lower = str(error).lower()
                    if any(
                        token in err_lower
                        for token in (
                            "no resource with given identifier",
                            "navigat",
                            "provisional",
                            "unavailable for redirect",
                        )
                    ):
                        nav_response_event.clear()
                        candidate = _take_next_response()
                        if candidate is not None:
                            return None, None, candidate, None, False, final_url
                        if "unavailable for redirect" not in err_lower or (
                            pending_redirect[0] is not None
                        ):
                            initial_wait = min(1.5, max(0.05, _remaining(deadline)))
                            await _await_next_nav_event(initial_wait)
                            while (
                                pending_redirect[0] is not None
                                and not nav_failed_event.is_set()
                                and not unsafe_redirect.is_set()
                                and not oversize.is_set()
                                and received_bytes[0] <= request.max_bytes
                                and _remaining(deadline) > 0.05
                            ):
                                nav_response_event.clear()
                                candidate = _take_next_response()
                                if candidate is not None:
                                    return None, None, candidate, None, False, final_url
                                await _await_next_nav_event(
                                    min(LIFECYCLE_POLL_INTERVAL, _remaining(deadline))
                                )
                            if unsafe_redirect.is_set():
                                _log_fetch_outcome(
                                    level=logging.WARNING,
                                    code="http_302",
                                    stage="read_body_superseded",
                                    status=status,
                                    location=location,
                                    content_type=content_type,
                                    final_url=final_url,
                                    nav_failure=error,
                                    use_state_meta=False,
                                )
                                raise SourceFailure(
                                    "http_302",
                                    engine=self.id,
                                    http_status=status,
                                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                                    connect_ms=connect_ms,
                                    page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                                ) from None
                            if oversize.is_set() or received_bytes[0] > request.max_bytes:
                                _log_fetch_outcome(
                                    level=logging.WARNING,
                                    code="response_too_large",
                                    stage="read_body_superseded",
                                    status=status,
                                    location=location,
                                    content_type=content_type,
                                    final_url=final_url,
                                    nav_failure=error,
                                    use_state_meta=False,
                                )
                                raise SourceFailure(
                                    "response_too_large",
                                    engine=self.id,
                                    http_status=status,
                                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                                    connect_ms=connect_ms,
                                    page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                                ) from None
                            candidate = _take_next_response()
                            if candidate is not None:
                                return None, None, candidate, None, False, final_url
                    if status != 200:
                        return status, headers, b"", location, False, final_url
                    classified = self._classify_browser_error(
                        error,
                        phase="page",
                        started=started,
                        connect_ms=connect_ms,
                        page_started=page_started,
                    )
                    _log_fetch_outcome(
                        level=logging.WARNING,
                        code=classified.code,
                        stage="read_body",
                        status=status,
                        location=location,
                        content_type=content_type,
                        final_url=final_url,
                        nav_failure=error,
                        use_state_meta=False,
                    )
                    raise classified from None
                finally:
                    if await _reap_tasks(body_tasks, min(1.0, self._cleanup_grace)):
                        raise asyncio.CancelledError

                if len(body) > request.max_bytes:
                    _log_fetch_outcome(
                        level=logging.WARNING,
                        code="response_too_large",
                        stage="read_body",
                        status=status,
                        location=location,
                        content_type=content_type,
                        final_url=final_url,
                        use_state_meta=False,
                    )
                    raise SourceFailure(
                        "response_too_large",
                        engine=self.id,
                        http_status=status,
                        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                        connect_ms=connect_ms,
                        page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                    )
                return status, headers, body, location, False, final_url

            async def _await_redirect_target(current_resp):
                """Wait for the final response of an in-flight HTTP 3xx redirect."""
                candidate = _take_next_response()
                if candidate is not None:
                    return candidate
                followed = await _follow_redirected_to(current_resp)
                if followed is not current_resp and id(followed) not in seen_response_ids:
                    seen_response_ids.add(id(followed))
                    return followed
                in_flight = (
                    pending_redirect[0] is not None
                    or getattr(getattr(current_resp, "request", None), "redirected_to", None)
                    is not None
                )
                if not hasattr(page, "on") or not in_flight:
                    return None
                while _remaining(deadline) > 0.05:
                    nav_response_event.clear()
                    candidate = _take_next_response()
                    if candidate is not None:
                        return candidate
                    if nav_failed_event.is_set():
                        return None
                    await _await_next_nav_event(min(LIFECYCLE_POLL_INTERVAL, _remaining(deadline)))
                    if unsafe_redirect.is_set():
                        _log_fetch_outcome(
                            level=logging.WARNING,
                            code="http_302",
                            stage="redirect_wait",
                        )
                        raise SourceFailure(
                            "http_302",
                            engine=self.id,
                            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                            connect_ms=connect_ms,
                            page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                        )
                    if oversize.is_set() or received_bytes[0] > request.max_bytes:
                        _log_fetch_outcome(
                            level=logging.WARNING,
                            code="response_too_large",
                            stage="redirect_wait",
                        )
                        raise SourceFailure(
                            "response_too_large",
                            engine=self.id,
                            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                            connect_ms=connect_ms,
                            page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                        )
                    candidate = _take_next_response()
                    if candidate is not None:
                        return candidate
                    if nav_failed_event.is_set() or pending_redirect[0] is None:
                        return None
                return None

            async def _read_dom_snapshot(status_code: int) -> tuple[bytes | None, bytes | None]:
                if not hasattr(page, "content") or _remaining(deadline) <= 0.05:
                    return None, None
                dom_html = None
                with suppress(Exception):
                    dom_html = await asyncio.wait_for(
                        page.content(),
                        timeout=min(2.0, max(0.05, _remaining(deadline))),
                    )
                if not isinstance(dom_html, str) or not dom_html:
                    return None, None
                dom_bytes = dom_html.encode("utf-8", errors="ignore")
                if status_code == 200:
                    unwrapped = unwrap_browser_document(dom_html, request.expected_format)
                    if unwrapped is not None:
                        if len(unwrapped) > request.max_bytes:
                            raise SourceFailure(
                                "response_too_large",
                                engine=self.id,
                                http_status=status_code,
                                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                                connect_ms=connect_ms,
                                page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                            )
                        return unwrapped, dom_bytes
                return None, dom_bytes

            async def _await_dynamic_settle(
                body_bytes: bytes, *, status_code: int, cf_mitigated: bool
            ) -> tuple[object | None, bytes | None, bytes | None]:
                """Let the browser finish normal load, redirects, and DOM within fetch_timeout."""
                nav_response_event.clear()
                candidate = _take_next_response()
                if candidate is not None:
                    return candidate, None, None

                last_dom_bytes: bytes | None = None
                cue_bytes = body_bytes
                if not cue_bytes and status_code != 200:
                    _, initial_dom = await _read_dom_snapshot(status_code)
                    if initial_dom is not None:
                        last_dom_bytes = initial_dom
                        cue_bytes = initial_dom

                has_redirect_cue = self._has_client_redirect_cue(cue_bytes)
                has_script = b"<script" in cue_bytes[:65536].lower()
                is_transitional = has_redirect_cue or (
                    (has_script or has_redirect_cue)
                    and (cf_mitigated or looks_like_challenge_html(cue_bytes))
                )

                async def _race_wait(coro, budget: float) -> bool:
                    if budget <= 0.05:
                        return False
                    wait_task = asyncio.create_task(coro)
                    nav_task = asyncio.create_task(nav_response_event.wait())
                    fail_task = asyncio.create_task(nav_failed_event.wait())
                    ov_task = asyncio.create_task(oversize.wait())
                    rd_task = asyncio.create_task(unsafe_redirect.wait())
                    group = (wait_task, nav_task, fail_task, ov_task, rd_task)
                    try:
                        await asyncio.wait(
                            set(group),
                            timeout=budget,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        if await _reap_tasks(group, min(1.0, self._cleanup_grace)):
                            raise asyncio.CancelledError
                    if unsafe_redirect.is_set():
                        _log_fetch_outcome(
                            level=logging.WARNING,
                            code="http_302",
                            stage="dynamic_settle",
                        )
                        raise SourceFailure(
                            "http_302",
                            engine=self.id,
                            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                            connect_ms=connect_ms,
                            page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                        )
                    if oversize.is_set() or received_bytes[0] > request.max_bytes:
                        _log_fetch_outcome(
                            level=logging.WARNING,
                            code="response_too_large",
                            stage="dynamic_settle",
                        )
                        raise SourceFailure(
                            "response_too_large",
                            engine=self.id,
                            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                            connect_ms=connect_ms,
                            page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                        )
                    return nav_response_event.is_set()

                # Stage 1: Finish normal page `load` within remaining fetch_timeout budget.
                load_budget = _remaining(deadline)
                if load_budget > 0.05 and hasattr(page, "wait_for_load_state"):
                    await _race_wait(
                        page.wait_for_load_state("load", timeout=max(200, int(load_budget * 1000))),
                        load_budget,
                    )
                    candidate = _take_next_response()
                    if candidate is not None:
                        return candidate, None, None
                    if nav_failed_event.is_set() and pending_redirect[0] is not None:
                        return None, None, last_dom_bytes
                    if pending_redirect[0] is None:
                        unwrapped, dom_bytes = await _read_dom_snapshot(status_code)
                        if dom_bytes is not None:
                            last_dom_bytes = dom_bytes
                        if unwrapped is not None:
                            return None, unwrapped, dom_bytes

                # Stage 2: For scripted pages, allow normal networkidle settle for async XHR/fetch.
                if (
                    has_script
                    and hasattr(page, "wait_for_load_state")
                    and pending_redirect[0] is None
                ):
                    idle_budget = _remaining(deadline)
                    if idle_budget > 0.05:
                        await _race_wait(
                            page.wait_for_load_state(
                                "networkidle", timeout=max(200, int(idle_budget * 1000))
                            ),
                            idle_budget,
                        )
                        candidate = _take_next_response()
                        if candidate is not None:
                            return candidate, None, None
                        if nav_failed_event.is_set() and pending_redirect[0] is not None:
                            return None, None, last_dom_bytes
                        if pending_redirect[0] is None:
                            unwrapped, dom_bytes = await _read_dom_snapshot(status_code)
                            if dom_bytes is not None:
                                last_dom_bytes = dom_bytes
                            if unwrapped is not None:
                                return None, unwrapped, dom_bytes

                # Stage 3: For transitional pages (client redirect, scripted interstitial, or
                # an in-flight HTTP 3xx redirect), observe until a final navigation response or
                # valid DOM arrives, a redirect fails, or fetch_timeout ends.
                while is_transitional or pending_redirect[0] is not None:
                    rem = _remaining(deadline)
                    if rem <= 0.05:
                        break
                    if nav_failed_event.is_set() and pending_redirect[0] is not None:
                        break
                    nav_response_event.clear()
                    candidate = _take_next_response()
                    if candidate is not None:
                        return candidate, None, None
                    step = min(LIFECYCLE_POLL_INTERVAL, rem)
                    await _race_wait(asyncio.sleep(step), step)
                    candidate = _take_next_response()
                    if candidate is not None:
                        return candidate, None, None
                    if nav_failed_event.is_set() and pending_redirect[0] is not None:
                        break
                    if status_code == 200 and pending_redirect[0] is None:
                        unwrapped, dom_bytes = await _read_dom_snapshot(status_code)
                        if dom_bytes is not None:
                            last_dom_bytes = dom_bytes
                        if unwrapped is not None:
                            return None, unwrapped, dom_bytes

                candidate = _take_next_response()
                if candidate is not None:
                    return candidate, None, None
                if last_dom_bytes is None and pending_redirect[0] is None:
                    unwrapped, dom_bytes = await _read_dom_snapshot(status_code)
                    if dom_bytes is not None:
                        last_dom_bytes = dom_bytes
                    if unwrapped is not None:
                        return None, unwrapped, dom_bytes
                return None, None, last_dom_bytes

            current_response = response
            for hop in range(MAX_CLIENT_NAV_HOPS + 1):
                diag_state["hop"] = hop
                (
                    status,
                    headers,
                    body,
                    location,
                    is_redirect,
                    final_url,
                ) = await _read_checked_response(current_response)
                if status is None and headers is None and body is not None:
                    # Superseded by immediate same-origin navigation/redirect; inspect new response.
                    seen_response_ids.add(id(body))
                    current_response = body
                    continue
                page_ms = max(0, int((time.monotonic() - page_started) * 1000))
                total_ms = max(0, int((time.monotonic() - started) * 1000))
                content_type = headers.get("content-type")
                retry_after = retry_after_seconds(headers.get("retry-after"), self.clock())
                cf_mitigated = headers.get("cf-mitigated", "").lower() == "challenge"

                # Judge success first by actual valid extracted data on HTTP 200.
                if status == 200:
                    extracted = self._try_extract_body(
                        body,
                        content_type=content_type,
                        expected_format=request.expected_format,
                    )
                    if extracted is not None:
                        _log_fetch_outcome(
                            level=logging.DEBUG,
                            code="ok",
                            stage="extracted_ok",
                            status=status,
                            location=location,
                            content_type=content_type,
                            final_url=final_url,
                            hop=hop,
                            use_state_meta=False,
                        )
                        return FetchResult(
                            engine=self.id,
                            status_code=status,
                            content_type=content_type,
                            headers=headers,
                            body=extracted,
                            duration_ms=total_ms,
                            connect_ms=connect_ms,
                            page_ms=page_ms,
                        )

                # Wait for in-flight HTTP 3xx redirect target instead of classifying the
                # intermediate 3xx response as a terminal HTTP error.
                if is_redirect and hop < MAX_CLIENT_NAV_HOPS:
                    next_resp = await _await_redirect_target(current_response)
                    if next_resp is not None:
                        seen_response_ids.add(id(next_resp))
                        current_response = next_resp
                        continue
                    if (
                        pending_redirect[0] is not None
                        and not nav_failed_event.is_set()
                        and _remaining(deadline) <= 0.05
                    ):
                        final_page_ms = max(0, int((time.monotonic() - page_started) * 1000))
                        final_total_ms = max(0, int((time.monotonic() - started) * 1000))
                        _log_fetch_outcome(
                            level=logging.WARNING,
                            code="page_load_timeout",
                            stage="redirect_wait_timeout",
                            status=status,
                            location=location,
                            content_type=content_type,
                            final_url=final_url,
                            hop=hop,
                            use_state_meta=False,
                        )
                        raise SourceFailure(
                            "page_load_timeout",
                            engine=self.id,
                            http_status=status,
                            duration_ms=final_total_ms,
                            connect_ms=connect_ms,
                            page_ms=final_page_ms,
                        )

                # Observe normal browser lifecycle for any HTML document (including intermediate
                # non-200 or interstitial pages) instead of aborting prematurely.
                dom_bytes: bytes | None = None
                is_html_doc = not is_redirect and (
                    looks_like_html(body) or (bool(content_type) and "html" in content_type.lower())
                )
                if (
                    is_html_doc
                    and hasattr(page, "wait_for_load_state")
                    and hop < MAX_CLIENT_NAV_HOPS
                ):
                    next_resp, dom_extracted, dom_bytes = await _await_dynamic_settle(
                        body, status_code=status, cf_mitigated=cf_mitigated
                    )
                    if next_resp is not None:
                        seen_response_ids.add(id(next_resp))
                        current_response = next_resp
                        continue
                    if dom_extracted is not None:
                        page_ms = max(0, int((time.monotonic() - page_started) * 1000))
                        total_ms = max(0, int((time.monotonic() - started) * 1000))
                        _log_fetch_outcome(
                            level=logging.DEBUG,
                            code="ok",
                            stage="dom_extracted_ok",
                            status=status,
                            location=location,
                            content_type=content_type,
                            final_url=final_url,
                            hop=hop,
                            use_state_meta=False,
                        )
                        return FetchResult(
                            engine=self.id,
                            status_code=status,
                            content_type=content_type,
                            headers=headers,
                            body=dom_extracted,
                            duration_ms=total_ms,
                            connect_ms=connect_ms,
                            page_ms=page_ms,
                        )
                    if pending_redirect[0] is not None:
                        redir_info = pending_redirect[0]
                        redir_status = int(redir_info.get("status") or 307)
                        redir_loc = (
                            redir_info.get("location")
                            if isinstance(redir_info.get("location"), str)
                            else None
                        )
                        redir_url = (
                            redir_info.get("url")
                            if isinstance(redir_info.get("url"), str)
                            else final_url
                        )
                        redir_ct = (
                            redir_info.get("content_type")
                            if isinstance(redir_info.get("content_type"), str)
                            else None
                        )
                        final_page_ms = max(0, int((time.monotonic() - page_started) * 1000))
                        final_total_ms = max(0, int((time.monotonic() - started) * 1000))
                        if not nav_failed_event.is_set() and _remaining(deadline) <= 0.05:
                            _log_fetch_outcome(
                                level=logging.WARNING,
                                code="page_load_timeout",
                                stage="redirect_wait_timeout",
                                status=redir_status,
                                location=redir_loc,
                                content_type=redir_ct,
                                final_url=redir_url,
                                hop=hop,
                                use_state_meta=False,
                            )
                            raise SourceFailure(
                                "page_load_timeout",
                                engine=self.id,
                                http_status=redir_status,
                                duration_ms=final_total_ms,
                                connect_ms=connect_ms,
                                page_ms=final_page_ms,
                            )
                        _log_fetch_outcome(
                            level=logging.WARNING,
                            code=f"http_{redir_status}",
                            stage="redirect_nav_failed",
                            status=redir_status,
                            location=redir_loc,
                            content_type=redir_ct,
                            final_url=redir_url,
                            nav_failure=nav_failed_reason[0],
                            hop=hop,
                            use_state_meta=False,
                        )
                        raise SourceFailure(
                            f"http_{redir_status}",
                            engine=self.id,
                            http_status=redir_status,
                            duration_ms=final_total_ms,
                            connect_ms=connect_ms,
                            page_ms=final_page_ms,
                        )

                # Final error classification after normal lifecycle completed without valid data.
                final_page_ms = max(0, int((time.monotonic() - page_started) * 1000))
                final_total_ms = max(0, int((time.monotonic() - started) * 1000))
                if (
                    cf_mitigated
                    or looks_like_challenge_html(body)
                    or (dom_bytes is not None and looks_like_challenge_html(dom_bytes))
                ):
                    _log_fetch_outcome(
                        level=logging.WARNING,
                        code="access_challenge",
                        stage="final_classification",
                        status=status,
                        location=location,
                        content_type=content_type,
                        final_url=final_url,
                        hop=hop,
                        use_state_meta=False,
                    )
                    raise SourceFailure(
                        "access_challenge",
                        retry_after=retry_after,
                        engine=self.id,
                        http_status=status,
                        duration_ms=final_total_ms,
                        connect_ms=connect_ms,
                        page_ms=final_page_ms,
                    )
                if status != 200:
                    _log_fetch_outcome(
                        level=logging.WARNING,
                        code=f"http_{status}",
                        stage="redirect_unresolved" if is_redirect else "final_classification",
                        status=status,
                        location=location,
                        content_type=content_type,
                        final_url=final_url,
                        hop=hop,
                        use_state_meta=False,
                    )
                    raise SourceFailure(
                        f"http_{status}",
                        retry_after=retry_after,
                        engine=self.id,
                        http_status=status,
                        duration_ms=final_total_ms,
                        connect_ms=connect_ms,
                        page_ms=final_page_ms,
                    )

                try:
                    body = self._validate_body(
                        body,
                        content_type=content_type,
                        expected_format=request.expected_format,
                        status=status,
                        duration_ms=final_total_ms,
                        connect_ms=connect_ms,
                        page_ms=final_page_ms,
                    )
                except SourceFailure as error:
                    _log_fetch_outcome(
                        level=logging.WARNING,
                        code=error.code,
                        stage="body_validation",
                        status=status,
                        location=location,
                        content_type=content_type,
                        final_url=final_url,
                        hop=hop,
                        use_state_meta=False,
                    )
                    raise
                _log_fetch_outcome(
                    level=logging.DEBUG,
                    code="ok",
                    stage="validated_ok",
                    status=status,
                    location=location,
                    content_type=content_type,
                    final_url=final_url,
                    hop=hop,
                    use_state_meta=False,
                )
                return FetchResult(
                    engine=self.id,
                    status_code=status,
                    content_type=content_type,
                    headers=headers,
                    body=body,
                    duration_ms=final_total_ms,
                    connect_ms=connect_ms,
                    page_ms=final_page_ms,
                )
            _log_fetch_outcome(level=logging.WARNING, code="http_302", stage="hop_limit")
            raise SourceFailure(
                "http_302",
                engine=self.id,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                connect_ms=connect_ms,
                page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
            )
        finally:
            cleanup_cancelled = False
            try:
                cleanup_cancelled = await self._cleanup(
                    cdp, page, context, browser, popup_tasks=popup_tasks
                )
            finally:
                # Synchronous release guarantees zero slot leaks and always runs AFTER cleanup.
                self._release_slot()
            if cleanup_cancelled:
                raise asyncio.CancelledError

    def _try_extract_body(
        self,
        body: bytes,
        *,
        content_type: str | None,
        expected_format: str,
    ) -> bytes | None:
        cleaned = strip_utf8_bom(body)
        if expected_format == "rss":
            if is_rss_content_type(content_type) and not looks_like_html(cleaned):
                return cleaned
            if not looks_like_html(cleaned) and cleaned.lstrip().startswith(
                (b"<?xml", b"<rss", b"<feed")
            ):
                return cleaned
            if looks_like_html(cleaned):
                return unwrap_browser_document(cleaned.decode("utf-8", errors="ignore"), "rss")
            return None

        # JSON expected
        if not is_json_content_type(content_type, allow_empty=True):
            if looks_like_html(cleaned):
                return unwrap_browser_document(cleaned.decode("utf-8", errors="ignore"), "json")
            return None
        if looks_like_html(cleaned):
            return unwrap_browser_document(cleaned.decode("utf-8", errors="ignore"), "json")
        return cleaned

    def _validate_body(
        self,
        body: bytes,
        *,
        content_type: str | None,
        expected_format: str,
        status: int,
        duration_ms: int,
        connect_ms: int | None,
        page_ms: int | None,
    ) -> bytes:
        cleaned = strip_utf8_bom(body)
        if looks_like_challenge_html(cleaned):
            raise SourceFailure(
                "access_challenge",
                engine=self.id,
                http_status=status,
                duration_ms=duration_ms,
                connect_ms=connect_ms,
                page_ms=page_ms,
            )
        extracted = self._try_extract_body(
            cleaned, content_type=content_type, expected_format=expected_format
        )
        if extracted is not None:
            return extracted
        raise SourceFailure(
            "unexpected_content_type",
            engine=self.id,
            http_status=status,
            duration_ms=duration_ms,
            connect_ms=connect_ms,
            page_ms=page_ms,
        )

    async def _cleanup(self, cdp, page, context, browser, *, popup_tasks=None) -> bool:
        """Close owned browser resources with bounded per-step budgets.

        Returns True if the caller received CancelledError while waiting for cleanup.
        """
        grace = max(0.05, self._cleanup_grace)
        cleanup_end = time.monotonic() + grace

        async def _close_all() -> None:
            if popup_tasks:
                pending = [t for t in list(popup_tasks) if not t.done()]
                if pending:
                    slice_wait = min(0.3, max(0.05, (cleanup_end - time.monotonic()) * 0.2))
                    with suppress(Exception):
                        await asyncio.wait_for(
                            asyncio.gather(*pending, return_exceptions=True),
                            timeout=slice_wait,
                        )
                    for t in pending:
                        if not t.done():
                            t.cancel()
                    with suppress(Exception):
                        await asyncio.wait_for(
                            asyncio.gather(*pending, return_exceptions=True),
                            timeout=0.1,
                        )

            steps: list[Callable[[], object]] = []
            if cdp is not None:
                steps.append(cdp.detach)
            if page is not None:
                steps.append(page.close)
            if context is not None:
                steps.append(context.close)
            if browser is not None:
                # Playwright's browser.close() on connect_over_cdp disconnects the CDP client
                # only; it never shuts down the remote shared browser process.
                steps.append(browser.close)

            total_steps = len(steps)
            for idx, closer in enumerate(steps):
                remaining_steps = total_steps - idx
                left = max(0.05, cleanup_end - time.monotonic())
                # Divide remaining budget across remaining steps so a hanging early close
                # (e.g. cdp.detach or page.close) cannot starve context.close / browser.close.
                step_budget = left if remaining_steps == 1 else max(0.05, left / remaining_steps)
                with suppress(Exception):
                    await asyncio.wait_for(closer(), timeout=step_budget)

        cleanup_task = asyncio.create_task(_close_all())
        return await _await_shielded(cleanup_task, grace)

    async def check(self, config: Mapping | None) -> EngineCheckResult:
        started = time.monotonic()
        checked_at = self.clock()
        client_version = installed_package_version("playwright")
        try:
            validated = validate_engine_config(self.id, dict(config or {}), enabled=True)
        except ValueError:
            return EngineCheckResult(
                engine=self.id,
                status="unconfigured",
                checked_at=checked_at,
                duration_ms=0,
                error_code="engine_not_configured",
                client_version=client_version,
            )

        cdp_url = validated["cdp_url"]
        geoip = validated["geoip"]
        connect_timeout = float(validated["connect_timeout"])

        # Step 1: Non-destructive GET / to inspect cloakserve status before any browser launch.
        before_root = await self._probe_root(cdp_url, min(connect_timeout, 5.0))
        service_version = None
        was_running = False
        if isinstance(before_root, dict):
            raw_ver = before_root.get("version") or before_root.get("service_version")
            service_version = str(raw_ver)[:80] if isinstance(raw_ver, str) and raw_ver else None
            procs = before_root.get("processes")
            if isinstance(procs, dict) and "__default__" in procs:
                was_running = True

        # Step 2: /json/version + Playwright startup + CDP handshake share ONE connect deadline.
        connect_deadline = time.monotonic() + connect_timeout
        browser = None
        try:
            ws_url, browser_version = await self._discover_cdp(
                cdp_url, geoip=geoip, connect_deadline=connect_deadline, started=started
            )
            browser = await self._connect_cdp(ws_url, connect_deadline, started)
        except SourceFailure as error:
            return EngineCheckResult(
                engine=self.id,
                status="error",
                checked_at=checked_at,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                error_code=error.code,
                service_version=service_version,
                browser_version=self.last_browser_version,
                client_version=client_version,
                geoip_requested=geoip,
                shared_browser_running=was_running if before_root is not None else None,
            )
        except Exception as error:
            classified = self._classify_browser_error(error, phase="connect", started=started)
            return EngineCheckResult(
                engine=self.id,
                status="error",
                checked_at=checked_at,
                duration_ms=classified.duration_ms or 0,
                error_code=classified.code,
                service_version=service_version,
                browser_version=self.last_browser_version,
                client_version=client_version,
                geoip_requested=geoip,
                shared_browser_running=was_running if before_root is not None else None,
            )
        finally:
            if browser is not None and await self._cleanup(None, None, None, browser):
                raise asyncio.CancelledError

        # Step 3: Re-check GET / to inspect actual applied timezone/locale & idle_timeout.
        after_root = (
            await self._probe_root(cdp_url, min(connect_timeout, 5.0))
            if before_root is not None
            else None
        )
        geoip_status = "unverified"
        actual_tz = None
        actual_locale = None
        idle_timeout = None
        shared_running: bool | None = None
        if isinstance(after_root, dict):
            raw_idle = after_root.get("idle_timeout")
            if isinstance(raw_idle, int | float):
                idle_timeout = float(raw_idle)
            procs = after_root.get("processes")
            if isinstance(procs, dict):
                proc = procs.get("__default__")
                if isinstance(proc, dict):
                    shared_running = True
                    tz = proc.get("timezone")
                    loc = proc.get("locale")
                    actual_tz = str(tz)[:80] if isinstance(tz, str) and tz else None
                    actual_locale = str(loc)[:80] if isinstance(loc, str) and loc else None
                    explicit_geoip = proc.get("geoip")
                    if isinstance(explicit_geoip, bool):
                        if explicit_geoip and geoip:
                            geoip_status = "active"
                        elif not explicit_geoip and not geoip:
                            geoip_status = "inactive"
                        else:
                            geoip_status = "mismatch"
                    elif geoip:
                        if not actual_tz and not actual_locale:
                            geoip_status = "mismatch"
                        elif not was_running and actual_tz and actual_locale:
                            geoip_status = "active"
                        else:
                            # Pre-existing shared browser or partial metadata without explicit
                            # server geoip flag cannot prove GeoIP vs static container config.
                            geoip_status = "unverified"
                    else:
                        geoip_status = (
                            "inactive" if (not actual_tz and not actual_locale) else "unverified"
                        )
                else:
                    shared_running = False
                    geoip_status = "pending" if geoip else "inactive"

        return EngineCheckResult(
            engine=self.id,
            status="ok",
            checked_at=checked_at,
            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            service_version=service_version,
            browser_version=browser_version,
            client_version=client_version,
            geoip_requested=geoip,
            geoip_status=geoip_status,
            actual_timezone=actual_tz,
            actual_locale=actual_locale,
            idle_timeout=idle_timeout,
            shared_browser_running=shared_running,
            extra={"shared_browser_existed_before_test": was_running}
            if before_root is not None
            else {},
        )

    async def aclose(self) -> None:
        self._closed = True
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)
        async with self._pw_lock:
            pw, self._playwright = self._playwright, None
        if pw is not None:
            with suppress(Exception):
                await asyncio.wait_for(pw.stop(), timeout=self._cleanup_grace)
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None
