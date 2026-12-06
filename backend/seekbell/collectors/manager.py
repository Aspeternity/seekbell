"""Registry and lifecycle manager for all collection engines."""

from __future__ import annotations

import asyncio
import copy
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from seekbell.collectors.base import (
    ENGINE_HTTPX,
    CollectionEngine,
    EngineCheckResult,
    FetchRequest,
    FetchResult,
    default_engine_config,
    engine_availability,
)
from seekbell.collectors.cloakbrowser_engine import CloakBrowserEngine
from seekbell.collectors.flaresolverr_engine import FlareSolverrEngine
from seekbell.collectors.http import SOURCE_TOTAL_TIMEOUT
from seekbell.collectors.httpx_engine import HttpxEngine
from seekbell.db.models import CollectorEngine
from seekbell.domain.errors import SourceFailure


@dataclass(frozen=True)
class EngineSnapshot:
    engine_id: str
    enabled: bool
    config: dict
    available: bool
    blocked_code: str | None = None
    blocked_reason: str | None = None


def snapshot_engine(session, engine_id: str) -> EngineSnapshot:
    """Read a consistent engine configuration snapshot inside the caller's DB session."""
    if engine_id == ENGINE_HTTPX:
        return EngineSnapshot(
            engine_id=ENGINE_HTTPX,
            enabled=True,
            config={},
            available=True,
        )
    row = session.get(CollectorEngine, engine_id)
    if row is None:
        return EngineSnapshot(
            engine_id=engine_id,
            enabled=False,
            config={},
            available=False,
            blocked_code="engine_unavailable",
            blocked_reason="采集引擎不受支持",
        )
    config = {**default_engine_config(engine_id), **copy.deepcopy(row.config or {})}
    available, blocked_code, blocked_reason = engine_availability(engine_id, row.enabled, config)
    return EngineSnapshot(
        engine_id=engine_id,
        enabled=bool(row.enabled),
        config=config,
        available=available,
        blocked_code=blocked_code,
        blocked_reason=blocked_reason,
    )


class CollectionEngineManager:
    """Shared per-application registry owning engine adapters and concurrency gates."""

    def __init__(
        self,
        *,
        httpx_engine: HttpxEngine | None = None,
        cloakbrowser_engine: CloakBrowserEngine | None = None,
        flaresolverr_engine: FlareSolverrEngine | None = None,
        engines: Mapping[str, CollectionEngine] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.clock = clock
        self._engines: dict[str, CollectionEngine] = {}
        self.register(httpx_engine or HttpxEngine(clock=clock))
        self.register(cloakbrowser_engine or CloakBrowserEngine(clock=clock))
        self.register(flaresolverr_engine or FlareSolverrEngine(clock=clock))
        for engine in (engines or {}).values():
            self.register(engine)
        self._check_locks: dict[str, asyncio.Lock] = {}

    def register(self, engine: CollectionEngine) -> None:
        self._engines[engine.id] = engine

    def get(self, engine_id: str) -> CollectionEngine | None:
        return self._engines.get(engine_id)

    def check_lock(self, engine_id: str) -> asyncio.Lock:
        lock = self._check_locks.get(engine_id)
        if lock is None:
            lock = asyncio.Lock()
            self._check_locks[engine_id] = lock
        return lock

    def total_timeout(self, engine_id: str, config: Mapping | None = None) -> float:
        engine = self._engines.get(engine_id)
        if engine is None:
            return float(SOURCE_TOTAL_TIMEOUT)
        return engine.total_timeout(config)

    async def fetch(
        self,
        engine_id: str,
        request: FetchRequest,
        config: Mapping | None = None,
        *,
        snapshot: EngineSnapshot | None = None,
    ) -> FetchResult:
        if snapshot is not None and not snapshot.available:
            raise SourceFailure(
                snapshot.blocked_code or "engine_unavailable",
                engine=snapshot.engine_id,
                duration_ms=0,
            )
        engine = self._engines.get(engine_id)
        if engine is None:
            raise SourceFailure("engine_unavailable", engine=engine_id, duration_ms=0)
        effective_config = snapshot.config if snapshot is not None else config
        return await engine.fetch(request, effective_config)

    async def check(self, engine_id: str, config: Mapping | None = None) -> EngineCheckResult:
        engine = self._engines.get(engine_id)
        if engine is None:
            return EngineCheckResult(
                engine=engine_id,
                status="error",
                checked_at=self.clock(),
                duration_ms=0,
                error_code="engine_unavailable",
            )
        return await engine.check(config)

    async def aclose(self) -> None:
        for engine in self._engines.values():
            await engine.aclose()
