"""Native built-in HTTPX collection engine preserving all existing optimizations."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping

import httpx

from seekbell.collectors.base import (
    ENGINE_HTTPX,
    ENGINE_LABELS,
    CollectionEngine,
    EngineCapabilities,
    EngineCheckResult,
    FetchRequest,
    FetchResult,
    extract_headers,
    installed_package_version,
    is_json_content_type,
    is_rss_content_type,
    looks_like_challenge_html,
    looks_like_html,
)
from seekbell.collectors.http import (
    SOURCE_TIMEOUT,
    SOURCE_TOTAL_TIMEOUT,
    public_client,
    public_response,
    source_failure,
    timeout_code,
)
from seekbell.domain.errors import SourceFailure


class HttpxEngine(CollectionEngine):
    id = ENGINE_HTTPX
    capabilities = EngineCapabilities(
        engine_id=ENGINE_HTTPX,
        label=ENGINE_LABELS[ENGINE_HTTPX],
        builtin=True,
        formats=("rss", "json"),
        geoip=False,
        concurrency_limit=False,
    )

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        transport=None,
        limits: httpx.Limits | None = None,
        owns_client: bool | None = None,
        clock: Callable[[], float] = time.time,
    ):
        if client is not None:
            self.client = client
            self._owns_client = False if owns_client is None else owns_client
        else:
            options = {"limits": limits} if limits is not None else {}
            self.client = public_client(transport=transport, **options)
            self._owns_client = True if owns_client is None else owns_client
        self.clock = clock

    def total_timeout(self, config: Mapping | None = None) -> float:
        return float(SOURCE_TOTAL_TIMEOUT)

    async def fetch(self, request: FetchRequest, config: Mapping | None = None) -> FetchResult:
        started = time.monotonic()
        headers = {
            "Accept": request.accept,
            "Accept-Encoding": "identity",
            "User-Agent": "SeekBell/0.1",
        }
        try:
            async with public_response(
                self.client,
                request.url,
                timeout=SOURCE_TIMEOUT,
                headers=headers,
            ) as response:
                elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
                failure = source_failure(response, self.clock())
                if failure is not None:
                    raise SourceFailure(
                        failure.code,
                        retry_after=failure.retry_after,
                        engine=self.id,
                        http_status=response.status_code,
                        duration_ms=elapsed_ms,
                    )
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise SourceFailure(
                        "unsupported_content_encoding",
                        engine=self.id,
                        http_status=response.status_code,
                        duration_ms=elapsed_ms,
                    )
                content_type = response.headers.get("content-type")
                if request.expected_format == "rss":
                    if not is_rss_content_type(content_type):
                        raise SourceFailure(
                            "unexpected_content_type",
                            engine=self.id,
                            http_status=response.status_code,
                            duration_ms=elapsed_ms,
                        )
                elif not is_json_content_type(content_type, allow_empty=True):
                    raise SourceFailure(
                        "unexpected_content_type",
                        engine=self.id,
                        http_status=response.status_code,
                        duration_ms=elapsed_ms,
                    )
                try:
                    declared = int(response.headers.get("content-length", "0"))
                except ValueError:
                    declared = 0
                if declared > request.max_bytes:
                    raise SourceFailure(
                        "response_too_large",
                        engine=self.id,
                        http_status=response.status_code,
                        duration_ms=elapsed_ms,
                    )
                parts, size = [], 0
                async for chunk in response.aiter_raw(chunk_size=64 * 1024):
                    size += len(chunk)
                    if size > request.max_bytes:
                        raise SourceFailure(
                            "response_too_large",
                            engine=self.id,
                            http_status=response.status_code,
                            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                        )
                    parts.append(chunk)
                body = b"".join(parts)
                total_ms = max(0, int((time.monotonic() - started) * 1000))
                if request.expected_format == "json" and looks_like_html(body):
                    code = (
                        "access_challenge"
                        if looks_like_challenge_html(body)
                        else "unexpected_content_type"
                    )
                    raise SourceFailure(
                        code,
                        engine=self.id,
                        http_status=response.status_code,
                        duration_ms=total_ms,
                    )
                return FetchResult(
                    engine=self.id,
                    status_code=response.status_code,
                    content_type=content_type,
                    headers=extract_headers(response.headers),
                    body=body,
                    duration_ms=total_ms,
                )
        except SourceFailure as error:
            if error.engine is None:
                raise SourceFailure(
                    error.code,
                    retry_after=error.retry_after,
                    engine=self.id,
                    http_status=error.http_status,
                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                ) from None
            raise
        except httpx.TimeoutException as error:
            raise SourceFailure(
                timeout_code(error),
                engine=self.id,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            ) from None
        except httpx.HTTPError:
            raise SourceFailure(
                "transport_error",
                engine=self.id,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            ) from None

    async def check(self, config: Mapping | None = None) -> EngineCheckResult:
        return EngineCheckResult(
            engine=self.id,
            status="ok",
            checked_at=self.clock(),
            duration_ms=0,
            service_version=installed_package_version("httpx"),
            client_version=installed_package_version("httpx"),
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self.client.aclose()
