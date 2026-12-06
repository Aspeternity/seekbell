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
MAX_CLIENT_NAV_HOPS = 3
DYNAMIC_LOAD_WAIT_SECONDS = 3.0
DYNAMIC_REDIRECT_WAIT_SECONDS = 5.0
DYNAMIC_NETWORKIDLE_WAIT_SECONDS = 1.5
ERROR_BODY_PEEK_LIMIT = 64 * 1024
_META_REFRESH_RE = re.compile(rb'<meta\b[^>]*http-equiv\s*=\s*["\']?refresh["\']?', re.IGNORECASE)
_CLIENT_NAV_SCRIPT_RE = re.compile(
    rb"(?:window|document|top|self)?\.?location(?:\.href|\.replace|\.assign)?\s*[=(]",
    re.IGNORECASE,
)
ALLOWED_SUBRESOURCE_TYPES = frozenset({"document", "stylesheet", "script", "xhr", "fetch"})
CHALLENGE_SUBRESOURCE_HOSTS = frozenset({"challenges.cloudflare.com"})
CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
NUMERIC_HOST_LABEL_RE = re.compile(r"^(?:0x[0-9a-f]+|[0-9]+)$", re.IGNORECASE)
MULTI_PART_TLDS = frozenset({"eu.org", "co.uk", "org.uk", "com.cn", "net.cn", "org.cn"})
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


def _base_domain(hostname: str) -> str:
    host = hostname.strip().lower().rstrip(".")
    parts = host.split(".")
    if len(parts) <= 2:
        return host
    tail2 = ".".join(parts[-2:])
    if tail2 in MULTI_PART_TLDS and len(parts) >= 3:
        return ".".join(parts[-3:])
    return tail2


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
        if not is_nav and res_type not in ALLOWED_SUBRESOURCE_TYPES:
            return False
        if (
            self._allow_local_targets
            and current_host == target_host
            and current_port == target_port
        ):
            return True
        if _is_private_or_local_host(current_host):
            return False
        if current_host in CHALLENGE_SUBRESOURCE_HOSTS and current_port == 443:
            return True
        if _is_private_or_local_host(target_host):
            return False
        base = _base_domain(target_host)
        return current_host in (target_host, base) or current_host.endswith("." + base)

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
            # Best-effort early abort on redirect/oversize via CDP Network events & buffer caps;
            # authoritative size enforcement also runs after response.body().
            oversize = asyncio.Event()
            unsafe_redirect = asyncio.Event()
            doc_request_id: list[str | None] = [None]
            received_bytes = [0]
            main_frame_id: str | None = None
            try:
                # Preserve the external browser's native window/viewport configuration instead of
                # forcing Playwright's synthetic 1280x720 viewport override.
                try:
                    context = await browser.new_context(
                        ignore_https_errors=False,
                        service_workers="block",
                        no_viewport=True,
                    )
                except TypeError:
                    context = await browser.new_context(
                        ignore_https_errors=False,
                        service_workers="block",
                    )

                def _is_main_frame_request(req) -> bool:
                    main_frame = getattr(page, "main_frame", None) if page is not None else None
                    if main_frame is None:
                        return True
                    try:
                        req_frame = req.frame
                    except Exception:
                        # Playwright raises when a popup's initial navigation arrives before
                        # its Frame object is created; treat conservatively as main navigation.
                        return True
                    if req_frame is None:
                        return True
                    return req_frame == main_frame

                async def handle_route(route):
                    req = route.request
                    is_main = _is_main_frame_request(req)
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
                    if not _is_main_frame_request(req):
                        return
                    nav_responses.append(resp)
                    nav_response_event.set()

                if hasattr(context, "on"):
                    context.on("page", _close_extra_page)
                if hasattr(page, "on"):
                    page.on("popup", _close_extra_page)
                    page.on("response", _on_page_response)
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
                    fail_reason: str | None = None
                    if 300 <= status_code < 400:
                        location = resp_headers.get("location")
                        if location:
                            origin_url = (params.get("request") or {}).get("url") or request.url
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
                    if params.get("redirectResponse"):
                        if not self._route_allowed(
                            request.url,
                            target_hop,
                            is_nav=True,
                            res_type="document",
                            is_main_frame=True,
                        ):
                            unsafe_redirect.set()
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

                cdp.on("Fetch.requestPaused", on_fetch_paused)
                cdp.on("Network.requestWillBeSent", on_request_will_be_sent)
                cdp.on("Network.responseReceived", on_response_received)
                cdp.on("Network.dataReceived", on_data_received)
                cdp.on("Network.loadingFinished", on_loading_finished)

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
                    raise SourceFailure(
                        "http_302",
                        engine=self.id,
                        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                        connect_ms=connect_ms,
                        page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                    )
                if oversize.is_set() or received_bytes[0] > request.max_bytes:
                    raise SourceFailure(
                        "response_too_large",
                        engine=self.id,
                        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                        connect_ms=connect_ms,
                        page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                    )
                if goto_task not in done:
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
                    raise SourceFailure(
                        "http_302",
                        engine=self.id,
                        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                        connect_ms=connect_ms,
                        page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                    ) from None
                if oversize.is_set() or received_bytes[0] > request.max_bytes:
                    raise SourceFailure(
                        "response_too_large",
                        engine=self.id,
                        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                        connect_ms=connect_ms,
                        page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                    ) from None
                raise self._classify_browser_error(
                    error,
                    phase="page",
                    started=started,
                    connect_ms=connect_ms,
                    page_started=page_started,
                ) from None
            finally:
                # Guarantee child tasks are cancelled/reaped and preserve first-time cancellation.
                if await _reap_tasks(all_tasks, min(1.0, self._cleanup_grace)):
                    raise asyncio.CancelledError

            if response is None:
                raise SourceFailure(
                    "cdp_connect_failed",
                    engine=self.id,
                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                    connect_ms=connect_ms,
                    page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                )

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
                    raise self._classify_browser_error(
                        error,
                        phase="page",
                        started=started,
                        connect_ms=connect_ms,
                        page_started=page_started,
                    ) from None

                headers = extract_headers(raw_headers)
                status = int(target_resp.status)
                retry_after = retry_after_seconds(headers.get("retry-after"), self.clock())
                cur_page_ms = max(0, int((time.monotonic() - page_started) * 1000))
                cur_total_ms = max(0, int((time.monotonic() - started) * 1000))

                if headers.get("cf-mitigated", "").lower() == "challenge":
                    raise SourceFailure(
                        "access_challenge",
                        retry_after=retry_after,
                        engine=self.id,
                        http_status=status,
                        duration_ms=cur_total_ms,
                        connect_ms=connect_ms,
                        page_ms=cur_page_ms,
                    )
                try:
                    declared = int(headers.get("content-length", "0"))
                except ValueError:
                    declared = 0
                if status != 200:
                    err_code = f"http_{status}"
                    if (
                        status in (403, 503)
                        and not oversize.is_set()
                        and declared <= min(request.max_bytes, ERROR_BODY_PEEK_LIMIT)
                        and received_bytes[0] <= min(request.max_bytes, ERROR_BODY_PEEK_LIMIT)
                    ):
                        with suppress(Exception):
                            sample_body = await asyncio.wait_for(
                                target_resp.body(),
                                timeout=min(1.0, max(0.2, _remaining(deadline))),
                            )
                            if isinstance(
                                sample_body, (bytes, bytearray)
                            ) and looks_like_challenge_html(bytes(sample_body)):
                                err_code = "access_challenge"
                    raise SourceFailure(
                        err_code,
                        retry_after=retry_after,
                        engine=self.id,
                        http_status=status,
                        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                        connect_ms=connect_ms,
                        page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                    )
                if (
                    declared > request.max_bytes
                    or oversize.is_set()
                    or received_bytes[0] > request.max_bytes
                ):
                    raise SourceFailure(
                        "response_too_large",
                        engine=self.id,
                        http_status=status,
                        duration_ms=cur_total_ms,
                        connect_ms=connect_ms,
                        page_ms=cur_page_ms,
                    )

                rem = _remaining(deadline)
                if rem <= 0:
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
                        raise SourceFailure(
                            "response_too_large",
                            engine=self.id,
                            http_status=status,
                            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                            connect_ms=connect_ms,
                            page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                        )
                    if body_task not in done:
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
                    # main-frame navigation response if one is arriving.
                    err_lower = str(error).lower()
                    if any(
                        token in err_lower
                        for token in ("no resource with given identifier", "navigat", "provisional")
                    ):
                        for candidate in reversed(nav_responses):
                            if candidate is not target_resp:
                                return None, None, candidate
                        nav_response_event.clear()
                        wait_slice = min(1.0, max(0.05, _remaining(deadline)))
                        nav_t = asyncio.create_task(nav_response_event.wait())
                        ov_t = asyncio.create_task(oversize.wait())
                        rd_t = asyncio.create_task(unsafe_redirect.wait())
                        sup_group = (nav_t, ov_t, rd_t)
                        try:
                            await asyncio.wait(
                                set(sup_group),
                                timeout=wait_slice,
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                        finally:
                            if await _reap_tasks(sup_group, min(1.0, self._cleanup_grace)):
                                raise asyncio.CancelledError
                        if unsafe_redirect.is_set():
                            raise SourceFailure(
                                "http_302",
                                engine=self.id,
                                http_status=status,
                                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                                connect_ms=connect_ms,
                                page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                            ) from None
                        if oversize.is_set() or received_bytes[0] > request.max_bytes:
                            raise SourceFailure(
                                "response_too_large",
                                engine=self.id,
                                http_status=status,
                                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                                connect_ms=connect_ms,
                                page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                            ) from None
                        for candidate in reversed(nav_responses):
                            if candidate is not target_resp:
                                return None, None, candidate
                    raise self._classify_browser_error(
                        error,
                        phase="page",
                        started=started,
                        connect_ms=connect_ms,
                        page_started=page_started,
                    ) from None
                finally:
                    if await _reap_tasks(body_tasks, min(1.0, self._cleanup_grace)):
                        raise asyncio.CancelledError

                if len(body) > request.max_bytes:
                    raise SourceFailure(
                        "response_too_large",
                        engine=self.id,
                        http_status=status,
                        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                        connect_ms=connect_ms,
                        page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                    )
                return status, headers, body

            async def _await_dynamic_settle(body_bytes: bytes) -> object | None:
                """Wait boundedly for normal load/same-origin client navigation or async DOM."""
                nav_response_event.clear()
                # Check if a newer main-frame response already arrived during body reading.
                for candidate in reversed(nav_responses):
                    if candidate is not current_response:
                        return candidate

                has_redirect_cue = self._has_client_redirect_cue(body_bytes)
                has_script = b"<script" in body_bytes[:65536].lower()

                async def _race_wait(coro, budget: float) -> bool:
                    if budget <= 0.05:
                        return False
                    wait_task = asyncio.create_task(coro)
                    nav_task = asyncio.create_task(nav_response_event.wait())
                    ov_task = asyncio.create_task(oversize.wait())
                    rd_task = asyncio.create_task(unsafe_redirect.wait())
                    group = (wait_task, nav_task, ov_task, rd_task)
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
                        raise SourceFailure(
                            "http_302",
                            engine=self.id,
                            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                            connect_ms=connect_ms,
                            page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                        )
                    if oversize.is_set() or received_bytes[0] > request.max_bytes:
                        raise SourceFailure(
                            "response_too_large",
                            engine=self.id,
                            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                            connect_ms=connect_ms,
                            page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                        )
                    return nav_response_event.is_set()

                # Stage 1: Finish normal page `load` lifecycle (scripts & subresources).
                load_budget = min(_remaining(deadline), DYNAMIC_LOAD_WAIT_SECONDS)
                if load_budget > 0.05 and hasattr(page, "wait_for_load_state"):
                    nav_hit = await _race_wait(
                        page.wait_for_load_state("load", timeout=max(200, int(load_budget * 1000))),
                        load_budget,
                    )
                    if nav_hit:
                        for candidate in reversed(nav_responses):
                            if candidate is not current_response:
                                return candidate

                # Stage 2: If page contains client redirect cue (meta refresh / JS location),
                # observe bounded same-origin navigation.
                if has_redirect_cue:
                    redir_budget = min(_remaining(deadline), DYNAMIC_REDIRECT_WAIT_SECONDS)
                    if redir_budget > 0.05:
                        nav_hit = await _race_wait(asyncio.sleep(redir_budget), redir_budget)
                        if nav_hit:
                            for candidate in reversed(nav_responses):
                                if candidate is not current_response:
                                    return candidate

                # Stage 3: For scripted pages, allow brief networkidle settle for async XHR/fetch.
                if has_script and hasattr(page, "wait_for_load_state"):
                    idle_budget = min(_remaining(deadline), DYNAMIC_NETWORKIDLE_WAIT_SECONDS)
                    if idle_budget > 0.05:
                        nav_hit = await _race_wait(
                            page.wait_for_load_state(
                                "networkidle", timeout=max(200, int(idle_budget * 1000))
                            ),
                            idle_budget,
                        )
                        if nav_hit:
                            for candidate in reversed(nav_responses):
                                if candidate is not current_response:
                                    return candidate

                for candidate in reversed(nav_responses):
                    if candidate is not current_response:
                        return candidate
                return None

            current_response = response
            for hop in range(MAX_CLIENT_NAV_HOPS + 1):
                status, headers, body = await _read_checked_response(current_response)
                if status is None and headers is None and body is not None:
                    # Superseded by immediate same-origin client navigation; inspect new response.
                    current_response = body
                    continue
                page_ms = max(0, int((time.monotonic() - page_started) * 1000))
                total_ms = max(0, int((time.monotonic() - started) * 1000))
                content_type = headers.get("content-type")

                # Explicit challenge HTML on HTTP 200 is NEVER treated as an ordinary dynamic page.
                if looks_like_challenge_html(body):
                    raise SourceFailure(
                        "access_challenge",
                        engine=self.id,
                        http_status=status,
                        duration_ms=total_ms,
                        connect_ms=connect_ms,
                        page_ms=page_ms,
                    )

                extracted = self._try_extract_body(
                    body,
                    content_type=content_type,
                    expected_format=request.expected_format,
                )
                if extracted is not None:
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

                # If this is a non-challenge HTML document on a real browser page, observe normal
                # load completion, same-origin client redirects, and async rendered content.
                if (
                    looks_like_html(body)
                    and hasattr(page, "wait_for_load_state")
                    and hop < MAX_CLIENT_NAV_HOPS
                ):
                    next_resp = await _await_dynamic_settle(body)
                    if next_resp is not None and next_resp is not current_response:
                        current_response = next_resp
                        continue
                    # Check whether async script rendered a valid bare structured document in DOM.
                    if hasattr(page, "content") and _remaining(deadline) > 0.1:
                        dom_html = None
                        with suppress(Exception):
                            dom_html = await asyncio.wait_for(
                                page.content(),
                                timeout=min(1.5, max(0.1, _remaining(deadline))),
                            )
                        if isinstance(dom_html, str) and dom_html:
                            dom_bytes = dom_html.encode("utf-8", errors="ignore")
                            if looks_like_challenge_html(dom_bytes):
                                raise SourceFailure(
                                    "access_challenge",
                                    engine=self.id,
                                    http_status=status,
                                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                                    connect_ms=connect_ms,
                                    page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                                )
                            unwrapped = unwrap_browser_document(dom_html, request.expected_format)
                            if unwrapped is not None:
                                if len(unwrapped) > request.max_bytes:
                                    raise SourceFailure(
                                        "response_too_large",
                                        engine=self.id,
                                        http_status=status,
                                        duration_ms=max(
                                            0, int((time.monotonic() - started) * 1000)
                                        ),
                                        connect_ms=connect_ms,
                                        page_ms=max(
                                            0, int((time.monotonic() - page_started) * 1000)
                                        ),
                                    )
                                page_ms = max(0, int((time.monotonic() - page_started) * 1000))
                                total_ms = max(0, int((time.monotonic() - started) * 1000))
                                return FetchResult(
                                    engine=self.id,
                                    status_code=status,
                                    content_type=content_type,
                                    headers=headers,
                                    body=unwrapped,
                                    duration_ms=total_ms,
                                    connect_ms=connect_ms,
                                    page_ms=page_ms,
                                )

                # Validate final body to raise the exact structured format error.
                body = self._validate_body(
                    body,
                    content_type=content_type,
                    expected_format=request.expected_format,
                    status=status,
                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                    connect_ms=connect_ms,
                    page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                )
                return FetchResult(
                    engine=self.id,
                    status_code=status,
                    content_type=content_type,
                    headers=headers,
                    body=body,
                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                    connect_ms=connect_ms,
                    page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                )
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
        if looks_like_challenge_html(cleaned):
            return None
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
