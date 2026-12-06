"""External CloakBrowser (cloakserve CDP) collection engine via Playwright Async API."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from urllib.parse import urlsplit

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
    unwrap_browser_document,
    validate_engine_config,
)
from seekbell.domain.errors import SourceFailure
from seekbell.domain.http import retry_after_seconds

logger = logging.getLogger(__name__)

MAX_DISCOVERY_BYTES = 64 * 1024
DEFAULT_QUEUE_WAIT = 2.0
BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font"})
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


def _is_private_or_local_host(hostname: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    if not host:
        return True
    if host in ("localhost", "ip6-localhost", "ip6-loopback") or host.endswith(
        (".local", ".internal", ".localhost")
    ):
        return True
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return bool(
        ip.is_private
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
        self._cond = asyncio.Condition()
        self._active = 0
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

    async def _ensure_playwright(self):
        if self._playwright is not None:
            return self._playwright
        async with self._pw_lock:
            if self._closed:
                raise SourceFailure("task_cancelled", engine=self.id)
            if self._playwright is None:
                self._playwright = await self._playwright_factory()
            return self._playwright

    async def _acquire_slot(self, max_concurrency: int, wait_budget: float, started: float) -> None:
        deadline = time.monotonic() + max(0.0, wait_budget)
        async with self._cond:
            while self._active >= max_concurrency:
                if self._closed:
                    raise SourceFailure("task_cancelled", engine=self.id)
                left = deadline - time.monotonic()
                if left <= 0:
                    raise SourceFailure(
                        "browser_busy",
                        engine=self.id,
                        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                    )
                try:
                    await asyncio.wait_for(self._cond.wait(), timeout=left)
                except TimeoutError:
                    raise SourceFailure(
                        "browser_busy",
                        engine=self.id,
                        duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                    ) from None
            self._active += 1

    async def _release_slot(self) -> None:
        async with self._cond:
            self._active = max(0, self._active - 1)
            self._cond.notify(1)

    async def _probe_root(self, cdp_url: str, timeout: float) -> dict | None:
        """Non-destructive cloakserve GET /: inspect status without launching Chrome."""
        try:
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
        self, cdp_url: str, *, geoip: bool, timeout: float, started: float
    ) -> tuple[str, str | None]:
        """Call /json/version (with ?geoip=true per official cloakserve protocol)."""
        url = f"{cdp_url}/json/version" + ("?geoip=true" if geoip else "")
        try:
            async with self._http.stream(
                "GET",
                url,
                timeout=httpx.Timeout(timeout, connect=timeout),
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
        except (httpx.TimeoutException, httpx.HTTPError):
            raise SourceFailure(
                "engine_unreachable",
                engine=self.id,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            ) from None
        except (ValueError, UnicodeDecodeError):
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

    async def _connect_cdp(self, ws_url: str, timeout: float, started: float):
        pw = await self._ensure_playwright()
        timeout_ms = max(500, int(timeout * 1000))
        try:
            return await asyncio.wait_for(
                pw.chromium.connect_over_cdp(ws_url, timeout=timeout_ms),
                timeout=max(0.5, timeout + 1.0),
            )
        except TimeoutError:
            raise SourceFailure(
                "engine_unreachable",
                engine=self.id,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            ) from None
        except asyncio.CancelledError:
            raise
        except Exception as error:
            text = str(error)
            if _looks_like_license_error(text):
                code = "license_concurrency_limit"
            elif "timeout" in text.lower():
                code = "engine_unreachable"
            else:
                code = "cdp_connect_failed"
            raise SourceFailure(
                code,
                engine=self.id,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            ) from None

    def _route_allowed(self, target_url: str, req_url: str, *, is_nav: bool, res_type: str) -> bool:
        target = urlsplit(target_url)
        current = urlsplit(req_url)
        if not self._allow_local_targets and current.scheme != "https":
            return False
        if current.scheme not in ("http", "https"):
            return False
        if not current.hostname:
            return False
        if is_nav:
            return (
                current.scheme == target.scheme
                and current.hostname.lower() == (target.hostname or "").lower()
                and (current.port or (443 if current.scheme == "https" else 80))
                == (target.port or (443 if target.scheme == "https" else 80))
            )
        if res_type in BLOCKED_RESOURCE_TYPES:
            return False
        return self._allow_local_targets or not _is_private_or_local_host(current.hostname)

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
        connect_ms: int | None = None
        page_ms: int | None = None
        try:
            left = _remaining(deadline)
            if left <= 0:
                raise SourceFailure(
                    "page_load_timeout",
                    engine=self.id,
                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                )
            connect_started = time.monotonic()
            connect_budget = min(connect_timeout, left)
            ws_url, _ = await self._discover_cdp(
                cdp_url, geoip=geoip, timeout=connect_budget, started=started
            )
            left = _remaining(deadline)
            if left <= 0:
                raise SourceFailure(
                    "engine_unreachable",
                    engine=self.id,
                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                )
            browser = await self._connect_cdp(ws_url, min(connect_timeout, left), started)
            connect_ms = max(0, int((time.monotonic() - connect_started) * 1000))

            page_started = time.monotonic()
            context = await browser.new_context(
                ignore_https_errors=False,
                service_workers="block",
            )
            page = await context.new_page()

            async def handle_route(route):
                req = route.request
                allowed = self._route_allowed(
                    request.url,
                    req.url,
                    is_nav=req.is_navigation_request(),
                    res_type=req.resource_type,
                )
                if allowed:
                    await route.continue_()
                else:
                    await route.abort("blockedbyclient")

            await page.route("**/*", handle_route)

            # Enforce max_bytes via CDP events before response.body() loads data into Python.
            oversize = asyncio.Event()
            doc_request_id: list[str | None] = [None]
            received_bytes = [0]

            if hasattr(context, "new_cdp_session"):
                cdp = await context.new_cdp_session(page)
                await cdp.send("Network.enable")

                def on_response_received(params):
                    if params.get("type") != "Document":
                        return
                    doc_request_id[0] = params.get("requestId")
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

                cdp.on("Network.responseReceived", on_response_received)
                cdp.on("Network.dataReceived", on_data_received)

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
            try:
                done, pending = await asyncio.wait(
                    {goto_task, oversize_task},
                    timeout=left + 0.5,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                if oversize.is_set():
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
                page_ms = max(0, int((time.monotonic() - page_started) * 1000))
                total_ms = max(0, int((time.monotonic() - started) * 1000))
                text = str(error).lower()
                if "timeout" in text:
                    code = "page_load_timeout"
                elif _looks_like_license_error(text):
                    code = "license_concurrency_limit"
                else:
                    code = "cdp_connect_failed"
                raise SourceFailure(
                    code,
                    engine=self.id,
                    duration_ms=total_ms,
                    connect_ms=connect_ms,
                    page_ms=page_ms,
                ) from None

            if response is None:
                raise SourceFailure(
                    "cdp_connect_failed",
                    engine=self.id,
                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                    connect_ms=connect_ms,
                    page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                )

            final_url = getattr(response, "url", request.url) or request.url
            if not self._route_allowed(request.url, final_url, is_nav=True, res_type="document"):
                raise SourceFailure(
                    "http_302",
                    engine=self.id,
                    http_status=response.status,
                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                    connect_ms=connect_ms,
                    page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                )

            raw_headers = (
                await response.all_headers()
                if hasattr(response, "all_headers")
                else (response.headers or {})
            )
            headers = extract_headers(raw_headers)
            status = int(response.status)
            retry_after = retry_after_seconds(headers.get("retry-after"), self.clock())
            page_ms = max(0, int((time.monotonic() - page_started) * 1000))
            total_ms = max(0, int((time.monotonic() - started) * 1000))

            if headers.get("cf-mitigated", "").lower() == "challenge":
                raise SourceFailure(
                    "access_challenge",
                    retry_after=retry_after,
                    engine=self.id,
                    http_status=status,
                    duration_ms=total_ms,
                    connect_ms=connect_ms,
                    page_ms=page_ms,
                )
            if status != 200:
                raise SourceFailure(
                    f"http_{status}",
                    retry_after=retry_after,
                    engine=self.id,
                    http_status=status,
                    duration_ms=total_ms,
                    connect_ms=connect_ms,
                    page_ms=page_ms,
                )
            try:
                declared = int(headers.get("content-length", "0"))
            except ValueError:
                declared = 0
            if declared > request.max_bytes or oversize.is_set():
                raise SourceFailure(
                    "response_too_large",
                    engine=self.id,
                    http_status=status,
                    duration_ms=total_ms,
                    connect_ms=connect_ms,
                    page_ms=page_ms,
                )

            left = _remaining(deadline)
            if left <= 0:
                raise SourceFailure(
                    "page_load_timeout",
                    engine=self.id,
                    http_status=status,
                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                    connect_ms=connect_ms,
                    page_ms=page_ms,
                )
            try:
                body = await asyncio.wait_for(response.body(), timeout=max(0.5, left))
            except TimeoutError:
                raise SourceFailure(
                    "page_load_timeout",
                    engine=self.id,
                    http_status=status,
                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                    connect_ms=connect_ms,
                    page_ms=max(0, int((time.monotonic() - page_started) * 1000)),
                ) from None

            page_ms = max(0, int((time.monotonic() - page_started) * 1000))
            total_ms = max(0, int((time.monotonic() - started) * 1000))
            if len(body) > request.max_bytes:
                raise SourceFailure(
                    "response_too_large",
                    engine=self.id,
                    http_status=status,
                    duration_ms=total_ms,
                    connect_ms=connect_ms,
                    page_ms=page_ms,
                )

            content_type = headers.get("content-type")
            body = self._validate_body(
                body,
                content_type=content_type,
                expected_format=request.expected_format,
                status=status,
                duration_ms=total_ms,
                connect_ms=connect_ms,
                page_ms=page_ms,
            )
            return FetchResult(
                engine=self.id,
                status_code=status,
                content_type=content_type,
                headers=headers,
                body=body,
                duration_ms=total_ms,
                connect_ms=connect_ms,
                page_ms=page_ms,
            )
        finally:
            await self._cleanup(cdp, page, context, browser)
            await self._release_slot()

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
        if looks_like_challenge_html(body):
            raise SourceFailure(
                "access_challenge",
                engine=self.id,
                http_status=status,
                duration_ms=duration_ms,
                connect_ms=connect_ms,
                page_ms=page_ms,
            )
        if expected_format == "rss":
            if not is_rss_content_type(content_type):
                if looks_like_html(body) or not body.lstrip().startswith((b"<?xml", b"<rss")):
                    raise SourceFailure(
                        "unexpected_content_type",
                        engine=self.id,
                        http_status=status,
                        duration_ms=duration_ms,
                        connect_ms=connect_ms,
                        page_ms=page_ms,
                    )
            elif looks_like_html(body):
                raise SourceFailure(
                    "unexpected_content_type",
                    engine=self.id,
                    http_status=status,
                    duration_ms=duration_ms,
                    connect_ms=connect_ms,
                    page_ms=page_ms,
                )
            return body

        # JSON expected
        if not is_json_content_type(content_type, allow_empty=True):
            raise SourceFailure(
                "unexpected_content_type",
                engine=self.id,
                http_status=status,
                duration_ms=duration_ms,
                connect_ms=connect_ms,
                page_ms=page_ms,
            )
        if looks_like_html(body):
            unwrapped = unwrap_browser_document(body.decode("utf-8", errors="ignore"), "json")
            if unwrapped is None:
                raise SourceFailure(
                    "unexpected_content_type",
                    engine=self.id,
                    http_status=status,
                    duration_ms=duration_ms,
                    connect_ms=connect_ms,
                    page_ms=page_ms,
                )
            return unwrapped
        return body

    async def _cleanup(self, cdp, page, context, browser) -> None:
        async def _close_all():
            if cdp is not None:
                with suppress(Exception):
                    await cdp.detach()
            if page is not None:
                with suppress(Exception):
                    await page.close()
            if context is not None:
                with suppress(Exception):
                    await context.close()
            if browser is not None:
                # Playwright's browser.close() on connect_over_cdp disconnects the CDP client
                # only; it never shuts down the remote shared browser process.
                with suppress(Exception):
                    await browser.close()

        with suppress(Exception, asyncio.CancelledError):
            await asyncio.shield(asyncio.wait_for(_close_all(), timeout=self._cleanup_grace))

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

        # Step 2: /json/version (with ?geoip=true when configured) + CDP handshake check.
        browser = None
        try:
            ws_url, browser_version = await self._discover_cdp(
                cdp_url, geoip=geoip, timeout=connect_timeout, started=started
            )
            browser = await self._connect_cdp(ws_url, connect_timeout, started)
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
        finally:
            if browser is not None:
                await self._cleanup(None, None, None, browser)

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
                    has_geoip = bool(actual_tz or actual_locale)
                    if geoip and has_geoip:
                        geoip_status = "active"
                    elif not geoip and not has_geoip:
                        geoip_status = "inactive"
                    else:
                        geoip_status = "mismatch"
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
        async with self._cond:
            self._cond.notify_all()
        async with self._pw_lock:
            pw, self._playwright = self._playwright, None
        if pw is not None:
            with suppress(Exception):
                await asyncio.wait_for(pw.stop(), timeout=self._cleanup_grace)
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None
