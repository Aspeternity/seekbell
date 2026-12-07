import asyncio
import random
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from seekbell.collectors.base import ENGINE_HTTPX
from seekbell.collectors.manager import EngineSnapshot, snapshot_engine
from seekbell.collectors.rss import RssCollector
from seekbell.db.models import (
    Administrator,
    Source,
    SourceState,
    Website,
    WebsiteInstallation,
)
from seekbell.db.transactions import database_call
from seekbell.domain.errors import SourceDeferred, SourceFailure
from seekbell.services.collectors import website_engine_settings
from seekbell.services.ingestion import Ingestion, IngestReport
from seekbell.services.request_budget import MAX_RETRY_AFTER
from seekbell.services.runtime_state import is_source_cycle_current, source_cycle_matches
from seekbell.services.source_probe import next_source_attempt
from seekbell.sites.registry import BUILTIN_ADAPTERS


@dataclass(frozen=True)
class PollOutcome:
    status: str
    code: str | None = None
    report: IngestReport | None = None


class SourceRunner:
    """One shared source, no overlap or catch-up queue. One actor per service instance."""

    def __init__(
        self,
        engine: Engine,
        collector: RssCollector,
        *,
        source_id: str = "nodeseek-rss",
        clock: Callable[[], float] = time.time,
        jitter: Callable[[], float] | None = None,
        managed: bool = False,
        tick: float = 1,
        fetch_timeout: float = 15,
        on_new_content: Callable[[], None] | None = None,
    ):
        self.engine = engine
        self.collector = collector
        self.source_id = source_id
        self.ingestion = Ingestion(engine)
        self.clock = clock
        self.jitter = jitter or (lambda: random.uniform(0, 0.5))
        self._lock = asyncio.Lock()
        self.managed, self.tick, self.fetch_timeout = managed, tick, fetch_timeout
        self.last_loop_at: float | None = None
        self.active_timeout: float = 0.0
        self._busy_until: float = 0.0
        # Told after a round stored new content (the cleanup's content limit listens).
        self.on_new_content = on_new_content

    def clear_busy(self) -> None:
        self._busy_until = 0.0

    def _snapshot(self) -> dict:
        with Session(self.engine) as session:
            source = session.get(Source, self.source_id)
            state = session.get(SourceState, self.source_id)
            if source is None or state is None:
                raise ValueError("Unknown source")
            website = session.get(Website, source.website_id)
            rss_engine_id, _ = website_engine_settings(session, source.website_id)
            engine_snap = snapshot_engine(session, rss_engine_id)
            return {
                "enabled": source.enabled
                and website.enabled
                and (
                    not self.managed
                    or (
                        session.get(Administrator, 1) is not None
                        and session.get(WebsiteInstallation, website.id) is not None
                    )
                ),
                "website_id": source.website_id,
                "url": source.url,
                "next_attempt_at": next_source_attempt(
                    session, state, source.website_id, self.clock()
                ),
                "interval_seconds": source.interval_seconds,
                "engine": engine_snap,
                "state_generation": int(state.state_generation or 1),
            }

    def _effective_timeout(self, engine_snap: EngineSnapshot | None) -> float:
        if engine_snap is None or engine_snap.engine_id == ENGINE_HTTPX:
            return float(self.fetch_timeout)
        return max(
            float(self.fetch_timeout),
            self.collector.total_timeout(engine_snap.engine_id, engine_snap.config),
        )

    async def fetch_batch(
        self, adapter, *, manual=False, engine_snapshot: EngineSnapshot | None = None
    ):
        batch, _ = await self.fetch_batch_with_metrics(
            adapter, manual=manual, engine_snapshot=engine_snapshot
        )
        return batch

    async def fetch_batch_with_metrics(
        self,
        adapter,
        *,
        manual=False,
        engine_snapshot: EngineSnapshot | None = None,
        is_current=None,
    ):
        engine_id = engine_snapshot.engine_id if engine_snapshot is not None else ENGINE_HTTPX
        engine_config = engine_snapshot.config if engine_snapshot is not None else None
        timeout = self._effective_timeout(engine_snapshot)
        self.active_timeout = timeout
        try:
            try:
                feed, result = await self.collector.fetch_with_metadata(
                    adapter.rss_url,
                    manual=manual,
                    engine_id=engine_id,
                    engine_config=engine_config,
                    engine_snapshot=engine_snapshot,
                    timeout=timeout,
                    is_current=is_current,
                )
            except TimeoutError:
                # RequestBudget.request(..., timeout=timeout) already recorded the failure once
                # for linuxdo; never call budget.failed() a second time here.
                if engine_id == ENGINE_HTTPX:
                    raise SourceFailure("timeout", engine=engine_id) from None
                raise SourceFailure("page_load_timeout", engine=engine_id) from None
            try:
                batch = await asyncio.to_thread(adapter.normalize, feed)
            except SourceFailure as error:
                raise SourceFailure(
                    error.code,
                    retry_after=error.retry_after,
                    engine=result.engine,
                    http_status=result.status_code,
                    duration_ms=result.duration_ms,
                    connect_ms=result.connect_ms,
                    page_ms=result.page_ms,
                ) from None
            metrics = {
                "engine_id": result.engine,
                "duration_ms": result.duration_ms,
                "connect_ms": result.connect_ms,
                "page_ms": result.page_ms,
                "http_status": result.status_code,
            }
            return batch, metrics
        finally:
            self.active_timeout = 0.0

    async def run_once(self) -> PollOutcome:
        if self._lock.locked():
            return PollOutcome("overlap")
        # Paused/backoff wakes do not occupy the network operation lock. A
        # second snapshot under the lock validates a due poll against changes.
        snapshot = await database_call(self._snapshot)
        if not snapshot["enabled"]:
            return PollOutcome("paused")
        engine_snap: EngineSnapshot = snapshot["engine"]
        if not engine_snap.available:
            code = engine_snap.blocked_code or "engine_unavailable"
            await database_call(
                self.ingestion.record_engine_blocked,
                self.source_id,
                code,
                engine_id=engine_snap.engine_id,
                at=self.clock(),
                expected_generation=snapshot["state_generation"],
                expected_engine_id=engine_snap.engine_id,
                require_installed=self.managed,
            )
            return PollOutcome("engine_blocked", code)
        if self.clock() < self._busy_until:
            return PollOutcome("backoff", "browser_busy")
        if self.clock() < snapshot["next_attempt_at"]:
            return PollOutcome("backoff")
        if self._lock.locked():
            return PollOutcome("overlap")
        async with self._lock:
            snapshot = await database_call(self._snapshot)
            if not snapshot["enabled"]:
                return PollOutcome("paused")
            engine_snap = snapshot["engine"]
            expected_gen = snapshot["state_generation"]
            if not engine_snap.available:
                code = engine_snap.blocked_code or "engine_unavailable"
                await database_call(
                    self.ingestion.record_engine_blocked,
                    self.source_id,
                    code,
                    engine_id=engine_snap.engine_id,
                    at=self.clock(),
                    expected_generation=expected_gen,
                    expected_engine_id=engine_snap.engine_id,
                    require_installed=self.managed,
                )
                return PollOutcome("engine_blocked", code)
            if self.clock() < snapshot["next_attempt_at"]:
                return PollOutcome("backoff")

            def _still_current() -> bool:
                return is_source_cycle_current(
                    self.engine,
                    self.source_id,
                    expected_generation=expected_gen,
                    expected_engine_id=engine_snap.engine_id,
                    require_installed=self.managed,
                )

            def _still_current_session(session: Session) -> bool:
                return source_cycle_matches(
                    session,
                    self.source_id,
                    expected_generation=expected_gen,
                    expected_engine_id=engine_snap.engine_id,
                    require_installed=self.managed,
                )

            try:
                adapter = BUILTIN_ADAPTERS.get(snapshot["website_id"])
                if adapter is None or snapshot["url"] != adapter.rss_url:
                    raise SourceFailure("unsupported_source", engine=engine_snap.engine_id)
                batch, metrics = await self.fetch_batch_with_metrics(
                    adapter, engine_snapshot=engine_snap, is_current=_still_current_session
                )
            except SourceDeferred as exc:
                return PollOutcome("backoff", exc.code)
            except SourceFailure as exc:
                if exc.code == "browser_busy":
                    # Resource contention defers cleanly without failure count or alerts.
                    if await database_call(_still_current):
                        self._busy_until = self.clock() + 3.0
                    return PollOutcome("backoff", "browser_busy")
                recorded = await database_call(
                    self.ingestion.record_failure,
                    self.source_id,
                    exc.code,
                    at=self.clock(),
                    retry_after=(
                        min(MAX_RETRY_AFTER, exc.retry_after)
                        if snapshot["website_id"] == "linuxdo" and exc.retry_after
                        else exc.retry_after
                    ),
                    jitter=self.jitter(),
                    metrics={
                        "engine_id": exc.engine or engine_snap.engine_id,
                        "duration_ms": exc.duration_ms,
                        "connect_ms": exc.connect_ms,
                        "page_ms": exc.page_ms,
                        "http_status": exc.http_status,
                    },
                    expected_generation=expected_gen,
                    expected_engine_id=engine_snap.engine_id,
                    require_installed=self.managed,
                )
                if recorded is None:
                    return PollOutcome("stale_discarded", exc.code)
                return PollOutcome("failure", exc.code)
            report = await database_call(
                self.ingestion.ingest,
                self.source_id,
                batch,
                at=self.clock(),
                metrics=metrics,
                expected_generation=expected_gen,
                expected_engine_id=engine_snap.engine_id,
                require_installed=self.managed,
            )
            if report.status == "stale_discarded":
                return PollOutcome("stale_discarded")
            if report.new_posts and self.on_new_content is not None:
                self.on_new_content()
            return PollOutcome(report.status, report=report)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await self.run_once()
            self.last_loop_at = self.clock()
            # Persisted next_attempt_at controls network frequency. Short wakes
            # observe configuration changes without replaying missed polls.
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self.tick)
