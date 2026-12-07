"""External FlareSolverr HTTP API collection engine reusing HTTPX."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from urllib.parse import urlsplit

import httpx

from seekbell.collectors.base import (
    CLEANUP_GRACE_SECONDS,
    ENGINE_FLARESOLVERR,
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
    looks_like_challenge_html,
    unwrap_browser_document,
    validate_engine_config,
)
from seekbell.domain.errors import SourceFailure
from seekbell.domain.http import retry_after_seconds

MAX_HEALTH_BYTES = 64 * 1024
ENVELOPE_OVERHEAD_BYTES = 256 * 1024


def _same_origin(expected_url: str, actual_url: str) -> bool:
    exp = urlsplit(expected_url)
    act = urlsplit(actual_url)
    exp_port = exp.port or (443 if exp.scheme == "https" else 80)
    act_port = act.port or (443 if act.scheme == "https" else 80)
    return (
        exp.scheme == act.scheme
        and (exp.hostname or "").lower() == (act.hostname or "").lower()
        and exp_port == act_port
    )


async def _read_bounded(response: httpx.Response, limit: int) -> bytes:
    try:
        declared = int(response.headers.get("content-length", "0"))
    except ValueError:
        declared = 0
    if declared > limit:
        raise SourceFailure("response_too_large", engine=ENGINE_FLARESOLVERR)
    if response.is_stream_consumed:
        if len(response.content) > limit:
            raise SourceFailure("response_too_large", engine=ENGINE_FLARESOLVERR)
        return response.content
    chunks, size = [], 0
    async for chunk in response.aiter_raw(chunk_size=64 * 1024):
        size += len(chunk)
        if size > limit:
            raise SourceFailure("response_too_large", engine=ENGINE_FLARESOLVERR)
        chunks.append(chunk)
    return b"".join(chunks)


class FlareSolverrEngine(CollectionEngine):
    """Accesses an external FlareSolverr v1 HTTP service using HTTPX."""

    id = ENGINE_FLARESOLVERR
    capabilities = EngineCapabilities(
        engine_id=ENGINE_FLARESOLVERR,
        label=ENGINE_LABELS[ENGINE_FLARESOLVERR],
        builtin=False,
        formats=("rss", "json"),
        geoip=False,
        concurrency_limit=False,
    )

    def __init__(
        self,
        *,
        transport=None,
        clock: Callable[[], float] = time.time,
    ):
        self.clock = clock
        self._transport = transport
        self._http_client: httpx.AsyncClient | None = None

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
        return float(fetch_timeout) + CLEANUP_GRACE_SECONDS + OUTER_TIMEOUT_SLACK

    async def fetch(self, request: FetchRequest, config: Mapping | None) -> FetchResult:
        started = time.monotonic()
        try:
            validated = validate_engine_config(self.id, dict(config or {}), enabled=True)
        except ValueError:
            raise SourceFailure("engine_not_configured", engine=self.id, duration_ms=0) from None

        base_url = validated["url"]
        fetch_timeout = float(validated["fetch_timeout"])
        connect_timeout = min(10.0, fetch_timeout)
        max_timeout_ms = max(1000, int(max(1.0, fetch_timeout - 1.0) * 1000))
        # Give FlareSolverr a modest read cushion beyond maxTimeout to serialize its JSON envelope,
        # while staying strictly inside total_timeout() = fetch_timeout + cleanup_grace + slack.
        read_timeout = fetch_timeout + 2.0
        envelope_limit = request.max_bytes * 2 + ENVELOPE_OVERHEAD_BYTES

        payload = {
            "cmd": "request.get",
            "url": request.url,
            "maxTimeout": max_timeout_ms,
        }
        try:
            async with self._http.stream(
                "POST",
                f"{base_url}/v1",
                json=payload,
                timeout=httpx.Timeout(read_timeout, connect=connect_timeout),
                headers={"Accept": "application/json", "Accept-Encoding": "identity"},
            ) as response:
                raw = await _read_bounded(response, envelope_limit)
                api_status = response.status_code
        except SourceFailure as error:
            raise SourceFailure(
                error.code,
                engine=self.id,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            ) from None
        except httpx.ConnectTimeout:
            raise SourceFailure(
                "engine_unreachable",
                engine=self.id,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            ) from None
        except httpx.TimeoutException:
            raise SourceFailure(
                "page_load_timeout",
                engine=self.id,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            ) from None
        except httpx.HTTPError:
            raise SourceFailure(
                "engine_unreachable",
                engine=self.id,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            ) from None
        except Exception:
            raise SourceFailure(
                "engine_unreachable",
                engine=self.id,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            ) from None

        total_ms = max(0, int((time.monotonic() - started) * 1000))
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise SourceFailure(
                "engine_response_error",
                engine=self.id,
                http_status=api_status,
                duration_ms=total_ms,
            ) from None
        if not isinstance(data, dict):
            raise SourceFailure(
                "engine_response_error",
                engine=self.id,
                http_status=api_status,
                duration_ms=total_ms,
            )

        status_text = data.get("status")
        message = str(data.get("message") or "")
        if api_status != 200 or status_text != "ok":
            lowered = message.lower()
            if "challenge" in lowered or "captcha" in lowered:
                code = "access_challenge"
                reported_status = None
            elif "timeout" in lowered or "timed out" in lowered:
                code = "page_load_timeout"
                reported_status = None
            else:
                code = "engine_response_error"
                reported_status = api_status if api_status != 200 else None
            raise SourceFailure(
                code,
                engine=self.id,
                http_status=reported_status,
                duration_ms=total_ms,
            )

        solution = data.get("solution")
        if not isinstance(solution, dict):
            raise SourceFailure(
                "engine_response_error",
                engine=self.id,
                duration_ms=total_ms,
            )

        sol_status = solution.get("status")
        if type(sol_status) is not int or not 100 <= sol_status <= 599:
            raise SourceFailure(
                "engine_response_error",
                engine=self.id,
                duration_ms=total_ms,
            )

        page_ms = None
        start_ts, end_ts = data.get("startTimestamp"), data.get("endTimestamp")
        if type(start_ts) is int and type(end_ts) is int and 0 <= end_ts - start_ts <= 600_000:
            page_ms = end_ts - start_ts

        sol_headers = extract_headers(
            solution.get("headers") if isinstance(solution.get("headers"), Mapping) else {}
        )
        retry_after = retry_after_seconds(sol_headers.get("retry-after"), self.clock())
        cf_mitigated = sol_headers.get("cf-mitigated", "").lower() == "challenge"

        final_url = solution.get("url")
        if isinstance(final_url, str) and final_url and not _same_origin(request.url, final_url):
            raise SourceFailure(
                "http_302",
                engine=self.id,
                http_status=sol_status,
                duration_ms=total_ms,
                page_ms=page_ms,
            )

        raw_text = solution.get("response")
        # Judge success first by valid extracted data on HTTP 200, rather than aborting
        # on leftover headers or post text keywords.
        if sol_status == 200 and isinstance(raw_text, str):
            body = unwrap_browser_document(raw_text, request.expected_format)
            if body is not None:
                if len(body) > request.max_bytes:
                    raise SourceFailure(
                        "response_too_large",
                        engine=self.id,
                        http_status=sol_status,
                        duration_ms=total_ms,
                        page_ms=page_ms,
                    )
                return FetchResult(
                    engine=self.id,
                    status_code=sol_status,
                    content_type=sol_headers.get("content-type"),
                    headers=sol_headers,
                    body=body,
                    duration_ms=total_ms,
                    page_ms=page_ms,
                )

        if cf_mitigated:
            raise SourceFailure(
                "access_challenge",
                retry_after=retry_after,
                engine=self.id,
                http_status=sol_status,
                duration_ms=total_ms,
                page_ms=page_ms,
            )
        if sol_status != 200:
            if (
                sol_status in (403, 503)
                and isinstance(raw_text, str)
                and looks_like_challenge_html(raw_text.encode("utf-8", errors="ignore"))
            ):
                raise SourceFailure(
                    "access_challenge",
                    retry_after=retry_after,
                    engine=self.id,
                    http_status=sol_status,
                    duration_ms=total_ms,
                    page_ms=page_ms,
                )
            raise SourceFailure(
                f"http_{sol_status}",
                retry_after=retry_after,
                engine=self.id,
                http_status=sol_status,
                duration_ms=total_ms,
                page_ms=page_ms,
            )

        if not isinstance(raw_text, str):
            raise SourceFailure(
                "engine_response_error",
                engine=self.id,
                http_status=sol_status,
                duration_ms=total_ms,
                page_ms=page_ms,
            )

        encoded = raw_text.encode("utf-8", errors="ignore")
        code = (
            "access_challenge"
            if looks_like_challenge_html(encoded)
            else "unexpected_content_type"
            if request.expected_format == "rss" or encoded.lstrip().startswith(b"<")
            else "invalid_json"
        )
        raise SourceFailure(
            code,
            retry_after=retry_after,
            engine=self.id,
            http_status=sol_status,
            duration_ms=total_ms,
            page_ms=page_ms,
        )

    async def check(self, config: Mapping | None) -> EngineCheckResult:
        started = time.monotonic()
        checked_at = self.clock()
        client_version = installed_package_version("httpx")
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

        base_url = validated["url"]
        timeout = httpx.Timeout(min(10.0, float(validated["fetch_timeout"])))
        try:
            async with self._http.stream(
                "GET",
                f"{base_url}/",
                timeout=timeout,
                headers={"Accept": "application/json", "Accept-Encoding": "identity"},
            ) as response:
                raw = await _read_bounded(response, MAX_HEALTH_BYTES)
                status = response.status_code
        except (httpx.TimeoutException, httpx.HTTPError):
            return EngineCheckResult(
                engine=self.id,
                status="error",
                checked_at=checked_at,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                error_code="engine_unreachable",
                client_version=client_version,
            )
        except SourceFailure as error:
            return EngineCheckResult(
                engine=self.id,
                status="error",
                checked_at=checked_at,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                error_code=error.code,
                client_version=client_version,
            )
        except Exception:
            return EngineCheckResult(
                engine=self.id,
                status="error",
                checked_at=checked_at,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                error_code="engine_unreachable",
                client_version=client_version,
            )

        elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
        if status != 200:
            return EngineCheckResult(
                engine=self.id,
                status="error",
                checked_at=checked_at,
                duration_ms=elapsed_ms,
                error_code="engine_response_error",
                client_version=client_version,
            )
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            data = None
        if not isinstance(data, dict) or (
            "version" not in data and "msg" not in data and data.get("status") != "ok"
        ):
            return EngineCheckResult(
                engine=self.id,
                status="error",
                checked_at=checked_at,
                duration_ms=elapsed_ms,
                error_code="engine_response_error",
                client_version=client_version,
            )
        raw_ver = data.get("version")
        service_version = str(raw_ver)[:80] if isinstance(raw_ver, str) and raw_ver else None
        return EngineCheckResult(
            engine=self.id,
            status="ok",
            checked_at=checked_at,
            duration_ms=elapsed_ms,
            service_version=service_version,
            client_version=client_version,
        )

    async def aclose(self) -> None:
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None
